"""Derive complete color/model rectangles without changing frozen SKU data."""


def pricing_fields(rows):
    cells = {}
    skipped = []
    for row in rows:
        specs = row.get("specs") or {}
        colors = [specs[k] for k in ("颜色分类", "颜色") if k in specs]
        models = [specs[k] for k in ("适应机型", "适用机型", "机型", "型号") if k in specs]
        if len(specs) != 2 or len(colors) != 1 or len(models) != 1 or not all(
                isinstance(v, str) and v.strip() for v in colors + models):
            skipped.append({"skuId": row.get("id"), "reason": "规格不是明确的颜色和机型两维组合"})
            continue
        cells.setdefault((colors[0], models[0]), []).append(row)

    if skipped:
        # An extra or unknown dimension may share the same visible selectors.
        return {"priceGroups": [], "priceGroupSkippedRows": [
            {"skuId": r.get("id"), "reason": "商品包含不明确的颜色和机型组合，请按原SKU处理"} for r in rows]}

    by_color = {}
    for (color, model), variants in cells.items():
        first = variants[0]
        price, stock = first.get("salePrice"), first.get("stock")
        if any((r.get("salePrice"), r.get("stock")) != (price, stock) for r in variants):
            skipped.extend({"skuId": r.get("id"), "reason": "同一颜色和机型存在不同售价或库存"} for r in variants)
            continue
        bucket = by_color.setdefault((color, price, stock), {})
        bucket[model] = [r.get("id") for r in variants]

    merged = {}
    for (color, price, stock), models in by_color.items():
        # Merge only identical model sets, never the union of different sets.
        key = (price, stock, frozenset(models))
        group = merged.setdefault(key, {"colors": [], "models": list(models),
                                      "salePrice": price, "stock": stock, "skuIds": []})
        group["colors"].append(color)
        group["skuIds"].extend(sku_id for ids in models.values() for sku_id in ids)
    return {"priceGroups": list(merged.values()), "priceGroupSkippedRows": skipped}


def with_price_groups(document):
    from manual_prices import style_summary
    return {**document, **pricing_fields(document.get("skuRows", [])), "priceSummary":style_summary(document)}
