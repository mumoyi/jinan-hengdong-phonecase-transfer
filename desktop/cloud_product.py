"""Translate the flat Douyin collection result without a product-quality gate."""
import copy
import hashlib
import json
import re


def stable_id(prefix, value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return prefix + hashlib.sha256(raw.encode()).hexdigest()[:20]


def filename_text(value):
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', str(value or '')).strip().rstrip('. ')
    return text[:60] or '未命名'


def convert_result(result):
    """Keep the old versioned contract; adapt current prices.dims/rows otherwise.

    Empty prices, attributes and image associations are legitimate output values.
    The full flat response is retained for fields that have no target equivalent.
    """
    if isinstance(result.get('product'), dict):
        return copy.deepcopy(result['product'])
    attrs = copy.deepcopy(result.get('params') or [])
    product_id = next((str(p.get('value') or '').strip() for p in attrs
                       if p.get('name') == '商品ID' and p.get('value')), '')
    source_id = product_id or 'task-' + str(result.get('task_id', ''))
    prices = result.get('prices') or {}
    dimensions = []
    for index, name in enumerate(prices.get('dims') or []):
        name = str(name or '')
        # Disambiguate repeated column labels without making array position the
        # identity of ordinary, uniquely named dimensions.
        occurrence = sum(d['name'] == name for d in dimensions)
        dimensions.append({'id': stable_id('dim-', [name, occurrence]), 'name': name, 'values': {}})
    images = result.get('skus') or []
    variants, occurrences = [], {}
    for row in prices.get('rows') or []:
        values = [str(v) if v is not None else '' for v in (row.get('specs') or [])]
        specs = {}
        for index, dim in enumerate(dimensions):
            value = values[index] if index < len(values) else ''
            vid = stable_id('value-', value)
            dim['values'][vid] = value
            specs[dim['id']] = vid
        sid = stable_id('sku-', [source_id, specs])
        occurrences[sid] = occurrences.get(sid, 0) + 1
        if occurrences[sid] > 1:
            sid += '-' + str(occurrences[sid])
        # The exporter names SKU images after the first specification column.
        # Only an exact, unique name association is used. Ambiguity stays blank.
        matches = [img for img in images if values and values[0] and img.get('name') == values[0]]
        price = row.get('price')
        price = str(price).strip() if price is not None else ''
        if price.upper() in ('N/A', 'NA', '-', '--', '无'):
            price = ''
        variants.append({'id': sid, 'sourceSkuId': '', 'specs': specs,
                         'sourcePrice': price or None, 'priceBasis': 'unknown',
                         'sourceStock': row.get('stock', ''), 'available': True,
                         'imageIndex': matches[0]['index'] if len(matches) == 1 else None})
    return {'schemaVersion': 1, 'sourcePlatform': 'douyin', 'sourceProductId': source_id,
            'sourceUrl': result.get('source_url', ''), 'cloudTaskId': result.get('task_id'),
            'title': result.get('title') or '', 'attributes': attrs, 'dimensions': dimensions,
            'variants': variants, 'issues': [], 'rawResult': copy.deepcopy(result)}
