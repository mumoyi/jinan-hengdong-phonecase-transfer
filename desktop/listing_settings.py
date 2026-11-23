"""Per-product listing settings and atomic, reviewed manual publishing."""
import copy
import json
import uuid

from manual_prices import read_product, requested_items
from phonecase import MODEL_NAMES, digest, encode, prepare
from phonecase_attributes import apply_attributes

COMMON = ('listingBrand', 'listingManufacturer', 'stock', 'sortModelsDescending')


def init_schema(c):
    c.executescript('''
      CREATE TABLE IF NOT EXISTS listing_setting_requests(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(owner,request_id));
      CREATE TABLE IF NOT EXISTS listing_setting_results(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, product_id TEXT NOT NULL, response TEXT NOT NULL,
        PRIMARY KEY(owner,request_id,product_id));
    ''')


def fields(doc):
    return COMMON + (('tmallDefaultPrice',) if doc.get('source', {}).get('sourcePlatform') == 'tmall' else ('priceAdjustment',))


def current_settings(doc):
    values = {'listingBrand':doc.get('listingBrand', ''), 'listingManufacturer':doc.get('listingManufacturer', ''),
              'stock':doc.get('target', {}).get('stock', 1), 'sortModelsDescending':doc.get('sortModelsDescending', False),
              'priceAdjustment':doc.get('pricing', {}).get('adjustment', '0.00'), 'tmallDefaultPrice':doc.get('tmallDefaultPrice')}
    return {key:values[key] for key in fields(doc)}


def initial_settings(c, product, item):
    doc = product['document']
    if 'initialListingSettings' in doc:
        return copy.deepcopy(doc['initialListingSettings'])
    batch = c.execute('SELECT * FROM transfer_batches WHERE id=?', (item['transfer_batch'],)).fetchone() if item else None
    if not batch:
        return current_settings(doc)
    body = json.loads(batch['request_body'])
    values = {'listingBrand':'', 'listingManufacturer':'', 'sortModelsDescending':False, 'tmallDefaultPrice':None,
              'priceAdjustment':batch['adjustment'], 'stock':batch['stock'], **body}
    return {key:values[key] for key in fields(doc)}


def normalize(service, settings):
    return {k:v for k,v in service.clean_settings({'priceAdjustment':'0.00', 'stock':1,
                'confirmBeforePublish':True, **settings}).items() if k in settings}


def context(service, c, owner, pid):
    product, item, reason = read_product(service, c, owner, pid)
    doc = product['document']
    current = normalize(service, current_settings(doc))
    initial = normalize(service, initial_settings(c, product, item))
    defaults = service.defaults(owner)
    defaults = {k:defaults[k] for k in fields(doc)}
    public = {'productId':pid, 'itemId':item['id'] if item else None, 'title':doc.get('title') or pid,
              'platform':doc.get('source', {}).get('sourcePlatform', 'douyin'), 'revision':product['revision'],
              'generation':item['generation'] if item else None, 'current':current, 'initial':initial,
              'defaults':defaults, 'defaultsHash':digest(defaults), 'canEdit':not reason,
              'reason':reason.replace('设置价格', '修改设置').replace('价格只读', '设置只读'),
              'differences':[k for k in current if current[k] != defaults[k]],
              'skuCount':len(doc.get('skuRows', [])), 'manualPriceCount':len(doc.get('manualPrices', {}))}
    if item:
        from bulk_publish import cancel_capability
        public.update(cancel_capability(c,item,product))
    return product, item, public


