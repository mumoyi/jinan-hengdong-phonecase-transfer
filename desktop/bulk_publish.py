"""Explicit batch restart, durable collection intents and serial dispatch priority."""
import json
import uuid
from pathlib import Path

import listing_settings
from phonecase import digest, encode


def init_schema(c):
    c.executescript('''
      CREATE TABLE IF NOT EXISTS bulk_publish_requests(
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, request_id TEXT NOT NULL,
        body TEXT NOT NULL, response TEXT NOT NULL, finalized INTEGER NOT NULL DEFAULT 0,
        UNIQUE(owner,request_id));
      CREATE TABLE IF NOT EXISTS bulk_publish_intents(
        owner TEXT NOT NULL, item_id TEXT NOT NULL, generation INTEGER NOT NULL,
        sequence INTEGER NOT NULL, position INTEGER NOT NULL, status TEXT NOT NULL,
        settings TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(owner,item_id));
      CREATE TABLE IF NOT EXISTS bulk_signal_cleanup(path TEXT PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS bulk_cancel_requests(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, body TEXT NOT NULL, response TEXT NOT NULL,
        PRIMARY KEY(owner,request_id));
    ''')


def resolve(service, c, owner, iid):
    row = c.execute('SELECT * FROM transfer_items WHERE id=? AND owner=? AND deleted=0', (iid,owner)).fetchone()
    if not row:
        raise service.Error(404, '商品记录不存在')
    item = dict(row)
    if item['status'] == 'duplicate' and item['product_id']:
        original = c.execute("SELECT * FROM transfer_items WHERE product_id=? AND owner=? AND status!='duplicate' ORDER BY rowid LIMIT 1",
                             (item['product_id'],owner)).fetchone()
        if not original:
            raise service.Error(409, '原商品记录不存在，请重新采集')
        item = dict(original)
    product = service.product(item['product_id'],owner) if item['product_id'] else None
    return item, product


def item_view(service, c, owner, iid):
    item, product = resolve(service,c,owner,iid)
    public = {'itemId':iid,'actualItemId':item['id'],'generation':item['generation'],
              'revision':product['revision'] if product else None,'productId':item['product_id'],
              'title':product['document'].get('title') if product else item['url'],
              'defaultsHash':digest(service.defaults(owner)), 'differences':[], 'canEdit':False}
    ready = product and bool(product['document'].get('skuRows'))
    if ready:
        _, _, settings = listing_settings.context(service,c,owner,product['id'])
        public.update(settings)
        public.update(itemId=iid,actualItemId=item['id'],generation=item['generation'],canEdit=True,reason='')
    public['action'] = ('restoring' if product and service.scheduler.media.state(product['id'])['state']=='restoring' else
                        'publish' if ready else 'recollect' if product or item['status'] in ('error','source_failed','ready','cancelled') else 'collecting')
    public['uncertain'] = bool(product and product['state'] in ('publishing','pending_verification','claimed'))
    return item, product, public


def validate_ids(service, payload):
    ids = payload.get('itemIds')
    if not isinstance(ids,list) or not 1 <= len(ids) <= 500 or any(not isinstance(i,str) for i in ids):
        raise service.Error(400,'请选择 1～500 条搬货记录')
    return list(dict.fromkeys(ids))


def preview(service, payload):
    ids = validate_ids(service,payload); owner = service.owner(); result = []
    with service.scheduler.cloud_imports.lock, service.scheduler._lock, service.scheduler._connection() as c:
        for iid in ids:
            try:
                _, _, public = item_view(service,c,owner,iid)
                result.append(public)
            except service.Error as exc:
                result.append({'itemId':iid,'error':str(exc)})
    return {'items':result}


