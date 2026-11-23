"""One durable second pass after every member has completed its first attempt."""
import json
from datetime import timedelta
from pathlib import Path

from phonecase import encode

FINISHED = {'success','listing_failed','collection_failed','cancelled','skipped','duplicate','incomplete','verification','timeout','signal_failed'}


def init_schema(c):
    c.executescript('''
      CREATE TABLE IF NOT EXISTS listing_attempts(
        batch_id INTEGER NOT NULL,item_id TEXT NOT NULL,round INTEGER NOT NULL,
        generation INTEGER,product_id TEXT,run_id TEXT,status TEXT NOT NULL,message TEXT NOT NULL,
        started_at TEXT NOT NULL,finished_at TEXT,retry_allowed INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(batch_id,item_id,round));
      CREATE INDEX IF NOT EXISTS listing_attempts_pending ON listing_attempts(batch_id,round,finished_at);
      CREATE TABLE IF NOT EXISTS trigger_retry_requests(
        owner TEXT NOT NULL,request_id TEXT NOT NULL,body TEXT NOT NULL,payload TEXT NOT NULL,response TEXT,
        PRIMARY KEY(owner,request_id));
    ''')


def register(c, batch_id):
    from main import timestamp
    for m in c.execute('SELECT * FROM listing_members WHERE batch_id=?',(batch_id,)).fetchall():
        c.execute('INSERT INTO listing_attempts VALUES(?,?,1,?,?,?,?,?,?,?,1)',
                  (batch_id,m['item_id'],m['generation'],m['product_id'],m['run_id'],m['status'],m['message'],
                   timestamp(),timestamp() if m['terminal'] else None))


def capture(c, member, status, message, product_id):
    from main import timestamp
    attempt=c.execute('SELECT * FROM listing_attempts WHERE batch_id=? AND item_id=? ORDER BY round DESC LIMIT 1',
                      (member['batch_id'],member['item_id'])).fetchone()
    if not attempt:
        run=c.execute('SELECT status FROM runs WHERE id=?',(member['run_id'],)).fetchone() if member['run_id'] else None
        return status,message,status in FINISHED-{'verification'} and not (status=='timeout' and run and run['status']=='timeout_waiting_exit')
    if not attempt['finished_at']:
        run=c.execute('SELECT * FROM runs WHERE id=?',(member['run_id'],)).fetchone() if member['run_id'] else None
        done=status in FINISHED and not (run and run['status'] in ('waiting_claim','running','timeout_waiting_exit') and status!='success')
        c.execute('''UPDATE listing_attempts SET product_id=?,run_id=?,status=?,message=?,started_at=?,finished_at=?
            WHERE batch_id=? AND item_id=? AND round=?''',
            (product_id,member['run_id'],status,message,run['created_at'] if run else attempt['started_at'],
             (run['finished_at'] if run else None) or timestamp() if done else None,
             member['batch_id'],member['item_id'],attempt['round']))
        attempt=c.execute('SELECT * FROM listing_attempts WHERE batch_id=? AND item_id=? AND round=?',
                          (member['batch_id'],member['item_id'],attempt['round'])).fetchone()
    p=c.execute('SELECT state FROM link_products WHERE id=?',(product_id,)).fetchone() if product_id else None
    eligible=(attempt['round']==1 and attempt['retry_allowed'] and attempt['finished_at']
              and attempt['status'] in ('listing_failed','timeout','signal_failed')
              and (attempt['run_id'] or attempt['status']=='signal_failed')
              and p and p['state'] in ('failed','queued') and status!='cancelled')
    if eligible:
        # Reserve the frozen pictures/settings while waiting for the rest of the first pass.
        c.execute("UPDATE link_products SET state='queued' WHERE id=? AND state='failed'",(product_id,))
        c.execute("UPDATE night_queue SET status='completed' WHERE batch_id=(SELECT batch_id FROM link_products WHERE id=?)",(product_id,))
        return 'waiting_retry','等待整批第一轮结束后补试；'+attempt['message'],False
    return status,message,status in FINISHED-{'verification'}


