"""Account-owned final prices, edited by style and stored against stable SKU IDs."""
import copy
import json
from decimal import ROUND_HALF_UP

from phonecase import COLOR_NAMES, decimal, digest, encode, prepare


def init_schema(c):
    c.executescript('''
      CREATE TABLE IF NOT EXISTS price_requests(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(owner,request_id));
      CREATE TABLE IF NOT EXISTS price_results(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, product_id TEXT NOT NULL, response TEXT NOT NULL,
        PRIMARY KEY(owner,request_id,product_id));
    ''')


def price_range(values):
    numbers = []
    for value in values:
        try:
            numbers.append(decimal(value, '价格'))
        except ValueError:
            pass
    return {'min':str(min(numbers)), 'max':str(max(numbers))} if numbers else None


def style_summary(doc):
    rows = doc.get('skuRows', [])
    mapping = doc.get('target', {}).get('dimensionMap', {})
    colors = [d for d in doc.get('source', {}).get('dimensions', [])
              if (mapping.get(d['id']) or d.get('name') or d['id']) in COLOR_NAMES]
    color = colors[0] if len(colors) == 1 else None
    name = (mapping.get(color['id']) or color.get('name') or color['id']) if color else None
    explicit = bool(color and rows and all(isinstance(r.get('specs', {}).get(name),str)
                                          and r['specs'][name].strip() for r in rows))
    grouped = {}
    for row in rows:
        label = row['specs'][name] if explicit else '整条链接'
        key = 'style-' + digest([color['id'],label])[:24] if explicit else 'whole-product'
        grouped.setdefault(key, {'name':label,'rows':[]})['rows'].append(row)
    styles = []
    for key, group in grouped.items():
        members = group['rows']
        image = next((r.get('imagePath') for r in members if r.get('imagePath')),None)
        material = next((m['id'] for m in doc.get('materials',[]) if image and m.get('path') == image),None)
        styles.append({'id':key, 'name':group['name'], 'skuIds':[r['id'] for r in members],
                       'imageId':material, 'sourcePrice':price_range(r.get('sourcePrice') for r in members),
                       'salePrice':price_range(r.get('salePrice') for r in members),
                       'missingCount':sum(r.get('salePrice') is None for r in members),
                       'manualCount':sum(r['id'] in doc.get('manualPrices',{}) for r in members),
                       'skuCount':len(members)})
    return {'styles':styles, 'styleSelection':explicit,
            'missingPriceCount':sum(s['missingCount'] for s in styles)}


def edit_reason(product, item, active=False, restoring=False):
    if not item or item['deleted'] or item['status']=='duplicate':
        return '该商品记录不可修改'
    if product['state'] in ('success','publishing','pending_verification'):
        return '已上架或发布结果待核实，价格只读'
    if active or product['state'] in ('queued','claimed'):
        return '请先取消本次运行，再设置价格'
    if restoring:
        return '正在恢复图片，请稍后设置价格'
    if item['status']!='ready' or product['state'] not in ('draft','confirmed','failed','cancelled'):
        return '商品资料尚未准备完成'
    if not product['document'].get('skuRows'):
        return '尚未采集到规格，请重新采集'
    return ''


def read_product(service, c, owner, pid):
    row = c.execute('SELECT * FROM link_products WHERE id=?',(pid,)).fetchone()
    if not row:
        raise service.Error(404,'商品不存在')
    product = dict(row)
    product['document'] = json.loads(product['document'])
    if product['document'].get('ownerId') != owner:
        raise service.Error(404,'商品不存在')
    item = c.execute('SELECT * FROM transfer_items WHERE product_id=? AND owner=? AND id=?',
                     (pid,owner,product['document'].get('transferItemId'))).fetchone()
    active = c.execute("SELECT 1 FROM runs WHERE batch_id=? AND status IN ('waiting_claim','running','timeout_waiting_exit')",
                       (product['batch_id'],)).fetchone()
    restoring = c.execute("SELECT 1 FROM media_products WHERE product=? AND state='restoring'",(pid,)).fetchone()
    reason = edit_reason(product,item,bool(active),bool(restoring))
    return product,item,reason


def public_product(product,item,reason):
    return {'productId':product['id'], 'title':product['document'].get('title') or product['id'],
            'revision':product['revision'], 'generation':item['generation'] if item else None,
            'canSetPrice':not reason, 'priceEditReason':reason, **style_summary(product['document'])}


def validate_changes(service, product, item, change):
    if (type(change.get('revision')) is not int or type(change.get('generation')) is not int
            or product['revision']!=change['revision'] or not item or item['generation']!=change['generation']):
        raise service.Error(409,'商品资料或任务已变化，请刷新预览')
    styles = {s['id']:s for s in style_summary(product['document'])['styles']}
    updates = change.get('changes')
    if not isinstance(updates,list) or not updates or len(updates)>len(styles):
        raise service.Error(400,'请选择要设置的款式')
    cleaned, seen = [], set()
    for update in updates:
        if not isinstance(update,dict) or update.get('styleId') not in styles or update['styleId'] in seen:
            raise service.Error(400,'款式不存在或重复，请刷新预览')
        action = update.get('action')
        if action not in ('set','restore'):
            raise service.Error(400,'请选择设置价格或恢复自动价格')
        value = None
        if action=='set':
            try:
                if update.get('price') is None or str(update['price']).strip()=='':raise ValueError('请输入售价')
                value = format(decimal(update['price'],'售价').quantize(decimal('0.01','精度'),rounding=ROUND_HALF_UP),'.2f')
            except ValueError as exc:
                raise service.Error(400,str(exc)) from exc
        seen.add(update['styleId'])
        cleaned.append({'style':styles[update['styleId']], 'action':action, 'price':value})
    return cleaned


