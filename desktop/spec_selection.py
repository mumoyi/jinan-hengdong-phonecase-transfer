"""Versioned selection of collected Tmall styles and models, without dispatch."""
import copy
import json

from manual_prices import read_product
from phonecase import MODEL_NAMES, digest, encode, model_order, prepare


def options(product, item, reason):
    doc = product['document']
    if doc.get('source', {}).get('sourcePlatform') != 'tmall':
        reason = '仅淘宝／天猫商品支持此规格调整'
    dims = copy.deepcopy(doc.get('originalSource', {}).get('dimensions', []))
    for dim in dims:
        order = dim.get('valueOrder', list(dim['values']))
        if doc.get('sortModelsDescending') and dim['name'] in MODEL_NAMES:
            ranks = {v:i for i,v in enumerate(model_order(dim['values'][k] for k in order))}
            order = sorted(order, key=lambda k:ranks[dim['values'][k]])
        dim['valueOrder'] = order
    selected = doc.get('selectedSpecValues', {d['id']:list(d['values']) for d in dims})
    return {'productId':product['id'], 'revision':product['revision'],
            'generation':item['generation'] if item else None,
            'canEdit':not reason, 'reason':reason.replace('价格', '规格'),
            'dimensions':copy.deepcopy(dims), 'selected':selected,
            'excludedStyles':doc.get('originalSource', {}).get('excludedStyles', [])}


def preview(service, pid):
    with service.scheduler._connection() as c:
        return options(*read_product(service, c, service.owner(), pid))


def save(service, pid, payload):
    s, owner = service.scheduler, service.owner()
    request_id = payload.get('requestId')
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        raise service.Error(400, '请刷新后保存规格')
    fingerprint = encode([pid, payload])
    with s.cloud_imports.lock, s._transaction() as c:
        if owner != service.owner():
            raise service.Error(409, '账号已变化，请重新打开商品')
        s.media.guard()
        previous = c.execute('SELECT body,response FROM spec_requests WHERE owner=? AND request_id=?', (owner,request_id)).fetchone()
        if previous:
            if previous['body'] != fingerprint:
                raise service.Error(409, '本次保存内容已变化，请重新预览')
            return json.loads(previous['response'])
        product, item, reason = read_product(service,c,owner,pid)
        public = options(product,item,reason)
        if not public['canEdit']:
            raise service.Error(409,public['reason'])
        if (type(payload.get('revision')) is not int or type(payload.get('generation')) is not int
                or payload['revision'] != product['revision'] or payload['generation'] != item['generation']):
            raise service.Error(409,'商品资料或任务已变化，请刷新预览')
        selected = payload.get('selected')
        dims = public['dimensions']
        if not isinstance(selected,dict) or set(selected) != {d['id'] for d in dims}:
            raise service.Error(400,'请选择保留的款式和机型')
        for d in dims:
            values = selected[d['id']]
            if (not isinstance(values,list) or not values or any(not isinstance(v,str) or v not in d['values'] for v in values)
                    or len(set(values)) != len(values)):
                raise service.Error(400,'每个规格至少保留一个选项，请刷新后重试')
        doc = copy.deepcopy(product['document'])
        doc['selectedSpecValues'] = selected
        doc,_ = prepare(doc,s.links.root(product['batch_id']))
        revision = product['revision'] + 1
        c.execute('UPDATE link_products SET document=?,revision=?,snapshot_hash=? WHERE id=?',
                  (encode(doc),revision,digest(doc) if product['state'] != 'draft' else '',pid))
        result = {'saved':True,'revision':revision,'skuCount':len(doc['skuRows'])}
        c.execute('INSERT INTO spec_requests VALUES(?,?,?,?)',(owner,request_id,fingerprint,encode(result)))
        s._log(c,'已调整淘宝／天猫规格',scope=product['batch_id'],
               data={'productId':pid,'previousSelection':public['selected'],'selection':selected,'revision':revision})
        return result
