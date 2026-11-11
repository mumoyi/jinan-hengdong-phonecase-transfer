"""影刀流程可复用的本地 HTTP 握手客户端。

影刀可以用命令行/脚本步骤调用本文件，也可以按同样的 JSON 请求直接配置 HTTP 步骤。
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from http.client import HTTPConnection
from urllib.parse import quote


@dataclass
class RunContext:
    run_id: str
    run_token: str
    batch_id: str
    app_id: str
    material_root: str
    attempt: int
    listing_root: str = ""
    publish_options: dict = field(default_factory=dict)
    mode: str = "directory"
    product_ids: list[str] = field(default_factory=list)


class HandshakeError(RuntimeError):
    pass


def to_wire(context: RunContext) -> dict:
    return {
        "runId": context.run_id,
        "runToken": context.run_token,
        "batchId": context.batch_id,
        "appId": context.app_id,
        "materialRoot": context.material_root,
        "listingRoot": context.listing_root,
        "attempt": context.attempt,
        **({"mode": context.mode, "productIds": context.product_ids} if context.mode == "link" else {}),
        **({"publishOptions": context.publish_options} if context.publish_options else {}),
    }


class HandshakeClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 8788, timeout: int = 15):
        self.host = host
        self.port = port
        self.timeout = timeout

    def _post(self, path: str, payload: dict) -> dict:
        connection = HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            connection.request("POST", path, body=body, headers={"Content-Type": "application/json", "Accept": "application/json"})
            response = connection.getresponse()
            raw = response.read()
        finally:
            connection.close()
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise HandshakeError(f"服务返回了无效 JSON（HTTP {response.status}）") from error
        if response.status >= 400:
            raise HandshakeError(value.get("error", f"HTTP {response.status}"))
        return value

    def claim(self, app_id: str, trigger_file: str) -> RunContext | None:
        result = self._post("/api/v1/runs/claim", {"appId": app_id, "triggerFile": trigger_file})
        if result.get("action") == "skip":
            return None
        if result.get("action") != "run":
            raise HandshakeError(f"未知领取结果：{result}")
        return RunContext(
            run_id=result["runId"], run_token=result["runToken"], batch_id=result["batchId"],
            app_id=app_id, material_root=result["materialRoot"], attempt=int(result["attempt"]),
            listing_root=result["listingRoot"],
            publish_options=result.get("publishOptions", {}),
            mode=result.get("mode", "directory"), product_ids=result.get("productIds", []),
        )

    def heartbeat(self, context: RunContext, stage: str, product: str = "", message: str = "") -> dict:
        return self._post(
            f"/api/v1/runs/{quote(context.run_id, safe='')}/heartbeat",
            {"runToken": context.run_token, "stage": stage, "product": product, "message": message},
        )

    def result(self, context: RunContext, status: str, processed: list[str] | None = None, failed: list[str] | None = None, unprocessed: list[str] | None = None, message: str = "") -> dict:
        return self._post(
            f"/api/v1/runs/{quote(context.run_id, safe='')}/result",
            {
                "runToken": context.run_token, "status": status,
                "processedProducts": processed or [], "failedProducts": failed or [],
                "unprocessedProducts": unprocessed or [], "message": message,
            },
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="影刀串行调度 HTTP 握手")
    parser.add_argument("action", choices=("claim", "heartbeat", "result"))
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--trigger-file", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--run-token", default="")
    parser.add_argument("--stage", default="")
    parser.add_argument("--product", default="")
    parser.add_argument("--status", choices=("success", "partial_failed", "skipped"), default="success")
    parser.add_argument("--processed", action="append", default=[])
    parser.add_argument("--failed", action="append", default=[])
    parser.add_argument("--unprocessed", action="append", default=[])
    parser.add_argument("--message", default="")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()
    client = HandshakeClient(port=args.port)
    try:
        if args.action == "claim":
            result = client.claim(args.app_id, args.trigger_file)
            print(json.dumps({"action": "skip"} if result is None else {"action": "run", **to_wire(result)}, ensure_ascii=False))
        else:
            if not args.run_id or not args.run_token:
                parser.error("heartbeat/result 需要 --run-id 和 --run-token")
            context = RunContext(args.run_id, args.run_token, "", args.app_id, "", 1)
            if args.action == "heartbeat":
                result = client.heartbeat(context, args.stage, args.product, args.message)
            else:
                result = client.result(context, args.status, args.processed, args.failed, args.unprocessed, args.message)
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except (HandshakeError, OSError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
