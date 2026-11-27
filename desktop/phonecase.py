"""Phone-case link imports and immutable per-product publishing records."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from phonecase_attributes import apply_attributes
from cloud_product import filename_text, stable_id
from price_groups import with_price_groups


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def decimal(value, label):
    try:
        if isinstance(value, bool):
            raise ValueError(label + "必须为数值")
        number = Decimal(str(value))
        if not number.is_finite() or abs(number) > Decimal("1000000000"):
            raise ValueError(label + "超出有效范围")
        return number
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(label + "必须为明确数值") from exc


def sale_price(source, multiplier="1", adjustment="0"):
    price = decimal(source, "源 SKU 价格")
    factor = decimal(multiplier, "折扣系数")
    delta = decimal(adjustment, "调整额")
    result = (price * factor + delta).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return format(result, ".2f")


COLOR_NAMES = ('颜色分类', '颜色')
MODEL_NAMES = ('适应机型', '适用机型', '机型', '型号')


def model_order(names):
    """Stable series order, descending first number, then names without numbers."""
    series = {}
    def key(name):
        match = re.search(r'\d+', name)
        if not match:
            return (1, 0, 0)
        prefix = re.sub(r'\s+', '', name[:match.start()]).casefold()
        index = series.setdefault(prefix, len(series))
        return (0, index, -int(match.group()))
    return sorted(dict.fromkeys(names), key=key)


def transform_rows(doc, rows):
    dimensions = doc.get('source', {}).get('dimensions', [])
    mapping = doc.get('target', {}).get('dimensionMap', {})
    names = [mapping.get(d['id']) or d.get('name') or d['id'] for d in dimensions]
    colors = [n for n in names if n in COLOR_NAMES]
    models = [n for n in names if n in MODEL_NAMES]
    if (doc.get('pricingRuleVersion') == 'color-max-v1' and len(names) == 2
            and len(colors) == len(models) == 1
            and all(len(r['specs']) == 2 and all(isinstance(r['specs'].get(n), str)
                    and r['specs'][n].strip() for n in (colors[0], models[0])) for r in rows)):
        maxima = {}
        for row in rows:
            try:
                value = decimal(row['sourcePrice'], '源 SKU 价格')
            except ValueError:
                continue
            color = row['specs'][colors[0]]
            maxima[color] = max(maxima.get(color, value), value)
        for row in rows:
            value = maxima.get(row['specs'][colors[0]])
            row['salePrice'] = sale_price(value, '1', doc.get('pricing', {}).get('adjustment', '0')) if value is not None else None
    if not doc.get('sortModelsDescending') or len(models) != 1:
        return
    model = models[0]
    if any(not isinstance(r['specs'].get(model), str) for r in rows):
        return
    by_id = {r['id']:r for r in rows}
    original = doc.get('originalSource', {}).get('variants', [])
    original_rows = [by_id[v['id']] for v in original if v.get('id') in by_id]
    ordered = model_order(r['specs'][model] for r in original_rows + rows)
    ranks = {name:i for i,name in enumerate(ordered)}
    color_order = {}
    if len(colors) == 1:
        color_order = {name:i for i,name in enumerate(dict.fromkeys(r['specs'].get(colors[0]) for r in rows))}
    rows.sort(key=lambda r:(color_order.get(r['specs'].get(colors[0]),0) if color_order else 0, ranks[r['specs'][model]]))
    # Ordered arrays survive canonical JSON dictionary-key sorting.
    doc['modelOptions'] = ordered
    for dim, name in zip(dimensions, names):
        if name == model:
            values = dim.get('values', {})
            dim['valueOrder'] = sorted(values, key=lambda key:ranks.get(values[key], len(ranks)))
    row_order = {r['id']:i for i,r in enumerate(rows)}
    doc['source']['variants'].sort(key=lambda v:row_order[v['id']])


def prepare(document, material_root: Path):
    """Convert for the existing HTTP flow; missing business values stay empty."""
    doc = copy.deepcopy(document)
    if 'selectedSpecValues' in doc:
        doc['source'] = copy.deepcopy(doc['originalSource'])
        chosen = doc['selectedSpecValues']
        doc['source']['variants'] = [v for v in doc['source']['variants']
                                    if all(value in chosen.get(key, []) for key, value in v['specs'].items())]
        for dim in doc['source']['dimensions']:
            dim['values'] = {k:v for k,v in dim['values'].items() if k in chosen.get(dim['id'], [])}
            dim['valueOrder'] = [k for k in dim.get('valueOrder', dim['values']) if k in dim['values']]
    source, target = doc.get("source", {}), doc.get("target", {})
    template = doc.get("template") or {}
    values = target.get("attributes", {})
    attributes = [{**field, "value": values.get(field["id"])}
                  for field in template.get("fields", [])
                  if values.get(field["id"]) not in (None, "", [])]
    groups = {"main": [], "detail": [], "sku": []}
    videos = []
    paths = {}
    for material in doc.get("materials", []):
        path = (material_root / material["relativePath"]).resolve()
        if not path.is_relative_to(material_root.resolve()):
            raise ValueError("材料路径超出本次批次目录")
        material["path"] = str(path)
        paths[material["id"]] = str(path)
        if material["kind"] in groups:
            groups[material["kind"]].append(str(path))
        elif material['kind'] == 'video':
            videos.append(str(path))
    dims = {dim["id"]: dim for dim in source.get("dimensions", [])}
    mapping = target.get("dimensionMap", {})
    pricing = doc.get("pricing", {})
    rows = []
    for variant in source.get("variants", []):
        specs = {}
        for key, value in variant.get("specs", {}).items():
            dim = dims.get(key, {})
            specs[mapping.get(key) or dim.get("name") or key] = dim.get("values", {}).get(value, value)
        try:
            price = sale_price(variant.get("sourcePrice"), pricing.get("multiplier", "1"), pricing.get("adjustment", "0"))
        except ValueError:
            price = None
        rows.append({"id": variant.get("id", ""), "sourceSkuId": variant.get("sourceSkuId", ""),
                     "specs": specs, "sourcePrice": variant.get("sourcePrice"), "salePrice": price,
                     "sourceStock": variant.get("sourceStock", ""), "available": variant.get("available", True),
                     "imagePath": paths.get(f"sku:{variant.get('imageIndex')}"), "stock": target.get("stock")})
    transform_rows(doc, rows)
    if doc.get('pricingRuleVersion') == 'tmall-default-v1':
        for row in rows:
            row['salePrice'] = doc.get('tmallDefaultPrice')
    for row in rows:
        if row['id'] in doc.get('manualPrices', {}):
            row['salePrice'] = doc['manualPrices'][row['id']]
    doc["skuRows"] = rows
    if source.get('sourcePlatform') == 'tmall':
        used_images = {r['imagePath'] for r in rows if r.get('imagePath')}
        groups['sku'] = [path for path in groups['sku'] if path in used_images]
    doc["resolved"] = {"attributes": attributes, "variants": rows, "images": groups, "videos": videos,
                       "categoryId": template.get("categoryId", ""), "categoryName": template.get("categoryName", "手机壳"),
                       "templateVersion": digest(template)}
    return doc, []


class LinkProducts:
    def __init__(self, scheduler, error_type):
        self.scheduler, self.Error = scheduler, error_type
        with scheduler._connection() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS link_products (
                    id TEXT PRIMARY KEY, batch_id TEXT NOT NULL UNIQUE REFERENCES batches(id) ON DELETE CASCADE,
                    source_key TEXT NOT NULL UNIQUE, document TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL DEFAULT 'draft', snapshot_hash TEXT NOT NULL DEFAULT '',
                    run_id TEXT, listing_id TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
                    publish_attempts INTEGER NOT NULL DEFAULT 0
                );
            """)

    def list(self):
        with self.scheduler._connection() as c:
            return [dict(r) for r in c.execute("SELECT id,batch_id,revision,state,listing_id,message FROM link_products ORDER BY rowid DESC")]

    def get(self, product_id):
        with self.scheduler._connection() as c:
            row = c.execute("SELECT * FROM link_products WHERE id=?", (product_id,)).fetchone()
            if not row:
                raise self.Error(404, "商品不存在")
            result = dict(row)
            result["document"] = json.loads(result["document"])
            if result["state"] == "draft":
                result["document"] = apply_attributes(result["document"])
                result["document"], _ = prepare(result["document"], self.root(result['batch_id']))
            return result

    def root(self, batch_id):
        return self.scheduler.media.root(batch_id) if hasattr(self.scheduler,'media') else self.scheduler.batches_dir / batch_id / "p4"

    def create(self, source_key, source, materials, settings=None):
        """materials are already verified cached images, never paths from cloud JSON."""
        with self.scheduler.cloud_imports.lock:
            with self.scheduler._connection() as c:
                existing = c.execute("SELECT id FROM link_products WHERE source_key=?", (source_key,)).fetchone()
            replacing = False
            if existing:
                current = self.get(existing[0])
                replacing = bool(settings and settings.get('previous_product_id') == current['id']
                                 and current['document'].get('transferItemId') == settings['id']
                                 and current['state'] == 'cancelled')
                if not replacing:
                    return current
            batch_id = self.scheduler.create_batch()["batchId"]
            pid = "product-" + uuid.uuid4().hex[:16]
            root = self.root(batch_id)
            identity = str(source.get("sourceProductId") or pid)
            style_code = ('tb-' if source.get('sourcePlatform') == 'tmall' else 'dy-') + (identity if re.fullmatch(r"[0-9]{1,40}", identity) else stable_id("", [source_key]))
            folder = root / "手机壳" / style_code
            folder.mkdir(parents=True)
            for name in ("页面展示主图", "1比1主图", "详情图", "SKU图", "白底图", "材质卖点图"):
                (folder / name).mkdir(exist_ok=True)
            title_processing = (settings or {}).get('titleProcessing')
            listing_title = title_processing['title'] if title_processing else source.get('title') or ''
            (folder / "标题.txt").write_text(listing_title, encoding="utf-8-sig")
            from media_store import file_hash
            entries, auxiliary = [], []
            import shutil
            if not any(item['kind'] == 'detail' for item in materials):
                materials = list(materials) + [dict(item, kind='detail') for item in materials if item['kind'] == 'main']
            for item in materials:
                number = item['index'] + 1
                if item['kind'] == 'main':
                    destination = folder / "页面展示主图" / f"页面展示主图 ({number}).jpg"
                elif item['kind'] == 'detail':
                    destination = folder / "详情图" / f"详情页_{number:02d}.jpg"
                elif item['kind'] == 'video':
                    destination = folder / '主图视频' / f'主图视频_{number:02d}.mp4'
                    destination.parent.mkdir(exist_ok=True)
                else:
                    destination = folder / "SKU图" / f"SKU-{style_code}-{number:02d}-{filename_text(item.get('name'))}.jpg"
                shutil.copyfile(item["path"], destination)
                if item['kind'] == 'main':
                    extra = folder / "1比1主图" / f"主图 ({number}).jpg"
                    shutil.copyfile(destination, extra)
                    auxiliary.append({'kind':'main-copy','relativePath':extra.relative_to(root).as_posix(),
                                      'sourceUrl':item.get('sourceUrl',''),'sha256':hashlib.sha256(extra.read_bytes()).hexdigest()})
                entries.append({"id": f"{item['kind']}:{item['index']}", "kind": item["kind"],
                    "relativePath": destination.relative_to(root).as_posix(),
                    "sha256": file_hash(destination), 'sourceUrl':item.get('sourceUrl','')})
            document = {"originalSource": copy.deepcopy(source), "source": source, "title": source.get("title", ""), "materials": entries,
                "template": {}, "pricing": {"multiplier": "1", "adjustment": "0"},
                "target": {"shopId": "", "shippingTemplate": "", "stock": 1, "attributes": {}, "dimensionMap": {}}}
            document.update(styleCode=style_code, materialDir=str(folder.resolve()), auxiliaryMaterials=auxiliary)
            if title_processing:
                document.update(title=listing_title, titleProcessing=copy.deepcopy(title_processing))
            if settings:
                document.update(ownerId=settings["owner"], transferItemId=settings["id"])
                for field, default in (('listingBrand',''), ('listingManufacturer',''), ('sortModelsDescending',False), ('pricingRuleVersion','legacy'), ('tmallDefaultPrice',None), ('tmallExcludedKeywords',[])):
                    document[field] = settings.get(field,default)
                document["pricing"] = {"multiplier": "1", "adjustment": settings["adjustment"]}
                document["target"]["stock"] = settings["stock"]
                if source.get('sourcePlatform') == 'tmall':
                    document['pricingRuleVersion'] = 'tmall-default-v1'
                    document['pricing']['adjustment'] = '0.00'
            from listing_settings import current_settings
            document["initialListingSettings"] = current_settings(document)
            document = apply_attributes(document)
            document, _ = prepare(document, root)
            with self.scheduler._transaction() as c:
                if replacing:
                    c.execute("UPDATE link_products SET source_key=? WHERE id=? AND source_key=? AND state='cancelled'",
                              ('archived:'+current['id'],current['id'],source_key))
                c.execute("INSERT INTO link_products (id,batch_id,source_key,document) VALUES (?,?,?,?)", (pid, batch_id, source_key, encode(document)))
            product = self.get(pid)
            self.scheduler.media.register_product(product)
            return product

    def save(self, product_id, revision, document):
        if not isinstance(document, dict):
            raise self.Error(400, "商品资料必须为对象")
        row = self.get(product_id)
        if row["state"] not in ("draft", "confirmed"):
            raise self.Error(409, "商品已进入执行队列，资料已冻结")
        # The downloaded media inventory is owned by the service.
        document["materials"] = row["document"]["materials"]
        for key in ("styleCode", "materialDir", "listingBrand", "listingManufacturer", "sortModelsDescending", "pricingRuleVersion", "auxiliaryMaterials", "manualPrices", "tmallDefaultPrice", "tmallExcludedKeywords", "selectedSpecValues", "initialListingSettings", "titleProcessing"):
            if key in row["document"]:
                document[key] = row["document"][key]
            else:
                document.pop(key, None)
        document["originalSource"] = row["document"].get("originalSource", row["document"]["source"])
        try:
            document = apply_attributes(document)
            prepared, errors = prepare(document, self.root(row["batch_id"]))
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise self.Error(422, "商品结构无效：" + str(exc)) from exc
        with self.scheduler._transaction() as c:
            updated = c.execute("UPDATE link_products SET document=?,revision=revision+1,state='draft',snapshot_hash='' WHERE id=? AND revision=? AND state IN ('draft','confirmed')",
                (encode(prepared), product_id, revision)).rowcount
            if not updated:
                raise self.Error(409, "资料版本已变化，请重新读取")
        self.write_title(row["batch_id"], prepared)
        return {**self.get(product_id), "errors": errors, "preview": prepared.get("resolved")}

    def write_title(self, batch_id, document):
        if document.get("materialDir"):
            folder = Path(document["materialDir"]).resolve()
            if not folder.is_relative_to(self.root(batch_id).resolve()):
                raise ValueError("材料路径超出本次批次目录")
            (folder / "标题.txt").write_text(document.get("title") or "", encoding="utf-8-sig")

    def confirm(self, product_id, revision):
        row = self.get(product_id)
        if row["state"] != "draft" or row["revision"] != revision:
            raise self.Error(409, "请重新读取并确认最新草稿")
        prepared, errors = prepare(apply_attributes(row["document"]), self.root(row["batch_id"]))
        self.write_title(row["batch_id"], prepared)
        with self.scheduler._transaction() as c:
            if not c.execute("UPDATE link_products SET document=?,snapshot_hash=?,state='confirmed' WHERE id=? AND revision=? AND state='draft'",
                    (encode(prepared), digest(prepared), product_id, revision)).rowcount:
                raise self.Error(409, "资料版本已变化")
        return self.get(product_id)

    def enqueue(self, product_id):
        row = self.get(product_id)
        if row["state"] in ("queued", "claimed", "publishing", "success"):
            return row
        if row["state"] != "confirmed":
            raise self.Error(409, "请先确认本次上架资料")
        if digest(row["document"]) != row["snapshot_hash"]:
            raise self.Error(409, "冻结资料发生变化，请重新确认")
        with self.scheduler._transaction() as c:
            self.enqueue_in_transaction(c, row)
        self.scheduler.advance_queue()
        return self.get(product_id)

    def enqueue_in_transaction(self, c, row):
        """Queue the frozen product within a caller-owned transaction."""
        product_id, batch_id = row['id'], row['batch_id']
        if not c.execute("UPDATE link_products SET state='queued' WHERE id=? AND state='confirmed' AND revision=?",
                         (product_id, row["revision"])).rowcount:
            raise self.Error(409, "商品状态已变化")
        c.execute("UPDATE batch_apps SET uploaded=1,root_name='手机壳',material_path=?,status='pending',validation_json=? WHERE batch_id=? AND app_id='p4'",
            (str(self.root(batch_id).resolve()), encode({"ok": True, "mode": "link", "listingRelative": "手机壳", "products": ["手机壳/" + row["document"].get("styleCode", product_id)]}), batch_id))
        from main import timestamp, now_local
        c.execute("UPDATE batches SET status='submitted',submitted_at=? WHERE id=?", (timestamp(), batch_id))
        c.execute("UPDATE night_queue SET status='completed' WHERE batch_id=? AND status IN ('queued','running')", (batch_id,))
        queue_id = now_local().isoformat(timespec="microseconds") + "-link-" + uuid.uuid4().hex
        c.execute("INSERT INTO night_runs (run_date,status,queue_mode,created_at,message) VALUES (?,'queued','fifo',?,'手机壳确认发布')", (queue_id, timestamp()))
        c.execute("INSERT INTO night_queue (run_date,position,batch_id,status) VALUES (?,0,?,'queued')", (queue_id, batch_id))

    def claim_info(self, c, batch_id, run_id):
        row = c.execute("SELECT id,state FROM link_products WHERE batch_id=?", (batch_id,)).fetchone()
        if not row:
            return {}
        if row["state"] not in ("queued", "failed"):
            raise self.Error(409, "商品已发布或待核实，禁止重复发布")
        c.execute("UPDATE link_products SET run_id=?,state='claimed' WHERE id=?", (run_id, row["id"]))
        return {"mode": "link", "productIds": [row["id"]], "productEndpoint": f"/api/v1/runs/{run_id}/products"}

    def authorize(self, c, run_id, token):
        run = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not run or not self.scheduler._token_matches(run, token):
            raise self.Error(404, "运行任务不存在或令牌无效")
        if run["app_id"] != "p4" or run["status"] not in ("running", "timeout_waiting_exit"):
            raise self.Error(409, "当前运行任务未处于有效执行状态")
        row = c.execute("SELECT * FROM link_products WHERE batch_id=? AND run_id=?", (run["batch_id"], run_id)).fetchone()
        if not row:
            raise self.Error(404, "当前任务不是链接上架")
        return row

    def products(self, run_id, token):
        with self.scheduler._connection() as c:
            row = self.authorize(c, run_id, token)
            doc = json.loads(row["document"])
            if digest(doc) != row["snapshot_hash"]:
                raise self.Error(409, "本次上架资料版本已变化")
            return {"products": [{"id": row["id"], "revision": row["revision"], "state": row["state"],
                                  "snapshotHash": row["snapshot_hash"], "productId": row["id"], **with_price_groups(doc)}]}

    def product_event(self, run_id, token, product_id, payload):
        event = payload.get("status")
        if event not in ("publishing", "success", "failed", "pending_verification"):
            raise self.Error(400, "无效商品状态")
        with self.scheduler._transaction() as c:
            row = self.authorize(c, run_id, token)
            if row["id"] != product_id or payload.get("snapshotHash") != row["snapshot_hash"]:
                raise self.Error(409, "商品或资料版本不匹配")
            if row["state"] in ("success", "pending_verification"):
                if row["state"] == event and (event != "success" or row["listing_id"] == str(payload.get("listingId", ""))):
                    return {"accepted": True, "duplicate": True, "status": event}
                raise self.Error(409, "商品已发布或待核实，请先核对店铺")
            listing_id = str(payload.get("listingId") or "").strip()
            if event == "success" and (row["state"] != "publishing" or not listing_id):
                raise self.Error(422, "成功回报须有发布开始记录和抖店商品 ID")
            if event == "publishing":
                if row["state"] != "claimed":
                    raise self.Error(409, "发布已开始，请核实商品状态")
                c.execute("UPDATE link_products SET publish_attempts=publish_attempts+1 WHERE id=?", (product_id,))
            if event == "failed" and row["state"] == "publishing":
                event = "pending_verification"
            c.execute("UPDATE link_products SET state=?,listing_id=?,message=? WHERE id=?",
                (event, listing_id, str(payload.get("message", ""))[:1000], product_id))
        return {"accepted": True, "status": event}

    def finish_run(self, c, run, result):
        row = c.execute("SELECT * FROM link_products WHERE batch_id=?", (run["batch_id"],)).fetchone()
        if not row:
            return
        state = row["state"]
        if result.get("status") == "success" and row["run_id"] == run["id"] and state in ("claimed", "publishing"):
            state = "success"
            c.execute("UPDATE link_products SET state='success',message='上架流程回报成功' WHERE id=?", (row["id"],))
        elif result.get("status") == "success" and state in ("failed", "pending_verification"):
            message = "运行回报成功，但商品已明确失败或待核实，请检查发布结果"
            c.execute("UPDATE link_products SET message=? WHERE id=?", (message,row["id"]))
            result["message"] = message
        elif state in ("queued", "claimed", "publishing"):
            state = "pending_verification" if state == "publishing" else "failed"
            c.execute("UPDATE link_products SET state=?,message='执行中断，需检查商品状态' WHERE id=?", (state, row["id"]))
        if state != "success":
            result.update(status="partial_failed", processedProducts=[], failedProducts=[row["id"]])
        else:
            result.update(status="success", processedProducts=[row["id"]], failedProducts=[])

    def resolve(self, product_id, payload):
        with self.scheduler._transaction() as c:
            row = c.execute("SELECT * FROM link_products WHERE id=?", (product_id,)).fetchone()
            if not row or row["state"] != "pending_verification":
                raise self.Error(409, "商品未处于待核实状态")
            run = c.execute("SELECT status FROM runs WHERE id=?", (row["run_id"],)).fetchone()
            if run and run["status"] in ("running", "timeout_waiting_exit", "waiting_claim"):
                raise self.Error(409, "请先停止并结束影刀运行，再核实商品")
            if payload.get("verifiedAbsent") is True:
                state, listing_id = "failed", ""
            elif str(payload.get("listingId", "")).strip():
                state, listing_id = "success", str(payload["listingId"]).strip()
            else:
                raise self.Error(422, "请填写已找到的商品 ID，或明确确认店铺中未发布")
            c.execute("UPDATE link_products SET state=?,listing_id=?,message='人工核实' WHERE id=?", (state, listing_id, product_id))
        return self.get(product_id)

    def guard_retry(self, batch_id):
        with self.scheduler._connection() as c:
            row = c.execute("SELECT state,publish_attempts FROM link_products WHERE batch_id=?", (batch_id,)).fetchone()
        if row and (row["state"] != "failed" or row["publish_attempts"] >= 3):
            raise self.Error(409, "链接商品仅允许对已确认失败且未发布的记录重试")
