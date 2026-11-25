"""Customer interface and unchanged ShadowBot product protocol."""
import json
import re
from urllib.parse import parse_qs
from phonecase_ui import PAGE
from link_input import parse_links
from cloud_imports import CloudError
from price_groups import with_price_groups


def handle_get(handler, parsed):
    path = parsed.path
    if path in ("/", "/phonecase"):
        handler._check_loopback()
        handler._send(200,PAGE.encode(),"text/html; charset=utf-8")
        return True
    if not path.startswith("/api/v1/transfer/"):
        return False
    handler._check_loopback()
    service = handler.scheduler.transfer
    if path == "/api/v1/transfer/state":
        handler._json(200,service.state())
    elif path == '/api/v1/transfer/brands':
        handler._json(200,service.brands())
    elif path == '/api/v1/transfer/manufacturers':
        handler._json(200,service.manufacturers())
    elif path == '/api/v1/transfer/directories':
        handler._json(200,handler.scheduler.media.public(service.owner()))
    elif path == '/api/v1/transfer/media/preview':
        handler._json(200,handler.scheduler.media.cleanup_preview(service.owner()))
    elif match := re.fullmatch(r'/api/v1/transfer/excel/([a-f0-9]+)',path):
        handler._json(200,handler.scheduler.excel.get(service.owner(),match[1]))
    elif path == '/api/v1/transfer/listing-batches':
        from listing_history import read
        handler._json(200,read(service))
    elif match := re.fullmatch(r'/api/v1/transfer/listing-batches/(\d+)',path):
        from listing_history import read
        handler._json(200,read(service,int(match[1])))
    elif path == "/api/v1/transfer/errors":
        handler._json(200,{"events":handler.scheduler.flow_errors()})
    elif match := re.fullmatch(r'/api/v1/transfer/products/([a-z0-9-]+)/specs',path):
        from spec_selection import preview
        handler._json(200,preview(service,match[1]))
    elif path == "/api/v1/transfer/logs":
        # Only business events; never export account DB, run tokens or raw credentials.
        state = service.state()
        report = {"service":"手机壳搬货", "assistant":state["assistant"],
                  "flowErrors":handler.scheduler.flow_errors(),
                  "items":[{k:v for k,v in item.items() if k in ("id","status","message","productState","productMessage")} for item in state["items"]]}
        handler.send_response(200)
        data = json.dumps(report,ensure_ascii=False,indent=2).encode()
        handler.send_header("Content-Type","application/json; charset=utf-8")
        handler.send_header("Content-Disposition",'attachment; filename="transfer-log.json"')
        handler.send_header("Content-Length",str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
    elif match := re.fullmatch(r"/api/v1/transfer/products/([a-z0-9-]+)(/image)?",path):
        row = service.product(match[1])
        if not match[2]:
            handler._json(200,{**row, "document": with_price_groups(row["document"]), 'media':handler.scheduler.media.state(row['id'])})
        else:
            image_id = parse_qs(parsed.query).get("id",[""])[0]
            material = next((m for m in row["document"]["materials"] if m["id"]==image_id),None)
            if not material or material['kind']=='video':
                raise service.Error(404,"图片不存在")
            root = handler.scheduler.links.root(row["batch_id"]).resolve()
            image = (root/material["relativePath"]).resolve()
            if not image.is_relative_to(root) or not image.is_file():
                raise service.Error(404,"图片不存在")
            handler._send(200,image.read_bytes(),"image/jpeg")
    else:
        raise service.Error(404,"接口不存在")
    return True


def handle_post(handler,path):
    match = re.fullmatch(r"/api/v1/runs/([^/]+)/products(?:/([^/]+)/result)?",path)
    if match:
        payload = handler._body_json()
        token = str(payload.pop("runToken",""))
        result = handler.scheduler.links.product_event(match[1],token,match[2],payload) if match[2] else handler.scheduler.links.products(match[1],token)
        handler._json(200,result)
        return True
    if not path.startswith("/api/v1/transfer/"):
        return False
    body = handler._body_json(max_bytes=29_000_000 if path=='/api/v1/transfer/excel' else 4_000_000)
    scheduler = handler.scheduler
    service = scheduler.transfer
    if path == '/api/v1/transfer/auto-shutdown':
        result = scheduler.auto_shutdown.set(body.get('enabled'))
    elif path == '/api/v1/transfer/items/bulk-preview':
        from bulk_publish import preview
        result = preview(service,body)
    elif path == '/api/v1/transfer/items/bulk-publish':
        from bulk_publish import execute
        result = execute(service,body)
    elif match := re.fullmatch(r'/api/v1/transfer/items/([a-f0-9]+)/retry-trigger',path):
        from listing_retry import manual
        result = manual(service,match[1],body)
    elif path == '/api/v1/transfer/items/bulk-cancel':
        from bulk_publish import cancel_items
        result = cancel_items(service,body)
    elif path == '/api/v1/transfer/listing-settings/preview':
        from listing_settings import preview
        result = preview(service,body)
    elif path == '/api/v1/transfer/listing-settings/save':
        from listing_settings import execute
        result = execute(service,body)
    elif path == '/api/v1/transfer/prices/preview':
        from manual_prices import preview
        result = preview(service,body)
    elif path == '/api/v1/transfer/prices/save':
        from manual_prices import save_prices
        result = save_prices(service,body)
    elif match := re.fullmatch(r'/api/v1/transfer/products/([a-z0-9-]+)/specs',path):
        from spec_selection import save
        result = save(service,match[1],body)
    elif path == '/api/v1/transfer/excel':
        result = scheduler.excel.submit(service.owner(),body)
    elif path == '/api/v1/transfer/brands':
        result = service.brands(body.get('name'),body.get('remove') is True)
    elif path == '/api/v1/transfer/manufacturers':
        result = service.manufacturers(body.get('name'),body.get('remove') is True)
    elif path == '/api/v1/transfer/directories':
        result = scheduler.media.directories(body)
    elif path == '/api/v1/transfer/directories/open':
        service.owner()
        field=body.get('field')
        if field not in ('mediaDirectory','signalDirectory'):raise service.Error(400,'请选择目录')
        import os
        os.startfile(scheduler.media.config()[field])
        result={'opened':True}
    elif path == '/api/v1/transfer/media/cleanup':
        result = scheduler.media.enqueue(service.owner(),'cleanup',{},body.get('requestId'))
        scheduler.media.kick()
    elif path == "/api/v1/transfer/login":
        try:
            result = scheduler.cloud_imports.login(str(body.get("username","")),str(body.get("password","")))
        except (CloudError, OSError, ValueError) as exc:
            raise service.Error(getattr(exc, "status", 502), str(exc)) from exc
    elif path == "/api/v1/transfer/logout":
        try:
            result = scheduler.cloud_imports.logout()
        except (CloudError, OSError, ValueError) as exc:
            raise service.Error(getattr(exc, "status", 502), str(exc)) from exc
    elif path == "/api/v1/transfer/parse":
        result = parse_links(body.get("text",""))
    elif path == "/api/v1/transfer/settings":
        with scheduler.cloud_imports.lock:
            result = service.save_defaults(body)
    elif path == "/api/v1/transfer/batches":
        with scheduler.cloud_imports.lock:
            result = service.submit(body)
        scheduler.cloud_imports.kick()
    elif path == "/api/v1/transfer/publish":
        with scheduler.cloud_imports.lock:
            from listing_settings import manual_publish
            result = manual_publish(service,body.get("productIds",[]),body)
    elif path == "/api/v1/transfer/items/delete":
        with scheduler.cloud_imports.lock:
            scheduler.media.guard()
            result = service.remove(body.get("itemIds",[]))
    elif path == "/api/v1/transfer/items/start":
        with scheduler.cloud_imports.lock:
            scheduler.media.guard()
            from listing_settings import manual_items
            result = manual_items(service,body.get("itemIds",[]),body)
    elif match := re.fullmatch(r"/api/v1/transfer/items/([a-f0-9]+)/trigger",path):
        with scheduler.cloud_imports.lock:
            from listing_settings import manual_items
            result = manual_items(service,[match[1]],body)
    elif match := re.fullmatch(r"/api/v1/transfer/items/([a-f0-9]+)/cancel",path):
        with scheduler.cloud_imports.lock:
            result = service.cancel(match[1],body.get('runId'))
    elif match := re.fullmatch(r"/api/v1/transfer/items/([a-f0-9]+)/reset",path):
        if body.get("mode") == "republish":
            from listing_settings import manual_items
            result = manual_items(service,[match[1]],body, "republish")
        else:
            result = service.reset(match[1],body)
        scheduler.cloud_imports.kick()
    elif match := re.fullmatch(r"/api/v1/transfer/items/([a-f0-9]+)/retry",path):
        with scheduler.cloud_imports.lock:
            with scheduler._connection() as c:
                item = c.execute("SELECT product_id,status FROM transfer_items WHERE id=? AND owner=? AND deleted=0",(match[1],service.owner())).fetchone()
            if item and item["product_id"] and item["status"]=="ready":
                from listing_settings import manual_items
                result = manual_items(service,[match[1]],body)
            else:
                result = service.retry(match[1])
        scheduler.cloud_imports.kick()
    elif match := re.fullmatch(r"/api/v1/transfer/products/([a-z0-9-]+)/resolve",path):
        with scheduler.cloud_imports.lock:
            service.product(match[1])
            result = scheduler.links.resolve(match[1],body)
    elif path == "/api/v1/transfer/assistant/exited":
        if body.get("confirmed") is not True:
            raise service.Error(400,"请先确认影刀已经停止")
        result = scheduler.confirm_exited(str(body.get("runId","")))
    else:
        raise service.Error(404,"接口不存在")
    handler._json(200,result)
    return True
