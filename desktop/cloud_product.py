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


def convert_result(result, excluded_keywords=()):
    """Keep the old versioned contract; adapt current prices.dims/rows otherwise.

    Empty prices, attributes and image associations are legitimate output values.
    The full flat response is retained for fields that have no target equivalent.
    """
    if isinstance(result.get('product'), dict):
        return copy.deepcopy(result['product'])
    if result.get('platform') in ('tmall', 'taobao'):
        return convert_tmall(result, excluded_keywords)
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


def convert_tmall(result, excluded_keywords):
    structured = result.get('structured_specs')
    if not isinstance(structured, dict) or structured.get('version') != 1:
        raise ValueError('该淘宝／天猫记录缺少完整规格，请更新采集端后重新采集')
    props = structured.get('properties') or []
    dimensions = [{'id': stable_id('dim-', [name, 0]), 'name': name, 'values': {}}
                  for name in ('颜色分类', '适应机型')]
    def options(name):
        found = {}
        for prop in props:
            if prop.get('name') != name:
                continue
            for value in prop.get('values') or []:
                if isinstance(value, str) and value.strip():
                    found.setdefault(value, set()).update(prop.get('valueIds', {}).get(value, []))
        return found
    colors, models = options('颜色分类'), options('适用手机型号')
    source_id = next((str(p['value']) for p in result.get('params', []) if p.get('name') == '商品ID'), '')
    source_id = source_id or 'task-' + str(result.get('task_id', ''))
    images = {img['index'] for img in result.get('skus', []) if img.get('image_url')}
    candidates = [i for i in structured.get('skuImages', []) if i.get('index') in images]
    attrs = copy.deepcopy(result.get('params') or [])
    # Prefer lossless lists for multi-valued common attributes as well.
    for name in ('材质', '商品材质', '保护套质地', '功能'):
        values = list(options(name))
        if values:
            attrs = [a for a in attrs if a.get('name') != name] + [{'name': name, 'value': values}]
    variants, excluded = [], []
    for color, ids in colors.items():
        if any(word.casefold() in color.casefold() for word in excluded_keywords):
            excluded.append({'name': color, 'reason': '命中排除关键词'})
            continue
        matches = [i for i in candidates if ids.intersection(i.get('propertyIds') or [])]
        if not matches:
            matches = [i for i in candidates if i.get('name') == color]
        if len(matches) != 1:
            excluded.append({'name': color, 'reason': '没有对应 SKU 图片' if not matches else '图片对应不明确'})
            continue
        for model in models:
            specs = {}
            for dim, value in zip(dimensions, (color, model)):
                vid = stable_id('value-', value)
                dim['values'][vid] = value
                specs[dim['id']] = vid
            variants.append({'id': stable_id('sku-', ['tmall', source_id, specs]), 'sourceSkuId': '',
                             'specs': specs, 'sourcePrice': None, 'priceBasis': 'unknown',
                             'sourceStock': '', 'available': True, 'imageIndex': matches[0]['index']})
    if not variants:
        raise ValueError('未获得可上架的有图款式和机型，请检查排除关键词及采集资料后重新采集')
    for dim in dimensions:
        dim['valueOrder'] = list(dim['values'])
    return {'schemaVersion': 1, 'sourcePlatform': 'tmall', 'sourceProductId': source_id,
            'sourceUrl': result.get('source_url', ''), 'cloudTaskId': result.get('task_id'),
            'title': result.get('title') or '', 'attributes': attrs, 'dimensions': dimensions,
            'variants': variants, 'excludedStyles': excluded, 'issues': [], 'rawResult': copy.deepcopy(result)}
