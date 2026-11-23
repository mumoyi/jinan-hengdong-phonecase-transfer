"""Persistent listing attempts; terminal results never follow a later retry."""
import json

TERMINAL = {'success', 'listing_failed', 'collection_failed', 'cancelled', 'skipped', 'duplicate', 'incomplete'}


def init_schema(c):
    from listing_retry import init_schema as init_retry_schema
    init_retry_schema(c)
    c.executescript('''
      CREATE TABLE IF NOT EXISTS listing_batches(
        id INTEGER PRIMARY KEY, owner TEXT NOT NULL, created_at TEXT NOT NULL,
        parent_id INTEGER, historical INTEGER NOT NULL DEFAULT 0);
      CREATE TABLE IF NOT EXISTS listing_members(
        batch_id INTEGER NOT NULL, item_id TEXT NOT NULL, actual_item_id TEXT NOT NULL,
        generation INTEGER, product_id TEXT, run_id TEXT, title TEXT NOT NULL,
        decision TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
        terminal INTEGER NOT NULL DEFAULT 0, position INTEGER NOT NULL,
        PRIMARY KEY(batch_id,item_id));
      CREATE INDEX IF NOT EXISTS listing_members_active ON listing_members(terminal,actual_item_id,generation);
      CREATE TABLE IF NOT EXISTS listing_run_records(
        run_id TEXT PRIMARY KEY, owner TEXT NOT NULL, item_id TEXT NOT NULL,
        generation INTEGER NOT NULL, product_id TEXT NOT NULL, title TEXT NOT NULL, style_code TEXT NOT NULL);
    ''')
    if 'created_at' not in {r['name'] for r in c.execute('PRAGMA table_info(transfer_items)')}:
        c.execute("ALTER TABLE transfer_items ADD COLUMN created_at TEXT NOT NULL DEFAULT ''")
        c.execute("""UPDATE transfer_items SET created_at=COALESCE((SELECT b.created_at FROM
            link_products p JOIN batches b ON b.id=p.batch_id WHERE p.id=transfer_items.product_id),'')""")
    c.executescript('''CREATE TRIGGER IF NOT EXISTS transfer_item_created AFTER INSERT ON transfer_items
        WHEN NEW.created_at='' BEGIN UPDATE transfer_items SET created_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now') WHERE id=NEW.id; END;''')
    # Old requests contain exact membership, but not necessarily a completed outcome.
    for request in c.execute('SELECT * FROM bulk_publish_requests WHERE sequence NOT IN (SELECT id FROM listing_batches)').fetchall():
        body=json.loads(request['body'])
        create(c,request['sequence'],request['owner'],body.get('items',[]) if isinstance(body,dict) else body,
               json.loads(request['response']).get('items',[]),historical=True)
    c.commit()


def create(c, sequence, owner, changes, results, parent=None, historical=False):
    from main import timestamp
    c.execute('INSERT INTO listing_batches VALUES(?,?,?,?,?)',(sequence,owner,'' if historical else timestamp(),parent,int(historical)))
    result_map = {r['itemId']:r for r in results}
    for position, change in enumerate(changes):
        iid = change['itemId']; r = result_map.get(iid,{})
        actual = r.get('actualItemId',change.get('actualItemId',iid))
        item = c.execute('SELECT * FROM transfer_items WHERE id=? AND owner=?',(actual,owner)).fetchone()
        generation = r.get('generation',change.get('generation'))
        product_id = item['product_id'] if item and item['generation']==generation else None
        product = c.execute('SELECT document FROM link_products WHERE id=?',(product_id,)).fetchone()
        title = json.loads(product['document']).get('title') if product else None
        status = {'failed':'listing_failed','signaled':'waiting_claim'}.get(r.get('status'),r.get('status','incomplete'))
        run_id = r.get('runId')
        message = r.get('error') or r.get('message','')
        if historical and status not in TERMINAL:
            intent = c.execute('SELECT 1 FROM bulk_publish_intents WHERE sequence=? AND item_id=? AND generation=?',(sequence,actual,generation)).fetchone()
            run = c.execute('SELECT * FROM runs WHERE id=?',(run_id,)).fetchone() if run_id else None
            if run:
                previous=c.execute('SELECT id,document FROM link_products WHERE batch_id=?',(run['batch_id'],)).fetchone()
                if previous:
                    product_id=previous['id'];doc=json.loads(previous['document']);title=doc.get('title')
                    if generation is not None:
                        c.execute('INSERT OR IGNORE INTO listing_run_records VALUES(?,?,?,?,?,?,?)',
                                  (run_id,owner,actual,generation,product_id,title or '',str(doc.get('styleCode') or '')))
                if run['status'] in ('success','cancelled'):
                    status=run['status']
                elif run['status'] in ('partial_failed','skipped','timeout') and not intent:
                    status,message='incomplete','历史结果不完整'
            elif not intent:
                status, message = 'incomplete','历史结果不完整'
        c.execute('INSERT INTO listing_members VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                  (sequence,iid,actual,generation,product_id,run_id,title or change.get('title') or (item['url'] if item else iid),
                   change.get('mode','keep'),status,message,int(status in TERMINAL),position))

    if not historical:
        from listing_retry import register
        register(c,sequence)