def cancel(c, product_id):
    c.execute('''UPDATE listing_attempts SET retry_allowed=0 WHERE product_id=?''',(product_id,))
    c.execute("UPDATE listing_members SET status='cancelled',message='补试已取消',terminal=1 WHERE product_id=? AND status='waiting_retry'",(product_id,))


def advance(s, c, owner):
    from main import timestamp
    batches=c.execute('''SELECT DISTINCT b.id FROM listing_batches b JOIN listing_members m ON m.batch_id=b.id
        WHERE b.owner=? AND m.status='waiting_retry' ORDER BY b.id DESC''',(owner,)).fetchall()
    for batch in batches:
        if c.execute('SELECT 1 FROM listing_attempts WHERE batch_id=? AND round=1 AND finished_at IS NULL',(batch['id'],)).fetchone():continue
        for m in c.execute("SELECT * FROM listing_members WHERE batch_id=? AND status='waiting_retry' ORDER BY position",(batch['id'],)).fetchall():
            item=c.execute('SELECT * FROM transfer_items WHERE id=? AND owner=?',(m['actual_item_id'],owner)).fetchone()
            a=c.execute('SELECT * FROM listing_attempts WHERE batch_id=? AND item_id=? ORDER BY round DESC LIMIT 1',(batch['id'],m['item_id'])).fetchone()
            p=c.execute('SELECT * FROM link_products WHERE id=?',(m['product_id'],)).fetchone()
            intent=c.execute('SELECT * FROM bulk_publish_intents WHERE owner=? AND item_id=?',(owner,m['actual_item_id'])).fetchone()
            if not (item and not item['deleted'] and item['generation']==m['generation'] and p and p['state']=='queued'
                    and a and a['round']==1 and a['retry_allowed'] and intent and intent['sequence']==batch['id']):
                c.execute("UPDATE listing_members SET status='cancelled',message='商品已变更，本次补试已撤销',terminal=1 WHERE batch_id=? AND item_id=?",(batch['id'],m['item_id']))
                continue
            generation=item['generation']+1
            c.execute("UPDATE transfer_items SET generation=? WHERE id=?",(generation,item['id']))
            c.execute("UPDATE link_products SET state='confirmed',run_id=NULL,message='' WHERE id=?",(p['id'],))
            product=dict(p,document=json.loads(p['document']),state='confirmed')
            if s.media.missing(product):
                s.media.request_restore(product,owner,connection=c);status,intent_status='restoring','pending'
            else:
                s.links.enqueue_in_transaction(c,product);status,intent_status='queued','queued'
            c.execute('UPDATE listing_members SET generation=?,run_id=NULL,status=?,message=?,terminal=0 WHERE batch_id=? AND item_id=?',
                      (generation,status,'补试轮：等待触发',batch['id'],m['item_id']))
            c.execute('UPDATE bulk_publish_intents SET generation=?,status=? WHERE owner=? AND item_id=?',
                      (generation,intent_status,owner,item['id']))
            c.execute('INSERT INTO listing_attempts VALUES(?,?,2,?,?,NULL,?,?,?,NULL,0)',
                      (batch['id'],m['item_id'],generation,p['id'],status,'补试轮',timestamp()))
            s._log(c,'整批第一轮结束，已安排补试轮',scope=p['batch_id'],data={'listingBatchId':batch['id'],'itemId':item['id']})


