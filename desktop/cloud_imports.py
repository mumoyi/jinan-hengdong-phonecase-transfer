"""Desktop account connection and persistent collection worker."""
import hashlib
import io
import json
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from PIL import Image
from credentials import protect, unprotect
from cloud_product import convert_result

CLOUD_URL = "https://dysku.weeksir.xin"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("采集服务地址发生变化，请联系维护人员")


class CloudError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class CloudImports:
    def __init__(self, scheduler, error_type):
        self.scheduler, self.Error = scheduler, error_type
        self.lock = threading.RLock()
        self.worker_lock = threading.Lock()
        with scheduler._connection() as c:
            c.execute("CREATE TABLE IF NOT EXISTS desktop_account(id INTEGER PRIMARY KEY CHECK(id=1), protected TEXT NOT NULL)")
            c.execute('''CREATE TABLE IF NOT EXISTS collection_titles(
                owner TEXT NOT NULL, item_id TEXT NOT NULL, generation INTEGER NOT NULL,
                fingerprint TEXT NOT NULL, result TEXT NOT NULL,
                PRIMARY KEY(owner,item_id,generation))''')
            c.commit()

    def config(self):
        with self.scheduler._connection() as c:
            row = c.execute("SELECT protected FROM desktop_account WHERE id=1").fetchone()
        if not row:
            return {}
        try:
            return unprotect(row[0])
        except (OSError, ValueError):
            return {}

    def save_config(self, value):
        with self.scheduler._transaction() as c:
            c.execute("INSERT OR REPLACE INTO desktop_account VALUES(1,?)", (protect(value),))

    def account_id(self):
        value = self.config()
        return str(value.get("user", {}).get("id", "")) if value.get("access_token") else ""

    def public_config(self):
        value = self.config()
        return {"authorized": bool(value.get("access_token")), "username": value.get("user", {}).get("username", ""),
                "message": value.get("message", "")}

    def login(self, username, password):
        with self.lock:
            result = self.request("/open/desktop/login", {"username": username, "password": password}, authenticated=False)
            old = self.config()
            if old.get("refresh_token"):
                try:
                    self.request("/open/desktop/logout", {"refresh_token": old["refresh_token"]}, authenticated=False)
                except (ValueError, OSError):
                    pass
            self.save_config(result)
        self.kick()
        return self.public_config()

    def logout(self):
        with self.lock:
            value = self.config()
            if value.get("refresh_token"):
                self.request("/open/desktop/logout", {"refresh_token": value["refresh_token"]}, authenticated=False)
            self.save_config({})
        return {"authorized": False}

    def request(self, path, payload=None, *, authenticated=True, binary=False, retry=True, destination=None):
        with self.lock:
            url = urljoin(CLOUD_URL + "/", path)
            if urlsplit(url).netloc != urlsplit(CLOUD_URL).netloc or urlsplit(url).scheme != "https":
                raise ValueError("资料地址不是当前采集服务")
            headers = {"Accept": "video/mp4" if destination else "image/*" if binary else "application/json"}
            value = self.config() if authenticated else {}
            if authenticated:
                if not value.get("access_token"):
                    raise CloudError(401, "请先登录搬货账号")
                headers["Authorization"] = "Bearer " + value["access_token"]
            body = None
            if payload is not None:
                body = json.dumps(payload, ensure_ascii=False).encode()
                headers["Content-Type"] = "application/json"
            try:
                timeout = 120 if destination else 90 if urlsplit(url).path == '/open/v1/title/shorten' else 30
                with build_opener(NoRedirect()).open(Request(url, data=body, headers=headers), timeout=timeout) as response:
                    if destination:
                        from video_files import MAX_VIDEO_BYTES
                        size = 0
                        with Path(destination).open('wb') as output:
                            while chunk := response.read(1024 * 1024):
                                if self.scheduler.stop_event.is_set():
                                    raise ValueError('服务正在退出，视频下载稍后继续')
                                size += len(chunk)
                                if size > MAX_VIDEO_BYTES:
                                    raise ValueError('视频超过 512 MB，请联系维护人员')
                                output.write(chunk)
                        return None
                    limit = 30_000_000 if binary else 8_000_000
                    raw = response.read(limit + 1)
                    if len(raw) > limit:
                        raise ValueError("采集内容过大，请联系维护人员")
                    return raw if binary else json.loads(raw.decode("utf-8"))
            except HTTPError as exc:
                if exc.code == 401 and authenticated and retry and value.get("refresh_token"):
                    try:
                        tokens = self.request("/open/desktop/refresh", {"refresh_token": value["refresh_token"]}, authenticated=False)
                        self.save_config(tokens)
                    except CloudError as refresh_error:
                        if refresh_error.status in (400, 401, 403):
                            self.save_config({"user": value.get("user", {}), "message": "登录已失效，请重新登录"})
                        raise
                    return self.request(path, payload, binary=binary, retry=False, destination=destination)
                try:
                    error = json.loads(exc.read(8000))
                    message = error.get("detail") or error.get("error_description") or error.get("error")
                except (ValueError, AttributeError):
                    message = None
                if exc.code == 404 and path.startswith("/open/desktop/"):
                    message = "采集服务尚未升级，请联系维护人员完成更新"
                if authenticated and exc.code in (401, 403) and (exc.code == 401 or "账号" in str(message)):
                    self.save_config({"user": value.get("user", {}), "message": str(message or "请重新登录")})
                raise CloudError(exc.code, str(message or f"采集服务暂时不可用（{exc.code}）")) from None

    def kick(self):
        if not self.account_id() or self.scheduler.stop_event.is_set() or not self.worker_lock.acquire(False):
            return
        def run():
            try:
                self.poll_one()
            finally:
                self.worker_lock.release()
        threading.Thread(target=run, daemon=True, name="collection").start()

    def poll_one(self):
        with self.lock:
            if self.scheduler.media.busy():
                return
            owner = self.account_id()
            if not owner:
                return
            with self.scheduler._connection() as c:
                found = c.execute("SELECT i.*,b.adjustment,b.confirm_first,b.stock,b.request_body FROM transfer_items i JOIN transfer_batches b ON b.id=i.transfer_batch WHERE i.owner=? AND i.deleted=0 AND i.status IN ('queued','collecting','downloading','preparing','retry_source') AND i.next_poll<=? ORDER BY i.next_poll,i.rowid LIMIT 1", (owner, time.time())).fetchone()
            if not found:
                self.sync_previous_log(owner)
                return
            job = dict(found)
            frozen = json.loads(job['request_body'])
            for field, default in (('listingBrand',''), ('listingManufacturer',''), ('sortModelsDescending',False), ('pricingRuleVersion','legacy'), ('tmallDefaultPrice',None), ('tmallExcludedKeywords',[])):
                job[field] = frozen.get(field,default)
            def progress(**fields):
                self.update(job['id'], **fields)
                job.update(fields)
            try:
                if job["cloud_task"] is None:
                    progress(progress_text="提交采集", message="")
                    task = self.request("/open/v1/tasks", {"url": job["url"], "idempotency_key": job.get("collection_key") or job["id"]})
                    progress(cloud_task=task["task_id"], status="collecting", progress_text="等待采集")
                if job["status"] == "retry_source":
                    task = self.request(f"/open/v1/tasks/{job['cloud_task']}")
                    if task["status"] == "failed":
                        self.request(f"/open/v1/tasks/{job['cloud_task']}/retry", {})
                    progress(status="collecting", progress_text="等待采集", message="")
                if not job["product_id"]:
                    task = self.request(f"/open/v1/tasks/{job['cloud_task']}")
                    if 'log_text' in task:
                        progress(collection_log=(task['log_text'] or '')[-20000:])
                    if task["status"] == "failed":
                        self.update(job["id"], status="source_failed", message=task.get("error") or "采集失败")
                        return
                    if task["status"] != "success":
                        progress(status="collecting", progress_text="等待采集" if task["status"]=="queued" else "正在采集",
                                 next_poll=time.time() + 5, attempts=0, message="")
                        return
                    progress(status="downloading", progress_text="读取商品资料", message="")
                    result = self.request(f"/open/v1/tasks/{job['cloud_task']}/result")
                    from link_input import platform_of
                    result.setdefault('platform', platform_of(job['url']))
                    source = convert_result(result, job['tmallExcludedKeywords'])
                    progress(progress_text='处理上架标题')
                    job['titleProcessing'] = self.process_title(job, source.get('title') or '')
                    materials = self.download_images(job["id"], result, job.get("collection_key") or job["id"])
                    progress(status="preparing", progress_text="整理商品资料")
                    source_key = owner + ':' + source['sourcePlatform'] + ':' + str(source.get("sourceProductId") or f"task-{job['cloud_task']}")
                    product = self.scheduler.links.create(source_key, source, materials, settings=job)
                    job["product_id"] = product["id"]
                    progress(product_id=product["id"], status="preparing")
                product = self.scheduler.links.get(job["product_id"])
                if product["document"]["transferItemId"] != job["id"]:
                    self.update(job["id"], status="duplicate", message="该商品已有搬货记录")
                    self.scheduler.advance_queue()
                    return
                self.update(job["id"], status="ready", attempts=0, message="", next_poll=0, progress_text="")
                with self.scheduler._connection() as c:
                    intent = c.execute("SELECT status FROM bulk_publish_intents WHERE owner=? AND item_id=? AND generation=?",(owner,job['id'],job['generation'])).fetchone()
                if intent:
                    self.scheduler.advance_queue()
                elif not job["confirm_first"]:
                    self.scheduler.transfer.publish([product["id"]], owner=owner)
            except Exception as exc:
                if self.scheduler.stop_event.is_set():
                    return
                attempts = job["attempts"] + 1
                auth = isinstance(exc, CloudError) and exc.status in (401, 403) and not self.account_id()
                self.update(job["id"], status=job["status"] if auth else ("error" if attempts >= 5 else job["status"]),
                            attempts=0 if auth else attempts, next_poll=time.time()+min(60, 5*2**min(attempts,4)),
                            message=str(exc)[:500])

    def process_title(self, job, original):
        from title_processing import MAX_TITLE_LENGTH, processed_title
        if not original.strip():
            return None
        fingerprint = hashlib.sha256(json.dumps([job['cloud_task'],original],ensure_ascii=False).encode()).hexdigest()
        key = (job['owner'],job['id'],job['generation'])
        with self.scheduler._connection() as c:
            cached = c.execute('SELECT fingerprint,result FROM collection_titles WHERE owner=? AND item_id=? AND generation=?',key).fetchone()
        if cached and cached['fingerprint'] == fingerprint:
            return processed_title(original,json.loads(cached['result']))
        try:
            response = self.request('/open/v1/title/shorten', {'title':original.strip()[:500], 'max_len':MAX_TITLE_LENGTH})
        except CloudError as exc:
            raise CloudError(exc.status,'标题处理失败：'+str(exc)) from exc
        except OSError as exc:
            raise ValueError('标题处理失败：'+str(exc)) from exc
        result = processed_title(original,response)
        with self.scheduler._transaction() as c:
            c.execute('INSERT OR REPLACE INTO collection_titles VALUES(?,?,?,?,?)',
                      (*key,fingerprint,json.dumps(result,ensure_ascii=False)))
        return result

    def sync_previous_log(self, owner):
        # Older completed records have no cached log yet. Read without changing their outcome.
        with self.scheduler._connection() as c:
            item = c.execute("SELECT id,cloud_task FROM transfer_items WHERE owner=? AND deleted=0 AND cloud_task IS NOT NULL AND collection_log IS NULL AND status IN ('ready','source_failed','error','duplicate') AND next_poll<=? ORDER BY rowid DESC LIMIT 1", (owner,time.time())).fetchone()
        if not item:
            return
        try:
            task = self.request(f"/open/v1/tasks/{item['cloud_task']}")
            self.update(item['id'], collection_log=(task.get('log_text') or '')[-20000:])
        except Exception:
            self.update(item['id'], next_poll=time.time()+60)

    def update(self, job_id, **fields):
        assert set(fields) <= {"cloud_task", "status", "product_id", "attempts", "next_poll", "message", "progress_text", "collection_log"}
        with self.scheduler._transaction() as c:
            c.execute("UPDATE transfer_items SET " + ",".join(k+"=?" for k in fields) + " WHERE id=?", (*fields.values(), job_id))

    def download_images(self, job_id, result, cache_key=None):
        cache = Path(self.scheduler.media.config()['mediaDirectory']) / "link-cache" / (cache_key or job_id)
        cache.mkdir(parents=True, exist_ok=True)
        materials = []
        total = sum(len(result.get(key) or []) for key in ('main', 'detail', 'skus'))
        self.update(job_id, progress_text=f"下载图片（0/{total}）" if total else "整理商品资料")
        for kind, rows in (("main", result.get("main", [])), ("detail", result.get("detail", [])), ("sku", result.get("skus", []))):
            for row in rows or []:
                index, url = row["index"], row["image_url"]
                if type(index) is not int or index < 0:
                    raise ValueError("图片编号格式错误")
                path = cache / f"{kind}-{index}-{hashlib.sha256(url.encode()).hexdigest()[:12]}.jpg"
                valid = False
                if path.is_file():
                    try:
                        with Image.open(path) as image:
                            image.verify()
                        valid = True
                    except (OSError, ValueError):
                        pass
                if not valid:
                    raw = self.request(url, binary=True)
                    with Image.open(io.BytesIO(raw)) as image:
                        if image.width * image.height > 50_000_000:
                            raise ValueError("图片尺寸过大")
                        image.load()
                        temporary = path.with_suffix(".part")
                        image.convert("RGB").save(temporary, "JPEG", quality=95)
                        temporary.replace(path)
                self.scheduler.media.register(path,self.account_id(),cache_key=cache_key or job_id,url=url)
                materials.append({"kind": kind, "index": index, "path": str(path), "name": row.get("name", ""), 'sourceUrl':url})
                self.update(job_id, progress_text=f"下载图片（{len(materials)}/{total}）")
        videos = result.get('video') or []
        for number, row in enumerate(videos):
            self.update(job_id, progress_text=f'下载视频（{number}/{len(videos)}）')
            index, url = row['index'], row['image_url']
            if type(index) is not int or index < 0 or not isinstance(url,str) or not url:
                raise ValueError('视频编号或下载地址格式错误')
            path = cache / f'video-{index}-{hashlib.sha256(url.encode()).hexdigest()[:12]}.mp4'
            self.download_video(url, path)
            self.scheduler.media.register(path,self.account_id(),cache_key=cache_key or job_id,url=url)
            materials.append({'kind':'video','index':index,'path':str(path),'sourceUrl':url})
            self.update(job_id, progress_text=f'视频下载完成（{number+1}/{len(videos)}）')
        return materials

    def download_video(self, url, path):
        from video_files import validate_video
        if path.is_file():
            try:
                validate_video(path)
                return
            except ValueError:
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.part')
        try:
            self.request(url, binary=True, destination=temporary)
            validate_video(temporary)
            temporary.replace(path)
        except CloudError:
            raise
        except (OSError,ValueError) as exc:
            raise ValueError('视频下载失败：'+str(exc)) from exc
        finally:
            temporary.unlink(missing_ok=True)
