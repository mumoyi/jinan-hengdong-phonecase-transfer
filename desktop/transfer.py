"""Account-owned batch settings, confirmation and resumable publishing."""
import json
import uuid
from pathlib import Path
from decimal import ROUND_HALF_UP
from phonecase import decimal, encode
from link_input import parse_links, platform_of
from task_reset import init_reset_schema, reset_task, reset_options


class Transfers:
    def __init__(self, scheduler, error_type):
        self.scheduler, self.Error = scheduler, error_type
        with scheduler._connection() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS transfer_batches(
              id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT NOT NULL,
              request_body TEXT NOT NULL, adjustment TEXT NOT NULL, confirm_first INTEGER NOT NULL,
              stock INTEGER NOT NULL, UNIQUE(owner,request_key));
            CREATE TABLE IF NOT EXISTS transfer_items(
              id TEXT PRIMARY KEY, transfer_batch TEXT NOT NULL REFERENCES transfer_batches(id),
              owner TEXT NOT NULL, url TEXT NOT NULL, cloud_task INTEGER, product_id TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
              next_poll REAL NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT '', UNIQUE(owner,url));
            CREATE TABLE IF NOT EXISTS transfer_members(
              batch_id TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY(batch_id,item_id));
            CREATE TABLE IF NOT EXISTS transfer_defaults(owner TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS transfer_brands(owner TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(owner,name));
            CREATE TABLE IF NOT EXISTS transfer_manufacturers(owner TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(owner,name));
            CREATE TABLE IF NOT EXISTS spec_requests(owner TEXT NOT NULL, request_id TEXT NOT NULL, body TEXT NOT NULL,
              response TEXT NOT NULL, PRIMARY KEY(owner,request_id));
            """)
            if 'deleted' not in {row['name'] for row in c.execute('PRAGMA table_info(transfer_items)')}:
                c.execute('ALTER TABLE transfer_items ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0')
                c.commit()
            if 'progress_text' not in {row['name'] for row in c.execute('PRAGMA table_info(transfer_items)')}:
                c.execute("ALTER TABLE transfer_items ADD COLUMN progress_text TEXT NOT NULL DEFAULT ''")
                c.commit()
            init_reset_schema(c)
            from manual_prices import init_schema
            init_schema(c)
            from listing_settings import init_schema as init_listing_schema
            init_listing_schema(c)
            from bulk_publish import init_schema as init_bulk_schema
            init_bulk_schema(c)
            from listing_history import init_schema as init_history_schema
            init_history_schema(c)
            if 'collection_log' not in {row['name'] for row in c.execute('PRAGMA table_info(transfer_items)')}:
                c.execute("ALTER TABLE transfer_items ADD COLUMN collection_log TEXT")
                c.commit()

    def owner(self):
        owner = self.scheduler.cloud_imports.account_id()
        if not owner:
            raise self.Error(401, "请先登录搬货账号")
        return owner

    def defaults(self, owner):
        with self.scheduler._connection() as c:
            row = c.execute("SELECT body FROM transfer_defaults WHERE owner=?", (owner,)).fetchone()
        return {"priceAdjustment": "0.00", "confirmBeforePublish": False, "stock": 1, "listingBrand": "", "listingManufacturer": "", "sortModelsDescending": False,
                "tmallDefaultPrice": None, "tmallExcludedKeywords": [], **(json.loads(row[0]) if row else {})}

    def brands(self, name=None, remove=False):
        owner = self.owner()
        if name is not None:
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
                raise self.Error(400, "请输入品牌名称（最多200字）")
            with self.scheduler._transaction() as c:
                if remove:
                    c.execute('DELETE FROM transfer_brands WHERE owner=? AND name=?', (owner,name.strip()))
                else:
                    c.execute('INSERT OR IGNORE INTO transfer_brands VALUES(?,?)', (owner,name.strip()))
        with self.scheduler._connection() as c:
            return {'brands':[r[0] for r in c.execute('SELECT name FROM transfer_brands WHERE owner=? ORDER BY rowid', (owner,))]}

    def manufacturers(self, name=None, remove=False):
        owner = self.owner()
        if name is not None:
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
                raise self.Error(400, "请输入生产厂家名称（最多200字）")
            with self.scheduler._transaction() as c:
                if remove:
                    c.execute('DELETE FROM transfer_manufacturers WHERE owner=? AND name=?', (owner,name.strip()))
                else:
                    c.execute('INSERT OR IGNORE INTO transfer_manufacturers VALUES(?,?)', (owner,name.strip()))
        with self.scheduler._connection() as c:
            return {'manufacturers':[r[0] for r in c.execute('SELECT name FROM transfer_manufacturers WHERE owner=? ORDER BY rowid', (owner,))]}

    def clean_settings(self, payload):
        confirm, stock = payload["confirmBeforePublish"], payload["stock"]
        if type(confirm) is not bool or type(stock) is not int:
            raise self.Error(400, "上架方式或库存格式错误")
        try:
            adjustment = format(decimal(payload["priceAdjustment"], "调价金额").quantize(decimal("0.01", "精度"), rounding=ROUND_HALF_UP), ".2f")
        except ValueError as exc:
            raise self.Error(400, str(exc)) from exc
        brand = payload.get('listingBrand', '')
        if not isinstance(brand,str) or len(brand.strip()) > 200:
            raise self.Error(400, '品牌名称最多200字')
        manufacturer = payload.get('listingManufacturer', '')
        if not isinstance(manufacturer,str) or len(manufacturer.strip()) > 200:
            raise self.Error(400, '生产厂家最多200字')
        sort_models = payload.get('sortModelsDescending', False)
        if type(sort_models) is not bool:
            raise self.Error(400, '机型排序设置格式错误')
        tmall_price = payload.get('tmallDefaultPrice')
        if tmall_price not in (None, ''):
            try:
                tmall_price = format(decimal(tmall_price, '淘宝／天猫默认售价').quantize(decimal('0.01', '精度'), rounding=ROUND_HALF_UP), '.2f')
            except ValueError as exc:
                raise self.Error(400, str(exc)) from exc
        else:
            tmall_price = None
        keywords = payload.get('tmallExcludedKeywords', [])
        if not isinstance(keywords, list) or len(keywords) > 200 or any(not isinstance(k, str) or not k.strip() or len(k)>200 for k in keywords):
            raise self.Error(400, '排除关键词每项最多200字，最多200项')
        keywords = list(dict.fromkeys(k.strip() for k in keywords))
        return {"priceAdjustment": adjustment, "confirmBeforePublish": confirm, "stock": stock,
                "listingBrand":brand.strip(), "listingManufacturer":manufacturer.strip(), "sortModelsDescending":sort_models,
                "tmallDefaultPrice":tmall_price, "tmallExcludedKeywords":keywords}

    def save_defaults(self, payload):
        owner = self.owner()
        settings = self.clean_settings({**self.defaults(owner), **payload})
        with self.scheduler._transaction() as c:
            c.execute("INSERT OR REPLACE INTO transfer_defaults VALUES(?,?)", (owner, encode(settings)))
        return settings

    def submit(self, payload):
        self.scheduler.media.guard()
        owner = self.owner()
        raw = payload.get("links", payload.get("text", ""))
        if isinstance(raw, list):
            if any(not isinstance(v, str) for v in raw):
                raise self.Error(400, "商品链接格式错误")
            raw = "\n".join(raw)
        parsed = parse_links(raw)
        if not parsed["links"]:
            raise self.Error(400, "没有识别到抖音、淘宝或天猫商品链接", parsed)
        key = payload.get("requestId")
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise self.Error(400, "请刷新页面后重新提交")
        defaults = self.defaults(owner)
        created_ids = set()
        overrides = {key: payload[key] for key in defaults if key in payload}
        with self.scheduler._transaction() as c:
            existing = c.execute("SELECT * FROM transfer_batches WHERE owner=? AND request_key=?", (owner, key)).fetchone()
            # Replays use their frozen settings even after the common settings change.
            base = json.loads(existing["request_body"]) if existing else defaults
            settings = self.clean_settings({**base, **overrides})
            # Keep the original request shape on pre-upgrade idempotent replays.
            if existing:
                for field in ('listingBrand', 'listingManufacturer', 'sortModelsDescending', 'tmallDefaultPrice', 'tmallExcludedKeywords'):
                    if field not in base and not settings[field]:
                        settings.pop(field)
                rule = {'pricingRuleVersion':base['pricingRuleVersion']} if 'pricingRuleVersion' in base else {}
            else:
                rule = {'pricingRuleVersion':'color-max-v1'}
            body = encode({"links": parsed["links"], **settings, **rule})
            if existing:
                if existing["request_body"] != body:
                    raise self.Error(409, "本次提交已保存，请勿改变内容后重复提交")
                batch_id = existing["id"]
            else:
                batch_id = "transfer-" + uuid.uuid4().hex
                c.execute("INSERT INTO transfer_batches VALUES(?,?,?,?,?,?,?)", (batch_id, owner, key, body, settings["priceAdjustment"], int(settings["confirmBeforePublish"]), settings["stock"]))
                for url in parsed["links"]:
                    item = c.execute("SELECT * FROM transfer_items WHERE owner=? AND url=?", (owner, url)).fetchone()
                    item_id = item[0] if item else uuid.uuid4().hex
                    if not item:
                        c.execute("INSERT INTO transfer_items(id,transfer_batch,owner,url) VALUES(?,?,?,?)", (item_id,batch_id,owner,url))
                        created_ids.add(item_id)
                    elif item['deleted']:
                        # Explicit new submission restores the existing item, never a second publication.
                        if item['product_id']:
                            restored = c.execute("UPDATE link_products SET state='confirmed' WHERE id=? AND state='cancelled'", (item['product_id'],)).rowcount
                            if restored:
                                c.execute("UPDATE transfer_items SET status='preparing',next_poll=0 WHERE id=?", (item_id,))
                        c.execute("UPDATE transfer_items SET deleted=0 WHERE id=?", (item_id,))
                    c.execute("INSERT INTO transfer_members VALUES(?,?)", (batch_id,item_id))
            items = [dict(r) for r in c.execute("SELECT i.id,i.url,i.status FROM transfer_items i JOIN transfer_members m ON m.item_id=i.id WHERE m.batch_id=?", (batch_id,))]
        states = {item['id']:item for item in self.state()['items']}
        items = [{**states.get(item['id'],item), 'submission':'new' if item['id'] in created_ids else 'existing'} for item in items]
        items.sort(key=lambda item: parsed['links'].index(item['url']))
        return {"batchId": batch_id, "items": items, "parsed": parsed, "reused": bool(existing)}

    def reset(self, item_id, payload):
        return reset_task(self, item_id, payload)

    def product(self, product_id, owner=None):
        owner = owner or self.owner()
        row = self.scheduler.links.get(product_id)
        if row["document"].get("ownerId") != owner:
            raise self.Error(404, "商品不存在")
        return row

    def publish(self, ids, owner=None):
        self.scheduler.media.guard()
        owner = owner or self.owner()
        if not isinstance(ids, list) or any(not isinstance(v,str) for v in ids):
            raise self.Error(400, "请选择待确认商品")
        results = []
        with self.scheduler._lock:
            for pid in dict.fromkeys(ids):
                try:
                    row = self.product(pid, owner)
                    with self.scheduler._connection() as c:
                        visible = c.execute("SELECT 1 FROM transfer_items WHERE product_id=? AND owner=? AND deleted=0 AND status!='duplicate'", (pid,owner)).fetchone()
                    if not visible:
                        raise self.Error(409, "商品记录已删除")
                    if self.scheduler.media.missing(row):
                        with self.scheduler._connection() as c:
                            active = c.execute("SELECT 1 FROM runs WHERE batch_id=? AND status IN ('waiting_claim','running','timeout_waiting_exit')", (row['batch_id'],)).fetchone()
                        if active:
                            raise self.Error(409, '请先取消当前运行，再恢复图片')
                        result = self.scheduler.media.request_restore(row,owner)
                        results.append({'id':pid,**result})
                        continue
                    if row['state']=='cancelled':
                        with self.scheduler._transaction() as c:
                            c.execute("UPDATE link_products SET state='confirmed',run_id=NULL,message='' WHERE id=? AND state='cancelled'", (pid,))
                        row = self.product(pid, owner)
                    if row["state"] == "draft":
                        row = self.scheduler.links.confirm(pid, row["revision"])
                    if row["state"] == "confirmed":
                        row = self.scheduler.links.enqueue(pid)
                    elif row["state"] not in ("queued","claimed","publishing","success"):
                        raise self.Error(409, "请使用重试或核实结果处理此商品")
                    results.append({"id":pid,"status":row["state"]})
                except self.Error as exc:
                    results.append({"id":pid,"error":str(exc)})
        if any("error" in r for r in results) and len(ids)==1:
            raise self.Error(409, results[0]["error"])
        return {"items":results}

    def retry(self, item_id):
        self.scheduler.media.guard()
        owner = self.owner()
        with self.scheduler._lock:
            with self.scheduler._connection() as c:
                found = c.execute("SELECT * FROM transfer_items WHERE id=? AND owner=? AND deleted=0", (item_id,owner)).fetchone()
            if not found:
                raise self.Error(404,"商品不存在")
            item = dict(found)
            if item["product_id"] and item["status"] != "duplicate":
                row = self.product(item["product_id"],owner)
                if row["state"] == "failed":
                    with self.scheduler._transaction() as c:
                        active = c.execute("SELECT 1 FROM runs WHERE batch_id=? AND status IN ('waiting_claim','running','timeout_waiting_exit')", (row["batch_id"],)).fetchone()
                        if active:
                            raise self.Error(409,"上架助手尚未结束，请先完成结果回报")
                        c.execute("UPDATE link_products SET state='confirmed',run_id=NULL WHERE id=? AND state='failed'", (row["id"],))
                    return self.publish([row["id"]],owner)
            if item["status"] not in ("error","source_failed"):
                raise self.Error(409,"此商品当前无需重试")
            self.scheduler.cloud_imports.update(item_id,status="retry_source" if item["status"]=="source_failed" else "queued",attempts=0,next_poll=0,message="")
        return {"accepted":True}

    def remove(self, ids):
        owner = self.owner()
        if not isinstance(ids, list) or not ids or len(ids)>500 or any(not isinstance(i,str) for i in ids):
            raise self.Error(400, "请选择要删除的记录")
        results = []
        with self.scheduler._lock:
            for item_id in dict.fromkeys(ids):
                try:
                    with self.scheduler._transaction() as c:
                        item = c.execute("SELECT * FROM transfer_items WHERE id=? AND owner=?", (item_id,owner)).fetchone()
                        if not item:
                            raise self.Error(404, "商品记录不存在")
                        if item['product_id'] and self.scheduler.media.state(item['product_id'])['state']=='restoring':
                            raise self.Error(409,'正在恢复图片，请稍候')
                        if item['deleted']:
                            results.append({'id':item_id,'deleted':True})
                            continue
                        product = c.execute("SELECT * FROM link_products WHERE id=?", (item['product_id'],)).fetchone()
                        if product and item['status']!='duplicate':
                            active = c.execute("SELECT * FROM runs WHERE batch_id=? AND status IN ('waiting_claim','running','timeout_waiting_exit')", (product['batch_id'],)).fetchone()
                            if product['state'] in ('claimed','publishing','pending_verification') or (active and active['claimed_at']):
                                raise self.Error(409, "商品正在上架或待核实，请先处理完成")
                            if product['state'] in ('draft','confirmed','queued'):
                                from main import timestamp
                                c.execute("UPDATE link_products SET state='cancelled' WHERE id=?", (product['id'],))
                                c.execute("UPDATE night_queue SET status='completed' WHERE batch_id=?", (product['batch_id'],))
                                c.execute("UPDATE batches SET status='cancelled',completed_at=? WHERE id=?", (timestamp(),product['batch_id']))
                                c.execute("UPDATE batch_apps SET status='skipped' WHERE batch_id=?", (product['batch_id'],))
                                if active:
                                    c.execute("UPDATE runs SET status='cancelled',finished_at=? WHERE id=?", (timestamp(),active['id']))
                                    c.execute("UPDATE service_state SET active_run_id=NULL WHERE active_run_id=?", (active['id'],))
                                    (Path(self.scheduler.settings()['triggerDirectories']['p4'])/active['trigger_file']).unlink(missing_ok=True)
                        c.execute("UPDATE transfer_items SET deleted=1 WHERE id=?", (item_id,))
                    results.append({'id':item_id,'deleted':True})
                except self.Error as exc:
                    results.append({'id':item_id,'error':str(exc)})
        self.scheduler.advance_queue()
        return {'items':results}

    def trigger(self, item_id):
        result = self.start_items([item_id])['items'][0]
        if 'error' in result:
            raise self.Error(409, result['error'])
        return {'accepted':True,'message':result['message']}

    def cancel(self, item_id, run_id):
        owner = self.owner()
        if not isinstance(run_id,str) or not run_id:
            raise self.Error(400, "请刷新后取消本次运行")
        with self.scheduler._transaction() as c:
            item = c.execute("SELECT * FROM transfer_items WHERE id=? AND owner=? AND deleted=0", (item_id,owner)).fetchone()
            if not item or item['status']=='duplicate':
                raise self.Error(404, "商品记录不存在")
            product = c.execute("SELECT * FROM link_products WHERE id=?", (item['product_id'],)).fetchone()
            run = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not product or not run or run['batch_id']!=product['batch_id']:
                raise self.Error(404, "本次运行不存在")
            if run['status']=='cancelled':
                return {'accepted':True,'duplicate':True,'message':'本次运行已取消'}
            active = c.execute("SELECT active_run_id FROM service_state WHERE id=1").fetchone()[0]
            if active!=run_id or run['status'] not in ('waiting_claim','running','timeout_waiting_exit'):
                raise self.Error(409, "本次运行已结束，请刷新记录")
            from main import timestamp
            state = product['state']
            if state!='success':
                state = 'pending_verification' if state in ('publishing','pending_verification') else 'cancelled'
            message = '本次运行已取消' if state!='pending_verification' else '本次运行已取消，发布结果待核实'
            c.execute("UPDATE link_products SET state=?,message=? WHERE id=?", (state,message,product['id']))
            c.execute("UPDATE runs SET status='cancelled',finished_at=? WHERE id=?", (timestamp(),run_id))
            c.execute("UPDATE service_state SET active_run_id=NULL,next_dispatch_at=NULL WHERE active_run_id=?", (run_id,))
            c.execute("UPDATE night_queue SET status='completed' WHERE batch_id=?", (product['batch_id'],))
            c.execute("UPDATE batches SET status='cancelled',completed_at=? WHERE id=?", (timestamp(),product['batch_id']))
            c.execute("UPDATE batch_apps SET status='skipped' WHERE batch_id=?", (product['batch_id'],))
            (Path(self.scheduler.settings()['triggerDirectories']['p4'])/run['trigger_file']).unlink(missing_ok=True)
            self.scheduler._log(c, '用户取消本次运行', scope=product['batch_id'], data={'runId':run_id})
        self.scheduler.advance_queue()
        return {'accepted':True,'message':message}

    def start_items(self, ids):
        owner = self.owner()
        if not isinstance(ids, list) or not ids or len(ids)>500 or any(not isinstance(i,str) for i in ids):
            raise self.Error(400, "请选择要上架的商品")
        results, batches = [], set()
        with self.scheduler._lock:
            with self.scheduler._connection() as c:
                active = c.execute("SELECT r.* FROM runs r JOIN service_state s ON s.active_run_id=r.id WHERE s.id=1").fetchone()
            for item_id in dict.fromkeys(ids):
                try:
                    with self.scheduler._connection() as c:
                        item = c.execute("SELECT * FROM transfer_items WHERE id=? AND owner=? AND deleted=0", (item_id,owner)).fetchone()
                    if not item:
                        raise self.Error(404, "商品记录不存在")
                    if not item['product_id'] or item['status']=='duplicate':
                        raise self.Error(409, "商品尚未准备好或已有记录")
                    product = self.product(item['product_id'],owner)
                    if product['state'] not in ('draft','confirmed','queued','cancelled'):
                        raise self.Error(409, "商品正在上架、已完成或需要先处理结果")
                    self.publish([product['id']],owner=owner)
                    batches.add(product['batch_id'])
                    results.append({'id':item_id,'message':'已排队上架'})
                except self.Error as exc:
                    results.append({'id':item_id,'error':str(exc)})
            # Re-notify only the pre-existing active item. Newly queued items already emit a signal.
            if active and active['batch_id'] in batches and not active['claimed_at'] and active['status'] in ('waiting_claim','timeout_waiting_exit'):
                from main import now_local
                self.scheduler._retry_waiting_signal(now_local(), force=True, manual_run_id=active['id'])
                for result in results:
                    if 'error' not in result:
                        result['message']='已安排依次上架'
            self.scheduler.advance_queue()
        return {'items':results}

    def state(self):
        cloud = self.scheduler.cloud_imports
        owner = cloud.account_id()
        with self.scheduler._connection() as c:
            items = [dict(r) for r in c.execute("SELECT i.*,b.adjustment,b.confirm_first,b.stock,b.request_body FROM transfer_items i JOIN transfer_batches b ON b.id=i.transfer_batch WHERE i.owner=? AND i.deleted=0 ORDER BY i.rowid DESC",(owner,))]
            active = c.execute("SELECT r.* FROM runs r JOIN service_state s ON s.active_run_id=r.id WHERE s.id=1").fetchone()
            latest = c.execute("SELECT last_heartbeat_at FROM runs WHERE claimed_at IS NOT NULL ORDER BY created_at DESC LIMIT 1").fetchone()
        for item in items:
            frozen = json.loads(item.pop('request_body'))
            item.update(sourcePlatform=platform_of(item['url']),tmallDefaultPrice=frozen.get('tmallDefaultPrice'))
            product = None
            item.update(canDelete=True, canTrigger=False, canCancel=False, cancelRunId='',
                        canEditSettings=False, settingsEditReason='商品资料尚未准备完成',
                        canSetPrice=False, priceEditReason='商品资料尚未准备完成', missingPriceCount=0)
            if item["product_id"]:
                product = self.product(item["product_id"],owner)
                doc = product["document"]
                item.update(sourcePlatform=doc['source'].get('sourcePlatform','douyin'),tmallDefaultPrice=doc.get('tmallDefaultPrice'))
                media = self.scheduler.media.state(product['id'])
                item.update(title=doc.get("title"), productState=product["state"], listingId=product["listing_id"],
                            productMessage=product["message"], thumbnail=next((m["id"] for m in doc["materials"] if m["kind"]=="main"),None))
                item.update(mediaState=media['state'],mediaMessage=media['message'],listingBrand=doc.get('listingBrand',''))
                if media['state']!='available':item['thumbnail']=None
                from manual_prices import edit_reason
                reason = edit_reason(product,item,bool(active and active['batch_id']==product['batch_id']),media['state']=='restoring')
                from listing_settings import current_settings
                settings = current_settings(doc)
                item.update(**settings, adjustment=settings.get('priceAdjustment', '0.00'),
                            canEditSettings=not reason, settingsEditReason=reason.replace('设置价格','修改设置').replace('价格只读','设置只读'))
                item.update(canSetPrice=not reason,priceEditReason=reason,
                            missingPriceCount=sum(r.get('salePrice') is None for r in doc.get('skuRows',[])))
                busy = product['state'] in ('claimed','publishing','pending_verification') or (active and active['batch_id']==product['batch_id'] and active['claimed_at'])
                item['canDelete'] = item['status']=='duplicate' or not busy
                item['canTrigger'] = item['status']!='duplicate' and product['state'] in ('queued','cancelled') and not busy
                if item['status']!='duplicate' and active and active['batch_id']==product['batch_id'] and active['status'] in ('waiting_claim','running','timeout_waiting_exit'):
                    item.update(canCancel=True, cancelRunId=active['id'])
            stage = item.get('productState') or item['status']
            item['progressText'] = {'queued':'等待采集','collecting':'正在采集','downloading':'下载图片',
                'preparing':'整理商品资料','retry_source':'等待重新采集','ready':'等待确认',
                'draft':'等待确认','confirmed':'等待确认','claimed':'正在上架','publishing':'正在上架',
                'success':'上架完成','failed':'上架失败','pending_verification':'等待核实结果','cancelled':'已取消'}.get(stage,'处理中')
            if item.get('productState') == 'queued':
                item['progressText'] = '等待上架'
            if not item.get('productState') and item['status'] in ('collecting','downloading','preparing'):
                item['progressText'] = item['progress_text'] or item['progressText']
            if item['status'] in ('error','source_failed','duplicate'):
                item['progressText'] = {'error':'搬货失败','source_failed':'采集失败','duplicate':'该商品已有记录'}[item['status']]
            elif not item.get('productState') and item['attempts'] and item['message']:
                item['progressText'] = '稍后重试 · ' + item['progressText']
            elif item['canCancel'] and active['status']=='timeout_waiting_exit':
                item['progressText'] = '上架助手未响应'
            item['resetModes'] = reset_options(item, product)
            if item.get('mediaState')=='restoring':
                item.update(progressText='恢复图片',resetModes=[],canDelete=False,canTrigger=False)
            item['resetRunId'] = active['id'] if product and active and active['batch_id']==product['batch_id'] else None
            from listing_retry import capability
            with self.scheduler._connection() as c:item.update(capability(c,item,product))
            if item.get('waitingRetry'):item['progressText']='等待整批第一轮结束后补试'
            elif item.get('listingRound')==2:item['progressText']+='（补试轮）'
            from bulk_publish import record_status
            item['recordStatus'] = record_status(item,active)
            from bulk_publish import cancel_capability, resolve
            with self.scheduler._connection() as c:
                if item['status']=='duplicate' and product:
                    try:
                        original,_ = resolve(self,c,owner,item['id'])
                        item.update(cancel_capability(c,original,product))
                    except self.Error:
                        item.update(canCancelListing=False,cancelListingRunId=None,cancelGeneration=item['generation'])
                else:
                    item.update(cancel_capability(c,item,product))
        return {"autoShutdown":self.scheduler.auto_shutdown.public(),"account":cloud.public_config(),"defaults":self.defaults(owner),"items":items,
                "assistant": {"status":active["status"] if active else ("seen" if latest else "unverified"),
                              "runId":active["id"] if active else None,
                              "triggerDirectory":self.scheduler.settings()['triggerDirectories']['p4']}}