def apply_changes(doc, changes, mode, root):
    updated = copy.deepcopy(doc)
    overrides = updated.setdefault('manualPrices',{})
    rows = {r['id']:r for r in doc['skuRows']}
    for change in changes:
        for sid in change['style']['skuIds']:
            if change['action']=='restore':
                overrides.pop(sid,None)
            elif mode=='overwrite' or rows[sid].get('salePrice') is None:
                overrides[sid] = change['price']
    if not overrides:updated.pop('manualPrices',None)
    if updated.get('manualPrices',{})==doc.get('manualPrices',{}):
        return doc,0
    updated,_ = prepare(updated,root)
    changed = sum(doc.get('manualPrices',{}).get(sid)!=updated.get('manualPrices',{}).get(sid) for sid in rows)
    return updated,changed


def requested_items(service,payload):
    if not isinstance(payload,dict):raise service.Error(400,'请选择商品')
    items = payload.get('items')
    if items is None:
        ids = payload.get('productIds',[])
        if not isinstance(ids,list):raise service.Error(400,'请选择商品')
        items = [{'productId':pid} for pid in ids]
    if not isinstance(items,list) or not 1<=len(items)<=500:
        raise service.Error(400,'每次请选择1至500个商品')
    ids=[]
    for item in items:
        if not isinstance(item,dict) or not isinstance(item.get('productId'),str) or not item['productId']:
            raise service.Error(400,'商品格式错误')
        ids.append(item['productId'])
    if len(set(ids))!=len(ids):raise service.Error(400,'请勿重复选择同一商品')
    return items


def preview(service,payload):
    owner=service.owner(); results=[]
    for change in requested_items(service,payload):
        try:
            with service.scheduler._connection() as c:
                product,item,reason=read_product(service,c,owner,change['productId'])
            public=public_product(product,item,reason)
            if 'changes' in change:
                if reason:raise service.Error(409,reason)
                changes=validate_changes(service,product,item,change)
                public['proposals']=[{'styleId':r['style']['id'],'action':r['action'],'price':r['price']} for r in changes]
                public['existingStyleCount']=sum(r['action']=='set' and r['style']['missingCount']<r['style']['skuCount'] for r in changes)
                for mode in ('fill','overwrite'):
                    doc,count=apply_changes(product['document'],changes,mode,service.scheduler.links.root(product['batch_id']))
                    public[mode]={'changedSkuCount':count,'styles':style_summary(doc)['styles']}
            results.append(public)
        except service.Error as exc:
            results.append({'productId':change['productId'],'error':str(exc)})
    return {'items':results}


def save_prices(service,payload):
    items=requested_items(service,payload);owner=service.owner();s=service.scheduler
    request_id=payload.get('requestId');mode=payload.get('mode')
    if not isinstance(request_id,str) or not 1<=len(request_id)<=128 or mode not in ('fill','overwrite'):
        raise service.Error(400,'请选择仅补缺价或覆盖所选价格，并刷新后保存')
    fingerprint=encode({'items':items,'mode':mode})
    with s._transaction() as c:
        prior=c.execute('SELECT body FROM price_requests WHERE owner=? AND request_id=?',(owner,request_id)).fetchone()
        if prior and prior[0]!=fingerprint:raise service.Error(409,'本次保存内容已变化，请重新预览')
        c.execute('INSERT OR IGNORE INTO price_requests VALUES(?,?,?)',(owner,request_id,fingerprint))
    results=[]
    for change in items:
        pid=change['productId']
        with s._transaction() as c:
            prior=c.execute('SELECT response FROM price_results WHERE owner=? AND request_id=? AND product_id=?',(owner,request_id,pid)).fetchone()
            if prior:
                results.append(json.loads(prior[0]));continue
            try:
                if service.owner()!=owner:raise service.Error(409,'账号已变化，请重新打开价格设置')
                s.media.guard()
                product,item,reason=read_product(service,c,owner,pid)
                if reason:raise service.Error(409,reason)
                changes=validate_changes(service,product,item,change)
                doc,count=apply_changes(product['document'],changes,mode,s.links.root(product['batch_id']))
                revision=product['revision']
                if count:
                    revision+=1
                    c.execute('UPDATE link_products SET document=?,revision=?,snapshot_hash=? WHERE id=?',
                              (encode(doc),revision,digest(doc) if product['state']!='draft' else '',pid))
                    from main import timestamp
                    s._log(c,'手动设置商品价格',scope=product['batch_id'],data={'productId':pid,'mode':mode,'changedSkuCount':count,
                           'previousRevision':product['revision'],'revision':revision,'changes':change['changes'],
                           'previousManualPrices':product['document'].get('manualPrices',{}),'manualPrices':doc.get('manualPrices',{}),'time':timestamp()})
                result={'productId':pid,'status':'saved' if count else 'skipped','changedSkuCount':count,'revision':revision,
                        'message':'价格已保存' if count else '没有需要修改的价格'}
            except service.Error as exc:
                result={'productId':pid,'status':'failed','error':str(exc)}
            c.execute('INSERT INTO price_results VALUES(?,?,?,?)',(owner,request_id,pid,encode(result)))
            results.append(result)
    return {'items':results}
