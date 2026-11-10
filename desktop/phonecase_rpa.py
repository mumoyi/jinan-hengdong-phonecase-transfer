"""Import this module from an existing ShadowBot Python step.

The service supplies values; an existing flow registers its actual browser/control
operations. No selector or category ID is fabricated by this module.
"""
from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from urllib.parse import quote


class PhonecaseClient:
    def __init__(self, run_id, run_token, port=8787):
        self.run_id, self.run_token, self.port = run_id, run_token, port

    def post(self, endpoint, payload):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            body = json.dumps({"runToken": self.run_token, **payload}, ensure_ascii=False).encode()
            connection.request("POST", f"/api/v1/runs/{quote(self.run_id, safe='')}/{endpoint}", body,
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read().decode())
            if response.status >= 400:
                raise RuntimeError(result.get("error", f"HTTP {response.status}"))
            return result
        finally:
            connection.close()

    def products(self):
        return self.post("products", {})["products"]

    def event(self, product, status, **fields):
        return self.post(f"products/{quote(product['id'], safe='')}/result",
                         {"status": status, "snapshotHash": product["snapshotHash"], **fields})

    def heartbeat(self, product_id, stage):
        return self.post("heartbeat", {"product": product_id, "stage": stage})


def ordered_attributes(attributes):
    """Respect upstream-field dependencies supplied by the actual page template."""
    remaining = {f["id"]: f for f in attributes}
    if len(remaining) != len(attributes):
        raise ValueError("属性标识重复")
    result = []
    while remaining:
        available = [f for f in remaining.values() if not f.get("dependsOn") or f["dependsOn"] in {x["id"] for x in result}]
        if not available:
            raise ValueError("属性依赖不存在或形成循环")
        for field in available:
            result.append(field)
            del remaining[field["id"]]
    return result


def match_sku_rows(variants, page_rows):
    """Join by full specification values, never by rendered row index."""
    def key(specs):
        return tuple(sorted(specs.items()))
    lookup = {}
    for row in page_rows:
        k = key(row["specs"])
        if k in lookup:
            raise ValueError("发布页面存在重复规格组合")
        lookup[k] = row
    requested = {key(v["specs"]) for v in variants}
    if len(requested) != len(variants) or requested != set(lookup):
        raise ValueError("发布页 SKU 组合与确认资料不一致，请删除不存在的组合或检查规格")
    return [(variant, lookup[key(variant["specs"])]) for variant in variants]


def check_fields(expected, actual):
    known = {field["id"]: field for field in expected}
    observed = {field["id"]: field for field in actual}
    if len(observed) != len(actual):
        raise ValueError("发布页属性标识重复")
    for field in actual:
        if field.get("required") and field["id"] not in known:
            raise ValueError("发布页出现未映射的必填属性：" + field["label"])
    for field in expected:
        page_field = observed.get(field["id"])
        if not page_field or page_field["control"] != field["control"]:
            raise ValueError("发布页属性控件已变化：" + field["label"])
        if field["control"] in ("select", "multi_select"):
            values = field["value"] if isinstance(field["value"], list) else [field["value"]]
            if any(v not in page_field.get("options", []) for v in values):
                raise ValueError("发布页不支持属性值：" + field["label"])


def execute_product(client, product, operations):
    """operations maps these names to existing ShadowBot subflows/functions:

    context() -> {shopId, categoryId}
    title(text), images(kind, paths), shipping(template_name)
    fields() -> [{id,label,control,required,options}]
    attribute(field) handles text/select/multi_select/number by label or ID
    specifications(variants) creates ONLY the requested valid combinations
    sku_rows() -> [{specs:{target_dimension:value}, ...opaque row handle...}]
    sku(variant, row) fills exact row price/stock/image
    verify(product) -> bool reads back form values and validates errors
    publish() -> nonempty target listing ID, after checking platform response

    Existing flow owns opening/closing browser windows and final run reporting.
    """
    required = {"context", "title", "images", "shipping", "fields", "attribute", "specifications", "sku_rows", "sku", "verify", "publish"}
    missing = required - operations.keys()
    if missing:
        raise ValueError("影刀尚未接入这些操作：" + ", ".join(sorted(missing)))
    if product.get("state") != "claimed":
        raise ValueError("商品不处于可执行状态；发布中或待核实的商品不得重复执行")
    stopped = threading.Event()
    failures = []
    def keep_alive():
        while not stopped.wait(60):
            try:
                client.heartbeat(product["id"], "动态填写手机壳")
            except Exception as exc:
                failures.append(exc)
                return
    client.heartbeat(product["id"], "校验目标店铺和类目")
    heartbeat = threading.Thread(target=keep_alive, daemon=True)
    heartbeat.start()
    started = False
    try:
        context = operations["context"]()
        resolved = product["resolved"]
        if context.get("shopId") != product["target"]["shopId"] or context.get("categoryId") != resolved["categoryId"]:
            raise ValueError("当前发布页面的店铺或类目与确认资料不一致")
        operations["title"](product["title"])
        for kind in ("main", "detail"):
            operations["images"](kind, resolved["images"][kind])
        operations["shipping"](product["target"]["shippingTemplate"])
        attributes = ordered_attributes(resolved["attributes"])
        # Re-read after every upstream field; dependent options may have changed.
        known = {f["id"] for f in attributes}
        for field in attributes:
            actual = operations["fields"]()
            if any(f.get("required") and f["id"] not in known for f in actual):
                raise ValueError("页面出现未映射的必填属性")
            check_fields([field], [f for f in actual if f["id"] == field["id"]])
            operations["attribute"](field)
        check_fields(attributes, operations["fields"]())
        operations["specifications"](resolved["variants"])
        for variant, row in match_sku_rows(resolved["variants"], operations["sku_rows"]()):
            operations["sku"](variant, row)
        if failures:
            raise RuntimeError("服务心跳中断，请检查当前任务状态")
        if operations["verify"](product) is not True:
            raise ValueError("发布页面回读校验未通过")
        # If this request loses its response, publishing is NOT clicked. The
        # service can still conservatively retain a pending-verification record.
        client.event(product, "publishing")
        started = True
        listing_id = str(operations["publish"]() or "").strip()
        if not listing_id:
            raise ValueError("发布后没有读到抖店商品 ID")
        client.event(product, "success", listingId=listing_id)
        return listing_id
    except Exception as exc:
        try:
            client.event(product, "pending_verification" if started else "failed", message=str(exc))
        except Exception:
            # Service retains the publishing marker and classifies it on timeout.
            pass
        raise
    finally:
        stopped.set()
        heartbeat.join(timeout=2)
