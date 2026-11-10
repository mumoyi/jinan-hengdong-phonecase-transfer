"""Outgoing HTTP only; durable import jobs and cached, decoded image downloads."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

from PIL import Image
from phonecase import encode
from cloud_product import convert_result

CLOUD_URL = "https://dysku.weeksir.xin"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("云端接口发生重定向，请检查服务地址")


class CloudImports:
    def __init__(self, scheduler, error_type):
        self.scheduler, self.Error = scheduler, error_type
        self.lock = threading.RLock()
        self.worker_lock = threading.Lock()
        self.worker = None
        with scheduler._connection() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS link_cloud (id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL);
                INSERT OR IGNORE INTO link_cloud VALUES (1,'{}');
                CREATE TABLE IF NOT EXISTS link_imports (
                    id TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, task_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'queued', product_id TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0, next_poll REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT ''
                );
            """)

    def config(self):
        with self.scheduler._connection() as c:
            return json.loads(c.execute("SELECT config FROM link_cloud WHERE id=1").fetchone()[0])

    def save_config(self, config):
        with self.scheduler._transaction() as c:
            c.execute("UPDATE link_cloud SET config=? WHERE id=1", (encode(config),))

    def public_config(self):
        config = self.config()
        return {"cloudUrl": CLOUD_URL, "clientId": config.get("clientId", ""),
                "authorized": bool(config.get("access_token")), "hasClientSecret": bool(config.get("clientSecret"))}

    def configure(self, payload):
        with self.lock:
            config = self.config()
            client_id = str(payload.get("clientId", "")).strip()
            if not client_id:
                raise self.Error(422, "请填写云端开放平台的 client_id")
            if client_id != config.get("clientId"):
                config = {}
            config["clientId"] = client_id
            if payload.get("clientSecret"):
                config["clientSecret"] = str(payload["clientSecret"])
            self.save_config(config)
        return self.public_config()

    def request(self, path, payload=None, form=False, authenticated=True, binary=False, retry=True):
        url = urljoin(CLOUD_URL + "/", path)
        if urlsplit(url).netloc != urlsplit(CLOUD_URL).netloc or urlsplit(url).scheme != "https":
            raise ValueError("图片和资料必须来自已配置的云端服务")
        headers = {"Accept": "image/*" if binary else "application/json"}
        config = self.config()
        if authenticated:
            if not config.get("access_token"):
                raise ValueError("请先完成云端授权")
            headers["Authorization"] = "Bearer " + config["access_token"]
        body = None
        if payload is not None:
            body = (urlencode(payload) if form else encode(payload)).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        try:
            with build_opener(NoRedirect()).open(Request(url, data=body, headers=headers), timeout=30) as response:
                limit = 30_000_000 if binary else 4_000_000
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise ValueError("云端响应超过大小限制")
                return raw if binary else json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            if exc.code == 401 and authenticated and retry and config.get("refresh_token"):
                with self.lock:
                    latest = self.config()
                    if latest.get("access_token") == config.get("access_token"):
                        tokens = self.request("/open/oauth/token", {"grant_type": "refresh_token", "refresh_token": latest["refresh_token"],
                            "client_id": latest["clientId"], "client_secret": latest.get("clientSecret", "")}, form=True, authenticated=False)
                        latest.update(tokens)
                        self.save_config(latest)
                return self.request(path, payload, form, authenticated, binary, retry=False)
            raise ValueError(f"云端 HTTP {exc.code}，请检查授权、额度和任务状态") from exc

    def authorize(self, port):
        with self.lock:
            config = self.config()
            if not config.get("clientId") or not config.get("clientSecret"):
                raise self.Error(422, "先保存该安装实例的开放平台应用 ID 和密钥")
            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            config.update(oauthState=secrets.token_urlsafe(24), oauthVerifier=verifier, oauthExpires=time.time() + 600,
                          redirectUri=f"http://127.0.0.1:{port}/phonecase/oauth/callback")
            self.save_config(config)
            query = {"response_type": "code", "client_id": config["clientId"], "redirect_uri": config["redirectUri"],
                     "state": config["oauthState"], "code_challenge": challenge, "code_challenge_method": "S256"}
        return {"url": CLOUD_URL + "/open/oauth/authorize?" + urlencode(query), "redirectUri": config["redirectUri"]}

    def callback(self, code, state):
        with self.lock:
            config = self.config()
            if not state or not secrets.compare_digest(state, config.get("oauthState", "")) or time.time() > config.get("oauthExpires", 0):
                raise self.Error(400, "授权状态无效或已过期")
            tokens = self.request("/open/oauth/token", {"grant_type": "authorization_code", "code": code,
                "client_id": config["clientId"], "client_secret": config.get("clientSecret", ""),
                "redirect_uri": config["redirectUri"], "code_verifier": config["oauthVerifier"]}, form=True, authenticated=False)
            for key in ("oauthState", "oauthVerifier", "oauthExpires"):
                config.pop(key, None)
            config.update(tokens)
            self.save_config(config)
        return {"authorized": True}

    def list(self):
        with self.scheduler._connection() as c:
            return [dict(r) for r in c.execute("SELECT * FROM link_imports ORDER BY rowid DESC")]

    def create(self, payload):
        raw = str(payload.get("url", "")).strip()
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if parsed.scheme not in ("https", "http") or not any(host == h or host.endswith("." + h) for h in ("douyin.com", "jinritemai.com", "tmall.com", "taobao.com", "tb.cn")):
            raise self.Error(422, "请填写抖音或淘宝／天猫商品链接")
        task_id = payload.get("taskId")
        if task_id is not None and (type(task_id) is not int or task_id <= 0):
            raise self.Error(422, "云端任务 ID 须为正整数")
        with self.scheduler._transaction() as c:
            existing = c.execute("SELECT * FROM link_imports WHERE url=?", (raw,)).fetchone()
            if existing:
                if existing['status'] == 'submit_unknown' and task_id is not None:
                    c.execute("UPDATE link_imports SET task_id=?,status='queued',attempts=0,next_poll=0,message='' WHERE id=?", (task_id, existing['id']))
                    return {**dict(existing), 'task_id': task_id, 'status': 'queued', 'message': ''}
                return dict(existing)
            job = uuid.uuid4().hex
            c.execute("INSERT INTO link_imports(id,url,task_id) VALUES (?,?,?)", (job, raw, task_id))
        return {"id": job, "status": "queued"}

    def retry(self, job_id):
        with self.scheduler._transaction() as c:
            row = c.execute("SELECT * FROM link_imports WHERE id=?", (job_id,)).fetchone()
            if not row or row["status"] not in ("error", "source_failed"):
                raise self.Error(409, "导入任务未处于失败状态")
            # A cloud collection failure is retried explicitly, keeping the original task identity.
            c.execute("UPDATE link_imports SET status=?,attempts=0,next_poll=0,message='' WHERE id=?",
                      ("retry_source" if row["status"] == "source_failed" else "queued", job_id))
        return {"accepted": True}

    def kick(self):
        if not self.config().get("access_token") or self.scheduler.stop_event.is_set():
            return
        if not self.worker_lock.acquire(blocking=False):
            return
        def run():
            try:
                self.poll_one()
            finally:
                self.worker_lock.release()
        self.worker = threading.Thread(target=run, daemon=True, name="cloud-import")
        self.worker.start()

    def poll_one(self):
        with self.scheduler._connection() as c:
            found = c.execute("SELECT * FROM link_imports WHERE status IN ('queued','collecting','downloading','retry_source') AND next_poll<=? ORDER BY rowid LIMIT 1", (time.time(),)).fetchone()
        if not found:
            return
        job = dict(found)
        try:
            if job["task_id"] is None:
                task = self.request("/open/v1/tasks", {"url": job["url"], "idempotency_key": job["id"]})
                job["task_id"] = task["task_id"]
                self.update(job["id"], task_id=job["task_id"], status="collecting")
            if job["status"] == "retry_source":
                self.request(f"/open/v1/tasks/{job['task_id']}/retry", {})
            task = self.request(f"/open/v1/tasks/{job['task_id']}")
            if task["status"] == "failed":
                self.update(job["id"], status="source_failed", message=task.get("error") or "源商品采集失败")
                return
            if task["status"] != "success":
                self.update(job["id"], status="collecting", next_poll=time.time() + 5, attempts=0)
                return
            self.update(job["id"], status="downloading")
            result = self.request(f"/open/v1/tasks/{job['task_id']}/result")
            source = convert_result(result)
            materials = self.download_images(job["id"], result)
            source_key = source["sourcePlatform"] + ":" + (source.get("sourceProductId") or f"task-{job['task_id']}")
            product = self.scheduler.links.create(source_key, source, materials)
            self.update(job["id"], status="ready", product_id=product["id"], attempts=0, message="材料已生成，等待确认上架")
        except Exception as exc:
            if self.scheduler.stop_event.is_set():
                return
            if job['task_id'] is None:
                self.update(job['id'], status='submit_unknown', message='提交结果未确定，请从云端任务列表取得任务 ID 后关联；未自动重复提交')
                return
            attempts = job["attempts"] + 1
            self.update(job["id"], status="error" if attempts >= 5 else "queued", attempts=attempts,
                        next_poll=time.time() + min(60, 5 * 2 ** min(attempts, 4)), message=str(exc)[:500])

    def update(self, job_id, **fields):
        assert set(fields) <= {"task_id", "status", "product_id", "attempts", "next_poll", "message"}
        with self.scheduler._transaction() as c:
            c.execute("UPDATE link_imports SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?", (*fields.values(), job_id))

    def download_images(self, job_id, result):
        cache = self.scheduler.data_dir / "link-cache" / job_id
        cache.mkdir(parents=True, exist_ok=True)
        materials = []
        for kind, rows in (("main", result.get("main", [])), ("detail", result.get("detail", [])), ("sku", result.get("skus", []))):
            for row in rows:
                index = row["index"]
                if type(index) is not int or index < 0:
                    raise ValueError("图片索引无效")
                image_url = row["image_url"]
                path = cache / f"{kind}-{index}-{hashlib.sha256(image_url.encode()).hexdigest()[:12]}.jpg"
                valid = False
                if path.is_file():
                    try:
                        with Image.open(path) as image:
                            image.verify()
                        valid = True
                    except (OSError, ValueError):
                        pass
                if not valid:
                    raw = self.request(image_url, binary=True)
                    with Image.open(io.BytesIO(raw)) as image:
                        if image.width * image.height > 50_000_000:
                            raise ValueError("图片尺寸过大")
                        image.load()
                        temporary = path.with_suffix(".part")
                        image.convert("RGB").save(temporary, "JPEG", quality=95)
                        temporary.replace(path)
                materials.append({"kind": kind, "index": index, "path": str(path), "name": row.get("name", "")})
        return materials