def signal_failed(s, c, run_id, batch_id, app_id, token, name, at, error):
    from main import HANDOFF_DELAY_SECONDS
    from listing_history import bind_run
    message='触发信号发送失败：'+str(error)
    result=encode({'status':'partial_failed','triggerFailure':True,'message':message})
    old=c.execute('SELECT trigger_file FROM runs WHERE id=?',(run_id,)).fetchone()
    if old:
        c.execute("UPDATE runs SET status='partial_failed',finished_at=?,result_json=? WHERE id=?",(at.isoformat(),result,run_id))
    else:
        c.execute("INSERT INTO runs(id,batch_id,app_id,run_token,trigger_file,status,created_at,finished_at,result_json) VALUES(?,?,?,?,?,'partial_failed',?,?,?)",
                  (run_id,batch_id,app_id,token,name,at.isoformat(),at.isoformat(),result))
    bind_run(c,run_id,batch_id)
    c.execute("UPDATE link_products SET state='failed',run_id=?,message=? WHERE batch_id=?",(run_id,message,batch_id))
    c.execute("UPDATE batch_apps SET status='partial_failed',result_json=? WHERE batch_id=? AND app_id=?",(result,batch_id,app_id))
    c.execute("UPDATE night_queue SET status='completed' WHERE batch_id=?",(batch_id,))
    c.execute("UPDATE batches SET status='partial_failed',completed_at=?,message=? WHERE id=?",(at.isoformat(),message,batch_id))
    c.execute('UPDATE service_state SET next_dispatch_at=? WHERE id=1',((at+timedelta(seconds=HANDOFF_DELAY_SECONDS)).isoformat(),))
    c.execute('UPDATE service_state SET active_run_id=NULL WHERE active_run_id=?',(run_id,))
    folder=Path(s.settings()['triggerDirectories'][app_id])
    for filename in (name,'pending_'+name):c.execute('INSERT OR IGNORE INTO bulk_signal_cleanup VALUES(?)',(str(folder/filename),))
    if old:c.execute('INSERT OR IGNORE INTO bulk_signal_cleanup VALUES(?)',(str(folder/old['trigger_file']),))
    s._log(c,message,scope=batch_id,level='error',data={'runId':run_id})


def capability(c, item, product):
    result={'canRetryTrigger':False,'retryTriggerRunId':None}
    if not product or product['state'] in ('success','pending_verification','publishing'):return result
    run=c.execute('SELECT * FROM runs WHERE batch_id=? ORDER BY rowid DESC LIMIT 1',(product['batch_id'],)).fetchone()
    if run and (run['status']=='waiting_claim' or (run['status'] in ('timeout','timeout_waiting_exit') and product['state'] in ('queued','failed','claimed'))):
        result.update(canRetryTrigger=True,retryTriggerRunId=run['id'])
    result['timedOut']=bool(run and run['status']=='timeout' and product['state']=='failed')
    waiting=c.execute("SELECT 1 FROM listing_members WHERE actual_item_id=? AND generation=? AND status='waiting_retry'",(item['id'],item['generation'])).fetchone()
    result['waitingRetry']=bool(waiting)
    attempt=c.execute('''SELECT a.round FROM listing_attempts a JOIN listing_members m ON m.batch_id=a.batch_id AND m.item_id=a.item_id
        WHERE m.actual_item_id=? AND m.generation=? ORDER BY a.batch_id DESC,a.round DESC LIMIT 1''',(item['id'],item['generation'])).fetchone()
    result['listingRound']=attempt['round'] if attempt else None
    return result


def manual(service, item_id, body):
    import bulk_publish
    s=service.scheduler;owner=service.owner();key=body.get('requestId')
    if not isinstance(key,str) or not 1<=len(key)<=100:raise service.Error(400,'请刷新后重试')
    fingerprint=encode({'itemId':item_id,'generation':body.get('generation'),'runId':body.get('runId')})
    with s.cloud_imports.lock,s._lock:
        if owner!=service.owner():raise service.Error(409,'账号已变化，请刷新')
        with s._transaction() as c:
            old=c.execute('SELECT * FROM trigger_retry_requests WHERE owner=? AND request_id=?',(owner,key)).fetchone()
            if old:
                if old['body']!=fingerprint:raise service.Error(409,'本次操作内容已变化，请刷新')
                if old['response']:return json.loads(old['response'])
                payload=json.loads(old['payload'])
            else:
                item,p,view=bulk_publish.item_view(service,c,owner,item_id)
                cap=capability(c,item,p)
                if not cap['canRetryTrigger'] or body.get('generation')!=item['generation'] or body.get('runId')!=cap['retryTriggerRunId']:
                    raise service.Error(409,'任务已变化，请刷新后重试触发')
                payload={'items':[dict(view,mode='keep')],'requestId':'trigger-'+key}
                c.execute('INSERT INTO trigger_retry_requests VALUES(?,?,?,?,NULL)',(owner,key,fingerprint,encode(payload)))
        result=bulk_publish.execute(service,payload)
        with s._transaction() as c:c.execute('UPDATE trigger_retry_requests SET response=? WHERE owner=? AND request_id=?',(encode(result),owner,key))
        return result
