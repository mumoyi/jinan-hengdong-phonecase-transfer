"""Fixed Douyin phone-case attributes and server-owned source mappings."""
import copy
import re


RULE_VERSION = "phonecase-14-v1"
# Names, controls and required markers follow the supplied Douyin form.
# Options are deliberately not inferred from the one selected value in a screenshot.
_FIELDS = (
    ("品牌", "select", True), ("工艺", "select", True), ("功能", "multi_select", True),
    ("型号", "text", True), ("产地", "select", False), ("款式", "select", False),
    ("图案", "select", False), ("材质", "multi_select", False), ("风格", "text", False),
    ("质地", "text", False), ("镜头防护设计", "select", True), ("生产厂家", "text", True),
    ("产品名称", "text", False), ("流行元素", "text", False),
)
ATTRIBUTE_NAMES = tuple(name for name, _, _ in _FIELDS)

# Only explicit semantic aliases; no title inference, fuzzy matching, or
# "适用机型 -> 型号" / "材质 -> 质地" cross-field copying.
NAME_ALIASES = {
    "douyin": {},
    "tmall": {"品牌名称": "品牌", "商品材质": "材质", "原产地": "产地", "制造商": "生产厂家", "商品名称": "产品名称",
              "工艺技术": "工艺", "保护套质地": "材质", "生产企业": "生产厂家"},
}
# Extend by platform and target field only after checking the target options.
VALUE_ALIASES = {"douyin": {}, "tmall": {"产地": {"中国内地": "中国大陆"}}}


def fixed_fields():
    return [{"id": name, "label": name, "control": control, "required": False,
             "options": [], "optionsFromPage": control in ("select", "multi_select")}
            for name, control, required in _FIELDS]


def fixed_template(template):
    result = {key: copy.deepcopy(template[key]) for key in
              ("categoryId", "categoryName", "shopId", "shopName", "capturedAt", "salesDimensions") if key in template}
    result["categoryName"] = result.get("categoryName") or "手机壳"
    result["fields"] = fixed_fields()
    result["attributeRuleVersion"] = RULE_VERSION
    return result


def _value(raw, multi):
    if raw is None:
        return [] if multi else None
    if multi:
        parts = raw if isinstance(raw, list) else re.split(r"[,，、;；]", raw) if isinstance(raw, str) else []
        return list(dict.fromkeys(v.strip() for v in parts if isinstance(v, str) and v.strip()))
    if not isinstance(raw, str):
        return None
    return raw.strip() or None


def map_attributes(source):
    platform = source.get("sourcePlatform", "")
    aliases = NAME_ALIASES.get(platform, {})
    rows = source.get("attributes", [])
    values, matches = {}, {}
    for name, control, _ in _FIELDS:
        multi = control == "multi_select"
        exact, mapped = [], []
        for row in rows:
            source_name = str(row.get("name", "")).strip()
            if source_name != name and aliases.get(source_name) != name:
                continue
            value = _value(row.get("value"), multi)
            if value is None or value == []:
                continue
            value_aliases = VALUE_ALIASES.get(platform, {}).get(name, {})
            value = [value_aliases.get(v, v) for v in value] if multi else value_aliases.get(value, value)
            (exact if source_name == name else mapped).append((source_name, value))
        candidates = exact or mapped
        value = [] if multi else None
        status = "unmatched"
        if candidates:
            first = candidates[0][1]
            equal = lambda other: set(other) == set(first) if multi else other == first
            if all(equal(v) for _, v in candidates):
                value = first
                status = "same_name" if exact else "mapped"
            else:
                status = "conflict"
        values[name] = value
        matches[name] = {"status": status, "sourceNames": list(dict.fromkeys(n for n, _ in candidates))}
    return values, matches


def apply_attributes(document):
    doc = copy.deepcopy(document)
    # The stored original is supplied by the server, not an editable mapping body.
    source = doc.get("originalSource", doc.get("source", {}))
    values, matches = map_attributes(source)
    if doc.get('listingBrand'):
        values['品牌'] = doc['listingBrand']
        matches['品牌'] = {'status':'listing_setting','sourceNames':[]}
    if doc.get('listingManufacturer'):
        values['生产厂家'] = doc['listingManufacturer']
        matches['生产厂家'] = {'status':'listing_setting','sourceNames':[]}
    doc["template"] = fixed_template(doc.get("template") or {})
    doc.setdefault("target", {})["attributes"] = copy.deepcopy(values)
    doc["categoryAttributes"] = values
    doc["attributeMatches"] = matches
    doc["attributeRuleVersion"] = RULE_VERSION
    doc.pop("resolved", None)
    return doc