def bind_run(c, run_id, product_batch):
    row = c.execute("""SELECT p.id,p.document,i.id AS item_id,i.owner,i.generation FROM link_products p
        JOIN transfer_items i ON i.product_id=p.id AND i.status!='duplicate' WHERE p.batch_id=? ORDER BY i.rowid LIMIT 1""",(product_batch,)).fetchone()
    if not row: return
    doc = json.loads(row['document'])
    c.execute('INSERT OR IGNORE INTO listing_run_records VALUES(?,?,?,?,?,?,?)',
              (run_id,row['owner'],row['item_id'],row['generation'],row['id'],doc.get('title',''),str(doc.get('styleCode') or '')))
    c.execute('''UPDATE listing_members SET run_id=?,product_id=? WHERE terminal=0 AND EXISTS(
        SELECT 1 FROM transfer_items i WHERE i.id=listing_members.actual_item_id
        AND i.generation=listing_members.generation AND i.product_id=?)''',(run_id,row['id'],row['id']))


def sync(c):
    for m in c.execute('SELECT * FROM listing_members WHERE terminal=0').fetchall():
        item = c.execute('SELECT * FROM transfer_items WHERE id=?',(m['actual_item_id'],)).fetchone()
        status, message, pid, title = m['status'],m['message'],m['product_id'],m['title']
        run = c.execute('SELECT * FROM runs WHERE id=?',(m['run_id'],)).fetchone() if m['run_id'] else None
        if run and run['status']=='cancelled':
            status,message = 'cancelled','本次运行已取消或被新的上架操作结束'
        elif not item or item['deleted'] or item['generation']!=m['generation']:
            status,message = 'cancelled','本轮已结束，商品已删除或进入新轮次'
        else:
            pid = item['product_id'] or pid
            p = c.execute('SELECT * FROM link_products WHERE id=?',(pid,)).fetchone() if pid else None
            media = c.execute('SELECT state,message FROM media_products WHERE product=?',(pid,)).fetchone() if pid else None
            intent = c.execute('SELECT status FROM bulk_publish_intents WHERE sequence=? AND item_id=? AND generation=?',
                               (m['batch_id'],m['actual_item_id'],m['generation'])).fetchone()
            if p:
                title = json.loads(p['document']).get('title') or title
                message = p['message'] or (message if status=='signal_failed' else '')
            earlier=c.execute('''SELECT 1 FROM listing_members m JOIN transfer_items i ON i.id=m.actual_item_id
                WHERE m.batch_id=? AND m.position<? AND i.product_id=? AND i.product_id!='' LIMIT 1''',
                (m['batch_id'],m['position'],pid)).fetchone() if item['status']=='duplicate' else None
            if item['status']=='duplicate' and not m['run_id'] and ((p and p['state']=='success') or earlier):
                status='skipped' if p and p['state']=='success' else 'duplicate'
                message='此前已成功，跳过' if status=='skipped' else '同一商品已合并处理'
            elif p and p['state']=='success':
                status='success' if m['run_id'] else 'skipped'
                if status=='skipped': message='此前已成功，跳过'
            elif run and run['status'] in ('waiting_claim','running','timeout_waiting_exit'):
                status={'waiting_claim':'waiting_claim','running':'running','timeout_waiting_exit':'timeout'}[run['status']]
            elif run and json.loads(run['result_json'] or '{}').get('triggerFailure'):
                status,message='signal_failed',json.loads(run['result_json'])['message']
            elif run and run['status']=='timeout':
                status='verification' if p and p['state']=='pending_verification' else 'timeout'
            elif intent and intent['status']=='ended': status='cancelled'
            elif item['status'] in ('error','source_failed'): status,message='collection_failed',item['message']
            elif media and media['state']=='restoring': status,message='restoring',media['message']
            elif media and media['state']=='restore_failed': status,message='listing_failed',media['message']
            elif status=='signal_failed' and p and p['state']=='queued': pass
            elif p:
                status={'failed':'listing_failed','cancelled':'cancelled','pending_verification':'verification',
                        'queued':'queued','claimed':'running','publishing':'running','draft':'queued','confirmed':'queued'}.get(p['state'],'collecting')
            else: status,message='collecting',item['progress_text'] or item['message']
        from listing_retry import capture
        status,message,terminal=capture(c,m,status,message,pid)
        c.execute('UPDATE listing_members SET status=?,message=?,product_id=?,title=?,terminal=? WHERE batch_id=? AND item_id=?',
                  (status,message,pid,title,int(terminal),m['batch_id'],m['item_id']))


