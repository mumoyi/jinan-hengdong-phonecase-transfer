import copy
import sys
import unittest
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from price_groups import pricing_fields, with_price_groups


def row(color, model, price='128.00', stock=888, suffix=''):
    return {'id': color + model + suffix, 'specs': {'颜色分类': color, '适应机型': model},
            'salePrice': price, 'stock': stock}


class PricingTests(unittest.TestCase):
    def check_coverage(self, rows):
        fields = pricing_fields(rows)
        by_id = {r['id']: r for r in rows}
        seen = []
        for group in fields['priceGroups']:
            actual = set()
            for sku_id in group['skuIds']:
                r = by_id[sku_id]
                self.assertEqual((r['salePrice'], r['stock']), (group['salePrice'], group['stock']))
                actual.add((r['specs']['颜色分类'], r['specs']['适应机型']))
                seen.append(sku_id)
            self.assertEqual(actual, set(product(group['colors'], group['models'])))
        seen.extend(r['skuId'] for r in fields['priceGroupSkippedRows'])
        self.assertCountEqual(seen, by_id)
        self.assertEqual(fields, pricing_fields(rows))
        return fields

    def test_all_equal_119(self):
        rows = [row(str(c), str(m)) for c in range(7) for m in range(17)]
        groups = self.check_coverage(rows)['priceGroups']
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]['skuIds']), 119)

    def test_mixed_price_stock_and_holes(self):
        for rows, count in [
            ([row('黑', '13'), row('白', '14')], 2),
            ([row('黑', '13'), row('黑', '14'), row('白', '13')], 2),
            ([row('黑', '13', '20.00'), row('白', '14', '20.00'),
              row('黑', '14', '30.00'), row('白', '13', '30.00')], 4),
            ([row('黑', '13'), row('白', '13', stock=2)], 2),
            ([row('黑', '13', None), row('白', '13', None)], 1),
            ([row('黑', '13', '-1.00'), row('白', '13', '0.00')], 2),
        ]:
            with self.subTest(rows=rows):
                self.assertEqual(len(self.check_coverage(rows)['priceGroups']), count)

    def test_duplicate_and_conflicting_cells(self):
        rows = [row('黑', '13'), row('黑', '13', suffix='duplicate')]
        self.assertEqual(len(self.check_coverage(rows)['priceGroups']), 1)
        rows[1]['salePrice'] = '99.00'
        rows.append(row('白', '13'))
        result = self.check_coverage(rows)
        self.assertEqual(result['priceGroups'][0]['colors'], ['白'])
        self.assertEqual(len(result['priceGroupSkippedRows']), 2)

    def test_unknown_dimension_does_not_select_extra_rows(self):
        rows = [row('黑', '13'), row('白', '13')]
        rows[0]['specs']['套餐'] = '单件'
        result = pricing_fields(rows)
        self.assertEqual(result['priceGroups'], [])
        self.assertEqual(len(result['priceGroupSkippedRows']), 2)

    def test_aliases_empty_and_nonmutating(self):
        doc = {'skuRows': [row('黑', '13')]}
        original = copy.deepcopy(doc)
        self.assertTrue(with_price_groups(doc)['priceGroups'])
        self.assertEqual(doc, original)
        self.assertEqual(pricing_fields([])['priceGroups'], [])
        doc['skuRows'][0]['specs'] = {'颜色': '黑', '机型': '13'}
        self.assertEqual(with_price_groups(doc)['priceGroups'][0]['models'], ['13'])
        doc['skuRows'][0]['specs']['机型'] = ''
        self.assertEqual(with_price_groups(doc)['priceGroups'], [])


if __name__ == '__main__':
    unittest.main()