def end_batch(s, c, product):
    from main import timestamp
    from listing_retry import cancel
    cancel(c,product['id'])
    bid = product['batch_id']
    for run in c.execute("SELECT * FROM runs WHERE batch_id=? AND status IN ('waiting_claim','running','timeout_waiting_exit')",(bid,)).fetchall():
        c.execute("UPDATE runs SET status='cancelled',finished_at=? WHERE id=?",(timestamp(),run['id']))
        c.execute('UPDATE service_state SET active_run_id=NULL,next_dispatch_at=NULL WHERE active_run_id=?',(run['id'],))
        path = Path(s.settings()['triggerDirectories'][run['app_id']])/run['trigger_file']
        c.execute('INSERT OR IGNORE INTO bulk_signal_cleanup VALUES(?)',(str(path),))
        s._log(c,'批量上架已结束旧运行',scope=bid,data={'runId':run['id']})
    c.execute("UPDATE night_queue SET status='completed' WHERE batch_id=? AND status IN ('queued','running')",(bid,))
    c.execute("UPDATE batches SET status='cancelled',completed_at=? WHERE id=?",(timestamp(),bid))
    c.execute("UPDATE batch_apps SET status='skipped' WHERE batch_id=?",(bid,))
    if product['state'] != 'success':
        state = 'pending_verification' if product['state'] in ('publishing','pending_verification') else 'cancelled'
        c.execute("UPDATE link_products SET state=?,message='批量上架已结束旧运行' WHERE id=?",(state,product['id']))
    c.execute("UPDATE bulk_publish_intents SET status='ended' WHERE item_id IN (SELECT id FROM transfer_items WHERE product_id=?)",(product['id'],))


def cleanup_signals(s):
    # Persist paths before unlinking so a crash cannot leave a registered old signal behind.
    with s._transaction() as c:
        for row in c.execute('SELECT path FROM bulk_signal_cleanup').fetchall():
            try:
                Path(row['path']).unlink(missing_ok=True)
            except OSError:
                continue
            c.execute('DELETE FROM bulk_signal_cleanup WHERE path=?',(row['path'],))


def recollect(service, c, item, product, defaults):
    bid = 'transfer-'+uuid.uuid4().hex
    body = encode({'links':[item['url']],**defaults,'pricingRuleVersion':'color-max-v1'})
    c.execute('INSERT INTO transfer_batches VALUES(?,?,?,?,?,?,?)',
              (bid,item['owner'],'bulk-'+uuid.uuid4().hex,body,defaults['priceAdjustment'],int(defaults['confirmBeforePublish']),defaults['stock']))
    c.execute('INSERT INTO transfer_members VALUES(?,?)',(bid,item['id']))
    c.execute("UPDATE transfer_items SET transfer_batch=?,generation=generation+1,collection_key=?,previous_product_id=?,product_id='',cloud_task=NULL,status='queued',attempts=0,next_poll=0,message='',progress_text='',collection_log=NULL,deleted=0 WHERE id=?",
              (bid,uuid.uuid4().hex,item['product_id'] or item['previous_product_id'],item['id']))


def resume_pending(s, c, owner):
    rows = c.execute("""SELECT b.*,i.product_id,i.status AS item_status FROM bulk_publish_intents b
        JOIN transfer_items i ON i.id=b.item_id AND i.owner=b.owner AND i.generation=b.generation
        WHERE b.owner=? AND b.status='pending' AND i.deleted=0 AND i.status IN ('ready','duplicate')
        ORDER BY b.sequence DESC,b.position""",(owner,)).fetchall()
    for intent in rows:
        product = s.links.get(intent['product_id']) if intent['product_id'] else None
        if not product: continue
        if product['state'] in ('success','claimed','publishing','pending_verification','failed','cancelled'):
            c.execute("UPDATE bulk_publish_intents SET status='ended' WHERE owner=? AND item_id=?",(owner,intent['item_id']))
            continue
        media = s.media.state(product['id'])['state']
        if media != 'available': continue
        # Restoration may already have enqueued the product. Apply its deferred settings before claim.
        target = json.loads(intent['settings'])
        doc = product['document']
        if target:
            _, _, public = listing_settings.context(s.transfer,c,owner,product['id'])
            doc, _ = listing_settings.change_document(s.transfer,product,public,{'mode':'custom','values':target})
        revision = product['revision'] + int(doc != product['document'])
        state = 'queued' if product['state']=='queued' else 'confirmed'
        c.execute('UPDATE link_products SET document=?,revision=?,snapshot_hash=?,state=? WHERE id=?',
                  (encode(doc),revision,digest(doc),state,product['id']))
        if state != 'queued':
            s.links.enqueue_in_transaction(c,dict(product,document=doc,revision=revision,state='confirmed'))
        c.execute("UPDATE bulk_publish_intents SET status='queued' WHERE owner=? AND item_id=?",(owner,intent['item_id']))