def read(service, batch_id=None):
    owner = service.owner(); batches=[]
    with service.scheduler._transaction() as c:
        sync(c)
        rows=c.execute('SELECT * FROM listing_batches WHERE owner=? ORDER BY id DESC',(owner,)).fetchall()
        for row in rows:
            if batch_id is not None and row['id']!=batch_id: continue
            members=[]; counts={}
            for m in c.execute('SELECT * FROM listing_members WHERE batch_id=? ORDER BY position',(row['id'],)):
                counts[m['status']]=counts.get(m['status'],0)+1
                current=c.execute('SELECT generation,deleted FROM transfer_items WHERE id=? AND owner=?',(m['actual_item_id'],owner)).fetchone()
                members.append({'itemId':m['item_id'],'actualItemId':m['actual_item_id'],'productId':m['product_id'],
                                'generation':m['generation'],'runId':m['run_id'],'title':m['title'],'status':m['status'],
                                'message':m['message'] or {'waiting_claim':'已发出信号，等待影刀领取','queued':'等待前一条完成',
                                    'collecting':'正在采集，准备完成后上架','restoring':'正在恢复图片，完成后上架'}.get(m['status'],''),
                                'decision':m['decision'],'terminal':bool(m['terminal']),
                                'attempts':[dict(a) for a in c.execute('SELECT round,run_id,status,message,started_at,finished_at FROM listing_attempts WHERE batch_id=? AND item_id=? ORDER BY round',(row['id'],m['item_id']))],
                                'recordAvailable':bool(current and not current['deleted']),
                                'historicalGeneration':bool(current and current['generation']!=m['generation'])})
            batches.append({'id':row['id'],'createdAt':row['created_at'],'parentId':row['parent_id'],
                            'historical':bool(row['historical']),'items':members,'counts':counts,
                            'finished':sum(m['terminal'] for m in members),'total':len(members)})
    if batch_id is not None:
        if not batches: raise service.Error(404,'上架批次不存在')
        return batches[0]
    return {'batches':batches}


def flow_errors(s, owner, limit):
    with s._connection() as c:
        rows=c.execute("""SELECT e.*,p.id AS product_id,p.document FROM events e
            JOIN link_products p ON p.batch_id=e.scope
            WHERE e.level='error' AND json_extract(p.document,'$.ownerId')=? ORDER BY e.id DESC LIMIT ?""",(owner,limit)).fetchall()
        output=[]
        for row in rows:
            data=json.loads(row['data_json'] or '{}'); doc=json.loads(row['document'])
            link=c.execute('SELECT * FROM listing_run_records WHERE run_id=? AND owner=?',(data.get('runId'),owner)).fetchone()
            # Legacy events can only link through an exact product identity, never title.
            current=c.execute("SELECT * FROM transfer_items WHERE product_id=? AND owner=? AND status!='duplicate' ORDER BY rowid LIMIT 1",(row['product_id'],owner)).fetchone()
            if link: current=c.execute('SELECT * FROM transfer_items WHERE id=? AND owner=?',(link['item_id'],owner)).fetchone()
            available=bool(current and not current['deleted'])
            historical=bool(link and current and link['generation']!=current['generation'])
            if not link and current:
                run=c.execute('SELECT run_id FROM link_products WHERE id=?',(row['product_id'],)).fetchone()
                historical=bool(data.get('runId') and run['run_id']!=data['runId'])
            output.append({'id':row['id'],'createdAt':row['created_at'],'scope':row['scope'],'message':row['message'],
                           'productTitle':link['title'] if link else doc.get('title',''),'styleCode':str(doc.get('styleCode') or data.get('product') or ''),
                           'data':data,'itemId':current['id'] if available else None,'historicalGeneration':historical,
                           'recordReason':'' if available else '对应记录已删除或历史关联信息不完整'})
        return output