def change_document(service, product, public, change):
    mode = change.get('mode')
    if mode not in ('keep', 'current', 'custom', 'restore'):
        raise service.Error(400, '请选择沿用、应用当前、修改或还原设置')
    clear = change.get('resetManualPrices', False)
    if type(clear) is not bool or (clear and mode == 'keep'):
        raise service.Error(400, '请选择是否保留手动售价')
    if mode == 'keep':
        return copy.deepcopy(product['document']), public['current']
    values = public['defaults'] if mode == 'current' else public['initial'] if mode == 'restore' else change.get('values')
    if not isinstance(values, dict) or set(values) - set(COMMON + ('priceAdjustment', 'tmallDefaultPrice')):
        raise service.Error(400, '请选择要修改的上架参数')
    values = {k:v for k,v in values.items() if k in public['current']}
    target = normalize(service, {**public['current'], **values})
    doc = copy.deepcopy(product['document'])
    if target == public['current'] and (not clear or not doc.get('manualPrices')):
        return doc, target
    doc.setdefault('initialListingSettings', public['initial'])
    for key in ('listingBrand', 'listingManufacturer', 'sortModelsDescending', 'tmallDefaultPrice'):
        if key in target: doc[key] = target[key]
    doc['target']['stock'] = target['stock']
    if 'priceAdjustment' in target: doc['pricing']['adjustment'] = target['priceAdjustment']
    if clear: doc.pop('manualPrices', None)
    doc['source'] = copy.deepcopy(doc.get('originalSource', doc['source']))
    doc.pop('modelOptions', None)
    doc, _ = prepare(apply_attributes(doc), service.scheduler.links.root(product['batch_id']))
    if not target['sortModelsDescending']:
        mapping = doc['target'].get('dimensionMap', {})
        names = [mapping.get(d['id']) or d.get('name') or d['id'] for d in doc['source'].get('dimensions', [])]
        model_names = [name for name in names if name in MODEL_NAMES]
        if len(model_names) == 1:
            doc['modelOptions'] = list(dict.fromkeys(r['specs'][model_names[0]] for r in doc['skuRows']))
    return doc, target


def check_version(service, public, change):
    if (type(change.get('revision')) is not int or type(change.get('generation')) is not int
            or change['revision'] != public['revision'] or change['generation'] != public['generation']
            or change.get('defaultsHash') != public['defaultsHash']):
        raise service.Error(409, '商品资料或通用设置已变化，请刷新预览')


def preview(service, payload):
    owner = service.owner(); results = []
    with service.scheduler.cloud_imports.lock, service.scheduler._lock:
        for change in requested_items(service, payload):
            try:
                with service.scheduler._connection() as c:
                    product, item, public = context(service, c, owner, change['productId'])
                if 'mode' in change:
                    check_version(service, public, change)
                    if not public['canEdit']: raise service.Error(409, public['reason'])
                    doc, target = change_document(service, product, public, change)
                    old = {r['id']:(index,r) for index,r in enumerate(product['document'].get('skuRows', []))}
                    attributes_changed = any(target.get(k) != public['current'].get(k) for k in ('listingBrand','listingManufacturer'))
                    public.update(proposed=target, changedFields=[k for k in target if target[k] != public['current'][k]],
                        affectedSkuCount=sum(attributes_changed or old.get(r['id']) != (index,r) for index,r in enumerate(doc.get('skuRows', []))))
                    from manual_prices import style_summary
                    public['proposedPrices'] = style_summary(doc)['styles']
                results.append(public)
            except (service.Error, ValueError) as exc:
                results.append({'productId':change['productId'], 'error':str(exc)})
    return {'items':results}