def execute(service, payload):
    s = service.scheduler; owner = service.owner(); changes = payload.get('items'); key = payload.get('requestId')
    if not isinstance(changes,list) or not changes or any(not isinstance(i,dict) for i in changes):
        raise service.Error(400,'请先预览勾选的商品')
    validate_ids(service,{'itemIds':[i.get('itemId') for i in changes]})
    if not isinstance(key,str) or not 1 <= len(key) <= 128:
        raise service.Error(400,'请刷新后重试')
    parent = payload.get('parentBatchId')
    if parent is not None:
        from listing_history import read
        history = read(service,parent)
        allowed = {m['actualItemId'] for m in history['items']} | {m['itemId'] for m in history['items']}
        if any(i['itemId'] not in allowed for i in changes): raise service.Error(400,'商品不属于该上架批次')
    body = encode(changes) if parent is None else encode({'items':changes,'parentBatchId':parent})
    with s.cloud_imports.lock, s._lock:
        if owner != service.owner(): raise service.Error(409,'账号已变化，请刷新')
        with s._connection() as c:
            previous = c.execute('SELECT * FROM bulk_publish_requests WHERE owner=? AND request_id=?',(owner,key)).fetchone()
        if previous:
            if previous['body'] != body: raise service.Error(409,'操作内容已变化，请重新预览')
            if previous['finalized']: return json.loads(previous['response'])
            return finalize(service,previous['sequence'])
        s.media.guard()
        results = []; prepared = []; seen = set(); defaults = service.defaults(owner)
        with s._transaction() as c:
            for change in changes:
                iid = change['itemId']
                try:
                    item, product, public = item_view(service,c,owner,iid)
                    if item['id'] in seen:
                        results.append({'itemId':iid,'status':'duplicate','message':'同一商品已合并处理','actualItemId':item['id']}); continue
                    if any(change.get(k) != public.get(k) for k in ('actualItemId','generation','revision','defaultsHash')):
                        raise service.Error(409,'商品资料或通用设置已变化，请刷新预览')
                    if change.get('mode') not in ('keep','current'): raise service.Error(400,'请选择沿用商品设置或应用当前设置')
                    seen.add(item['id']); prepared.append((change,item,product,public))
                except (service.Error,ValueError) as exc:
                    results.append({'itemId':iid,'status':'failed','error':str(exc)})
            seq = c.execute('INSERT INTO bulk_publish_requests(owner,request_id,body,response) VALUES(?,?,?,?)',
                            (owner,key,body,'{}')).lastrowid
            if prepared:
                active = c.execute('SELECT p.* FROM link_products p JOIN runs r ON r.batch_id=p.batch_id JOIN service_state a ON a.active_run_id=r.id').fetchone()
                if active:
                    if json.loads(active['document']).get('ownerId') != owner:
                        raise service.Error(409,'其他账号仍有活动运行，请切换到该账号结束运行')
                    end_batch(s,c,dict(active))
                c.execute('UPDATE service_state SET next_dispatch_at=NULL WHERE id=1')
            for position,(change,item,product,public) in enumerate(prepared):
                c.execute('SAVEPOINT bulk_item')
                try:
                    if product:
                        end_batch(s,c,product)
                        if product['state']=='success':
                            # Retain the previous publication in the event log, not the new run.
                            c.execute("UPDATE link_products SET listing_id='' WHERE id=?",(product['id'],))
                    c.execute('UPDATE transfer_items SET deleted=0 WHERE id=?',(item['id'],))
                    generation = item['generation']; pending_settings = {}
                    if public['action'] in ('recollect','collecting'):
                        if public['action']=='recollect':
                            recollect(service,c,item,product,defaults); generation += 1
                        status = 'collecting'; intent_status = 'pending'
                    else:
                        generation += 1
                        c.execute("UPDATE transfer_items SET generation=?,status='ready',message='',progress_text='' WHERE id=?",(generation,item['id']))
                        if public['action']=='restoring':
                            # Do not invalidate the revision held by the image worker.
                            c.execute("UPDATE link_products SET state='confirmed',run_id=NULL,message='' WHERE id=?",(product['id'],))
                            pending_settings = public['defaults'] if change['mode']=='current' else {}
                            status = 'restoring'; intent_status = 'pending'
                        else:
                            doc, _ = listing_settings.change_document(service,product,public,change)
                            revision = product['revision'] + int(doc != product['document'])
                            c.execute("UPDATE link_products SET document=?,revision=?,snapshot_hash=?,state='confirmed',run_id=NULL,message='' WHERE id=?",
                                      (encode(doc),revision,digest(doc),product['id']))
                            updated = dict(product,document=doc,revision=revision,state='confirmed')
                            if s.media.missing(updated):
                                s.media.request_restore(updated,owner,connection=c)
                                status = 'restoring'; intent_status = 'pending'
                            else:
                                s.links.enqueue_in_transaction(c,updated)
                                status = 'queued'; intent_status = 'queued'
                    c.execute('INSERT OR REPLACE INTO bulk_publish_intents VALUES(?,?,?,?,?,?,?)',
                              (owner,item['id'],generation,seq,position,intent_status,encode(pending_settings)))
                    result = {'itemId':change['itemId'],'actualItemId':item['id'],'generation':generation,'status':status}
                    s._log(c,'批量上架已安排新一轮',scope=product['batch_id'] if product else item['id'],
                           data={'requestId':key,'generation':generation,'previousItem':item,'previousProduct':product,'mode':change['mode']})
                    c.execute('RELEASE bulk_item')
                except (service.Error,ValueError,OSError) as exc:
                    c.execute('ROLLBACK TO bulk_item'); c.execute('RELEASE bulk_item')
                    result = {'itemId':change['itemId'],'status':'failed','error':str(exc)}
                results.append(result)
            order = {change['itemId']:index for index,change in enumerate(changes)}
            results.sort(key=lambda r:order[r['itemId']])
            from listing_history import create
            create(c,seq,owner,changes,results,parent)
            c.execute('UPDATE bulk_publish_requests SET response=? WHERE sequence=?',(encode({'items':results,'batchId':seq}),seq))
        return finalize(service,seq)


