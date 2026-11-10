"""Small HTTP boundary for link import and RPA product handshakes."""
import json
import re
from urllib.parse import parse_qs

from phonecase_ui import PAGE
from phonecase_attributes import fixed_template


def handle_get(handler, parsed):
    path = parsed.path
    if path == "/phonecase/oauth/callback":
        if handler.client_address[0] not in ("127.0.0.1", "::1") or handler.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
            raise handler.scheduler.links.Error(403, "授权回调仅限本机")
        query = parse_qs(parsed.query)
        handler.scheduler.cloud_imports.callback(query.get("code", [""])[0], query.get("state", [""])[0])
        handler._send(200, '<meta charset="utf-8"><p>授权完成。</p><a href="/phonecase">返回手机壳搬货</a>'.encode(), "text/html; charset=utf-8")
        return True
    if path == "/phonecase":
        handler._check_loopback()
        handler._send(200, PAGE.encode(), "text/html; charset=utf-8")
        return True
    if not path.startswith("/api/v1/phonecase/"):
        return False
    handler._check_loopback()
    scheduler = handler.scheduler
    if path == "/api/v1/phonecase/state":
        handler._json(200, {"cloud": scheduler.cloud_imports.public_config(), "imports": scheduler.cloud_imports.list(),
                            "products": scheduler.links.list(), "template": fixed_template(scheduler.cloud_imports.config().get("template", {}))})
    elif match := re.fullmatch(r"/api/v1/phonecase/products/([a-z0-9-]+)", path):
        handler._json(200, scheduler.links.get(match[1]))
    elif match := re.fullmatch(r"/api/v1/phonecase/products/([a-z0-9-]+)/image", path):
        row = scheduler.links.get(match[1])
        image_id = parse_qs(parsed.query).get("id", [""])[0]
        material = next((m for m in row["document"]["materials"] if m["id"] == image_id), None)
        if not material:
            raise scheduler.links.Error(404, "图片不存在")
        root = scheduler.links.root(row["batch_id"]).resolve()
        image = (root / material["relativePath"]).resolve()
        if not image.is_relative_to(root) or not image.is_file():
            raise scheduler.links.Error(404, "图片不存在")
        handler._send(200, image.read_bytes(), "image/jpeg")
    else:
        return False
    return True


def handle_post(handler, path):
    match = re.fullmatch(r"/api/v1/runs/([^/]+)/products(?:/([^/]+)/result)?", path)
    if match:
        payload = handler._body_json()
        token = str(payload.pop("runToken", ""))
        if match[2]:
            result = handler.scheduler.links.product_event(match[1], token, match[2], payload)
        else:
            result = handler.scheduler.links.products(match[1], token)
        handler._json(200, result)
        return True
    if not path.startswith("/api/v1/phonecase/"):
        return False
    scheduler = handler.scheduler
    payload = handler._body_json(max_bytes=4_000_000)
    cloud = scheduler.cloud_imports
    if path == "/api/v1/phonecase/config":
        result = cloud.configure(payload)
    elif path == "/api/v1/phonecase/authorize":
        result = cloud.authorize(handler.server.server_address[1])
    elif path == "/api/v1/phonecase/imports":
        result = cloud.create(payload)
        cloud.kick()
    elif path == "/api/v1/phonecase/template":
        payload = fixed_template(payload)
        with cloud.lock:
            config = cloud.config()
            config["template"] = payload
            cloud.save_config(config)
        result = {"saved": True}
    elif match := re.fullmatch(r"/api/v1/phonecase/imports/([a-f0-9]+)/retry", path):
        result = cloud.retry(match[1])
        cloud.kick()
    elif match := re.fullmatch(r"/api/v1/phonecase/products/([a-z0-9-]+)/(save|confirm|enqueue|resolve)", path):
        pid, action = match[1], match[2]
        if action == "save":
            result = scheduler.links.save(pid, payload.get("revision"), payload.get("document"))
        elif action == "confirm":
            result = scheduler.links.confirm(pid, payload.get("revision"))
        elif action == "enqueue":
            result = scheduler.links.enqueue(pid)
        else:
            result = scheduler.links.resolve(pid, payload)
    else:
        return False
    handler._json(200, result)
    return True