def execute(service, payload):
    s = service.scheduler; owner = service.owner()
    items = requested_items(service, payload)
    key, operation = payload.get('requestId'), payload.get('operation', 'save')
    if not isinstance(key, str) or not 1 <= len(key) <= 128 or operation not in ('save', 'publish', 'republish'):
        raise service.Error(400, '请刷新后重新提交设置')
    fingerprint = encode({'items':items, 'operation':operation})
    results = []
    with s.cloud_imports.lock, s._lock:
        if owner != service.owner(): raise service.Error(409, '账号已变化，请重新打开商品')
        with s._transaction() as c:
            prior = c.execute('SELECT body FROM listing_setting_requests WHERE owner=? AND request_id=?', (owner,key)).fetchone()
            if prior and prior[0] != fingerprint: raise service.Error(409, '本次操作内容已变化，请重新预览')
            c.execute('INSERT OR IGNORE INTO listing_setting_requests VALUES(?,?,?)', (owner,key,fingerprint))
        for change in items:
            pid = change['productId']
            with s._transaction() as c:
                previous = c.execute('SELECT response FROM listing_setting_results WHERE owner=? AND request_id=? AND product_id=?', (owner,key,pid)).fetchone()
                if previous:
                    results.append(json.loads(previous[0])); continue
                c.execute('SAVEPOINT settings_item')
                try:
                    s.media.guard()
                    product, item, public = context(service, c, owner, pid)
                    check_version(service, public, change)
                    if not public['canEdit']: raise service.Error(409, public['reason'])
                    doc, target = change_document(service, product, public, change)
                    changed = doc != product['document']
                    revision = product['revision'] + int(changed)
                    state = 'confirmed' if operation != 'save' else product['state']
                    if operation != 'save': doc, _ = prepare(apply_attributes(doc), s.links.root(product['batch_id']))
                    snapshot = digest(doc) if state != 'draft' else ''
                    c.execute('UPDATE link_products SET document=?,revision=?,snapshot_hash=?,state=? WHERE id=?',
                              (encode(doc),revision,snapshot,state,pid))
                    updated = dict(product, document=doc, revision=revision, state=state, snapshot_hash=snapshot)
                    generation = item['generation']
                    if operation != 'save':
                        if operation == 'republish' or product['state'] in ('failed','cancelled'):
                            generation += 1
                            c.execute('UPDATE transfer_items SET generation=? WHERE id=?', (generation,item['id']))
                        c.execute("UPDATE link_products SET run_id=NULL,message='' WHERE id=?", (pid,))
                        if s.media.missing(updated):
                            s.media.request_restore(updated, owner, connection=c)
                            status = 'restoring'
                        else:
                            s.links.enqueue_in_transaction(c, updated); status = 'queued'
                    else:
                        status = 'saved' if changed else 'skipped'
                    s._log(c, '已修改上架设置' if operation == 'save' else '已确认设置并安排上架', scope=product['batch_id'],
                        data={'productId':pid,'operation':operation,'mode':change['mode'],'before':public['current'],
                              'after':target,'generation':generation,'previousRevision':product['revision'], 'revision':revision,
                              'previousManualPrices':product['document'].get('manualPrices',{}), 'manualPrices':doc.get('manualPrices',{})})
                    result = {'productId':pid,'itemId':item['id'],'status':status,'revision':revision,'generation':generation}
                    c.execute('RELEASE settings_item')
                except (service.Error, ValueError) as exc:
                    c.execute('ROLLBACK TO settings_item'); c.execute('RELEASE settings_item')
                    result = {'productId':pid,'status':'failed','error':str(exc)}
                c.execute('INSERT INTO listing_setting_results VALUES(?,?,?,?)', (owner,key,pid,encode(result)))
                results.append(result)
    if operation != 'save':
        s.media.kick(); s.advance_queue()
    return {'items':results}


def manual_publish(service, product_ids, payload=None, operation='publish'):
    """Legacy manual HTTP paths must not bypass a settings difference."""
    payload = payload or {}
    if 'settingsReview' in payload:
        review = payload['settingsReview']
        if not isinstance(review, dict) or [i['productId'] for i in requested_items(service, review)] != product_ids:
            raise service.Error(400, '请重新选择商品并预览设置')
        return execute(service, {**review,'operation':operation})
    with service.scheduler.cloud_imports.lock, service.scheduler._lock:
        view = preview(service, {'productIds':product_ids})
        if any(i.get('differences') for i in view['items']):
            raise service.Error(409, '商品设置与当前通用设置不同，请先对比上架设置')
        if any(i.get('error') for i in view['items']):
            raise service.Error(409, '商品已变化，请刷新记录')
        changes = [{k:i[k] for k in ('productId','revision','generation','defaultsHash')} | {'mode':'keep'} for i in view['items']]
        return execute(service, {'items':changes,'requestId':payload.get('requestId') or uuid.uuid4().hex,'operation':operation})


def manual_items(service, ids, payload=None, operation='publish'):
    """Keep an existing waiting signal intact; review settings only before new runs."""
    payload = payload or {}
    if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(not isinstance(i, str) for i in ids):
        raise service.Error(400, '请选择要上架的商品')
    with service.scheduler.cloud_imports.lock, service.scheduler._lock:
        owner = service.owner(); products = []; repeats = []
        for iid in dict.fromkeys(ids):
            with service.scheduler._connection() as c:
                item = c.execute('SELECT * FROM transfer_items WHERE id=? AND owner=? AND deleted=0', (iid, owner)).fetchone()
            if not item or not item['product_id'] or item['status'] == 'duplicate':
                raise service.Error(409, '商品资料尚未准备完成')
            product = service.product(item['product_id'], owner)
            if operation == 'republish' and 'settingsReview' not in payload and payload.get('generation') != item['generation']:
                raise service.Error(409, '商品轮次已变化，请刷新记录')
            if product['state'] == 'queued' and operation == 'publish':
                repeats.append(iid)
            else:
                products.append(product['id'])
        result = manual_publish(service, products, payload, operation) if products else {'items':[]}
        if repeats: result['items'].extend(service.start_items(repeats)['items'])
        result.update(accepted=True, message='已处理上架请求，请查看每条结果')
        return result