def finalize(service, sequence):
    s = service.scheduler
    error = None
    try:
        s.advance_queue()
    except (OSError,service.Error) as exc:
        error = '触发信号发送失败：'+str(exc)
    with s._transaction() as c:
        row = c.execute('SELECT response FROM bulk_publish_requests WHERE sequence=?',(sequence,)).fetchone()
        result = json.loads(row['response'])
        for r in result['items']:
            if r['status']=='queued':
                failure=c.execute("SELECT message FROM listing_attempts WHERE batch_id=? AND item_id=? AND status='signal_failed' ORDER BY round DESC LIMIT 1",(sequence,r['itemId'])).fetchone()
                if failure:
                    r.update(status='signal_failed',error=failure['message'],message=failure['message']);continue
                run = c.execute("""SELECT r.* FROM runs r JOIN service_state a ON a.active_run_id=r.id
                    JOIN link_products p ON p.batch_id=r.batch_id JOIN transfer_items i ON i.product_id=p.id WHERE i.id=?""",(r['actualItemId'],)).fetchone()
                if run:
                    r.update(status='signaled',runId=run['id'],message='已发出触发信号，等待影刀领取')
                else:
                    r['message'] = error or '等待前一条完成'
                    if error: r.update(status='signal_failed',error=error)
                    if error:
                        c.execute("UPDATE listing_members SET status='signal_failed',message=? WHERE batch_id=? AND item_id=? AND terminal=0",(error,sequence,r['itemId']))
            elif r['status']=='collecting': r['message']='正在采集，准备完成后上架'
            elif r['status']=='restoring': r['message']='正在恢复图片，完成后上架'
        c.execute('UPDATE bulk_publish_requests SET response=?,finalized=1 WHERE sequence=?',(encode(result),sequence))
    s.cloud_imports.kick(); s.media.kick()
    return result


