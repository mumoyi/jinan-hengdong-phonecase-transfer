"""Durable, account-owned reset of one transfer generation."""
import json
import uuid
from pathlib import Path
from phonecase import encode, digest, prepare


def init_reset_schema(c):
    columns = {row['name'] for row in c.execute('PRAGMA table_info(transfer_items)')}
    for name, declaration in (('generation', 'INTEGER NOT NULL DEFAULT 1'),
                              ('collection_key', "TEXT NOT NULL DEFAULT ''"),
                              ('previous_product_id', "TEXT NOT NULL DEFAULT ''")):
        if name not in columns:
            c.execute(f'ALTER TABLE transfer_items ADD COLUMN {name} {declaration}')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS transfer_resets(
      owner TEXT NOT NULL, request_id TEXT NOT NULL, request_body TEXT NOT NULL,
      response TEXT NOT NULL, previous_item TEXT NOT NULL, previous_product TEXT,
      PRIMARY KEY(owner,request_id));
    ''')
    c.commit()


def reset_options(item, product):
    if item['status'] == 'duplicate' or (product and product['state'] in ('success','publishing','pending_verification')):
        return []
    modes = ['recollect']
    if product and product['state'] in ('draft','confirmed','queued','claimed','failed','cancelled'):
        modes.append('republish')
    return modes


def reset_task(service, item_id, payload):
    scheduler = service.scheduler
    scheduler.media.guard()
    mode, generation, request_id = payload.get('mode'), payload.get('generation'), payload.get('requestId')
    if mode not in ('recollect','republish') or type(generation) is not int or generation < 1:
        raise service.Error(400, '请选择重置方式并刷新任务')
    if not isinstance(request_id,str) or not 1 <= len(request_id) <= 128 or 'runId' not in payload:
        raise service.Error(400, '请刷新后重置任务')
    fingerprint = encode([item_id, mode, generation, payload['runId']])
    # A retried response must not wait behind a long image restoration download.
    owner = service.owner()
    with scheduler._connection() as c:
        replay = c.execute('SELECT request_body,response FROM transfer_resets WHERE owner=? AND request_id=?', (owner,request_id)).fetchone()
    if replay:
        if replay['request_body'] != fingerprint:
            raise service.Error(409, '同一操作标识不能用于其他重置')
        return json.loads(replay['response'])
    with scheduler.cloud_imports.lock, scheduler._lock:
        signals = []
        owner = service.owner()
        defaults = service.defaults(owner)
        with scheduler._transaction() as c:
            previous = c.execute('SELECT * FROM transfer_resets WHERE owner=? AND request_id=?', (owner,request_id)).fetchone()
            if previous:
                if previous['request_body'] != fingerprint:
                    raise service.Error(409, '同一操作标识不能用于其他重置')
                return json.loads(previous['response'])
            found = c.execute('SELECT * FROM transfer_items WHERE id=? AND owner=? AND deleted=0', (item_id,owner)).fetchone()
            if not found:
                raise service.Error(404, '商品记录不存在')
            item = dict(found)
            product = c.execute('SELECT * FROM link_products WHERE id=?', (item['product_id'],)).fetchone()
            active = c.execute("SELECT r.* FROM runs r JOIN service_state s ON s.active_run_id=r.id WHERE s.id=1").fetchone()
            run = active if product and active and active['batch_id']==product['batch_id'] else None
            if item['generation'] != generation or payload['runId'] != (run['id'] if run else None):
                raise service.Error(409, '任务已变化，请刷新后操作')
            if mode not in reset_options(item, product):
                raise service.Error(409, '已上架或发布结果待核实，请先查看商品结果')
            if product and scheduler.media.state(product['id'])['state']=='restoring':
                raise service.Error(409,'正在恢复图片，请稍候')
            from main import timestamp
            if product:
                # Do not call cancel(), which advances other work before reset commits.
                runs = c.execute("SELECT * FROM runs WHERE batch_id=? AND status IN ('waiting_claim','running','timeout_waiting_exit')", (product['batch_id'],)).fetchall()
                for old_run in runs:
                    c.execute("UPDATE runs SET status='cancelled',finished_at=? WHERE id=?", (timestamp(),old_run['id']))
                    c.execute('UPDATE service_state SET active_run_id=NULL,next_dispatch_at=NULL WHERE active_run_id=?', (old_run['id'],))
                    signal_dir = Path(scheduler.settings()['triggerDirectories']['p4'])
                    signals.append(signal_dir / old_run['trigger_file'])
                c.execute("UPDATE night_queue SET status='completed' WHERE batch_id=?", (product['batch_id'],))
                c.execute("UPDATE batches SET status='cancelled',completed_at=? WHERE id=?", (timestamp(),product['batch_id']))
                c.execute("UPDATE batch_apps SET status='skipped' WHERE batch_id=?", (product['batch_id'],))
                c.execute("UPDATE link_products SET state='cancelled',message='任务已重置' WHERE id=?", (product['id'],))
            next_generation = generation + 1
            if mode == 'republish':
                document = json.loads(product['document'])
                if product['state'] == 'draft':
                    document, _ = prepare(document, scheduler.links.root(product['batch_id']))
                    c.execute('UPDATE link_products SET document=?,snapshot_hash=? WHERE id=?', (encode(document),digest(document),product['id']))
                elif digest(document) != product['snapshot_hash']:
                    raise service.Error(409, '商品资料已变化，请重新采集')
                c.execute("UPDATE link_products SET state='confirmed',run_id=NULL,message='' WHERE id=?", (product['id'],))
                frozen = dict(product)
                frozen['document'] = document
                frozen['state'] = 'confirmed'
                if scheduler.media.missing(frozen):
                    scheduler.media.request_restore(frozen,owner,connection=c)
                else:
                    scheduler.links.enqueue_in_transaction(c, frozen)
                c.execute("UPDATE transfer_items SET generation=?,status='ready',attempts=0,next_poll=0,message='',progress_text='' WHERE id=?", (next_generation,item_id))
                message = '恢复图片后上架' if scheduler.media.missing(frozen) else '已重新排队上架'
            else:
                batch_id = 'transfer-' + uuid.uuid4().hex
                collection_key = uuid.uuid4().hex
                body = encode({'links':[item['url']], **defaults, 'pricingRuleVersion':'color-max-v1'})
                c.execute('INSERT INTO transfer_batches VALUES(?,?,?,?,?,?,?)',
                          (batch_id,owner,'reset-'+uuid.uuid4().hex,body,defaults['priceAdjustment'],int(defaults['confirmBeforePublish']),defaults['stock']))
                c.execute('INSERT INTO transfer_members VALUES(?,?)', (batch_id,item_id))
                c.execute("UPDATE transfer_items SET generation=?,transfer_batch=?,collection_key=?,previous_product_id=?,product_id='',cloud_task=NULL,status='queued',attempts=0,next_poll=0,message='',progress_text='',collection_log=NULL WHERE id=?",
                          (next_generation,batch_id,collection_key,item['product_id'] or item['previous_product_id'],item_id))
                message = '已安排重新采集'
            response = {'accepted':True,'itemId':item_id,'generation':next_generation,'mode':mode,'message':message}
            c.execute('INSERT INTO transfer_resets VALUES(?,?,?,?,?,?)',
                      (owner,request_id,fingerprint,encode(response),encode(item),encode(dict(product)) if product else None))
            scheduler._log(c, message, scope=product['batch_id'] if product else item_id,
                           data={'itemId':item_id,'generation':next_generation,'mode':mode})
        for signal in signals:
            signal.unlink(missing_ok=True)
        scheduler.advance_queue()
        return response