def record_status(item, active=None):
    if item['status']=='duplicate': return 'duplicate'
    if item.get('productState')=='success': return 'success'
    if item.get('waitingRetry'): return 'waiting_retry'
    if item.get('timedOut'): return 'timeout'
    if item.get('canCancel') and active:
        return {'waiting_claim':'waiting_claim','running':'running','timeout_waiting_exit':'timeout'}.get(active['status'],'running')
    if item.get('mediaState')=='restoring': return 'restoring'
    if item['status'] in ('error','source_failed'): return 'collection_failed'
    state = item.get('productState')
    if state:
        return {'draft':'pending','confirmed':'pending','queued':'queued','claimed':'running','publishing':'running',
                'failed':'listing_failed','cancelled':'cancelled','pending_verification':'verification'}.get(state,'collecting')
    return {'downloading':'downloading','preparing':'downloading','ready':'pending','cancelled':'cancelled'}.get(item['status'],'collecting')


def cancel_capability(c, item, product):
    run = c.execute("SELECT id FROM runs WHERE batch_id=? AND status IN ('waiting_claim','running','timeout_waiting_exit')",(product['batch_id'],)).fetchone() if product else None
    intent = c.execute("SELECT 1 FROM bulk_publish_intents WHERE owner=? AND item_id=? AND generation=? AND status='pending'",(item['owner'],item['id'],item['generation'])).fetchone()
    return {'canCancelListing':bool(run or intent or (product and product['state']=='queued')),
            'cancelListingRunId':run['id'] if run else None,'cancelGeneration':item['generation']}


def cancel_items(service, payload):
    s = service.scheduler; owner = service.owner(); items = payload.get('items'); key = payload.get('requestId')
    if not isinstance(items,list) or any(not isinstance(i,dict) for i in items): raise service.Error(400,'请选择要取消的商品')
    validate_ids(service,{'itemIds':[i.get('itemId') for i in items]})
    if not isinstance(key,str) or not 1 <= len(key) <= 128: raise service.Error(400,'请刷新后重试')
    fingerprint = encode(items)
    with s.cloud_imports.lock, s._lock:
        if owner != service.owner(): raise service.Error(409,'账号已变化，请刷新')
        with s._transaction() as c:
            previous = c.execute('SELECT * FROM bulk_cancel_requests WHERE owner=? AND request_id=?',(owner,key)).fetchone()
            if previous:
                if previous['body'] != fingerprint: raise service.Error(409,'本次操作内容已变化，请刷新')
                result = json.loads(previous['response'])
            else:
                results = []; seen = set()
                for change in items:
                    try:
                        item,product = resolve(service,c,owner,change['itemId'])
                        if item['id'] in seen:
                            results.append({'itemId':change['itemId'],'message':'同一商品已取消'});continue
                        capability = cancel_capability(c,item,product)
                        if change.get('generation') != item['generation'] or change.get('runId') != capability['cancelListingRunId']:
                            raise service.Error(409,'运行已变化，请刷新后取消')
                        seen.add(item['id'])
                        if not capability['canCancelListing']:
                            results.append({'itemId':change['itemId'],'message':'没有需要取消的运行或排队'});continue
                        if product:
                            end_batch(s,c,product)
                            restored = c.execute("UPDATE media_jobs SET status='cancelled',message='用户取消恢复后的上架' WHERE kind='restore' AND status IN ('queued','running') AND json_extract(payload,'$.product')=?",(product['id'],)).rowcount
                            if restored:
                                c.execute("INSERT OR REPLACE INTO media_products VALUES(?,'restore_failed','恢复图片已取消，可重新上架时恢复')",(product['id'],))
                        c.execute("UPDATE bulk_publish_intents SET status='ended' WHERE owner=? AND item_id=?",(owner,item['id']))
                        s._log(c,'已取消所选商品的运行及排队',scope=product['batch_id'] if product else item['id'])
                        results.append({'itemId':change['itemId'],'status':'cancelled','message':'本次运行及排队已取消'})
                    except service.Error as exc:
                        results.append({'itemId':change['itemId'],'status':'failed','error':str(exc)})
                result = {'items':results}
                c.execute('INSERT INTO bulk_cancel_requests VALUES(?,?,?,?)',(owner,key,fingerprint,encode(result)))
        try:
            s.advance_queue()
        except (OSError,service.Error) as exc:
            result = {**result,'message':'取消已保存，清理信号或派发剩余商品失败：'+str(exc)}
        return result
