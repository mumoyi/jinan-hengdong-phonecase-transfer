import copy
from pathlib import Path
import tempfile
import unittest

import test_desktop as fixtures
from phonecase import prepare
from main import Scheduler


class DetailFallbackTests(unittest.TestCase):
    def setUp(self):
        self.h = fixtures.DesktopTests(); self.h.setUp(); self.s = self.h.s
        self.s.media.kick = lambda: None

    def tearDown(self):
        self.h.tearDown()

    def collect(self):
        self.h.submit(confirm=True)
        item = self.h.collect()
        return self.s.links.get(item['product_id'])

    def images(self, p):
        return prepare(p['document'], self.s.links.root(p['batch_id']))[0]['resolved']['images']

    def test_missing_details_copy_each_main_without_extra_downloads(self):
        self.h.result['main'].append({'index':3,'image_url':'/open/v1/tasks/1/images/main/3'})
        before = copy.deepcopy(self.h.result)
        calls = []
        original = self.s.cloud_imports.request
        def request(path, *args, **kwargs):
            if kwargs.get('binary'): calls.append(path)
            return original(path, *args, **kwargs)
        self.s.cloud_imports.request = request
        p = self.collect(); images = self.images(p)
        self.assertEqual(len(calls),3)
        self.assertEqual(self.h.result,before)
        self.assertEqual(len(images['detail']),2)
        for main, detail in zip(images['main'],images['detail']):
            self.assertNotEqual(main,detail)
            self.assertEqual(Path(main).read_bytes(),Path(detail).read_bytes())
            self.assertEqual(Path(detail).parent.name,'详情图')
        details = [m for m in p['document']['materials'] if m['kind']=='detail']
        self.assertEqual([m['id'] for m in details],['detail:0','detail:3'])
        self.assertEqual([m['sourceUrl'] for m in details],calls[:2])
        self.s.transfer.publish([p['id']]); claim = self.s.claim('p4')
        worker = self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(worker['resolved']['images']['detail'],images['detail'])

    def test_existing_detail_is_kept_without_main_copies(self):
        url = '/open/v1/tasks/1/images/detail/5'
        self.h.result['detail'] = [{'index':5,'image_url':url}]
        p = self.collect(); details = [m for m in p['document']['materials'] if m['kind']=='detail']
        self.assertEqual(len(details),1)
        self.assertEqual(details[0]['sourceUrl'],url)
        self.assertTrue(details[0]['relativePath'].endswith('详情页_06.jpg'))

    def test_no_main_or_detail_stays_empty_without_sku_substitution(self):
        self.h.result['main'] = []
        p = self.collect(); images = self.images(p)
        self.assertEqual(images['detail'],[])
        self.assertEqual(len(images['sku']),1)

    def test_migration_cleanup_restore_and_restart_preserve_details(self):
        p = self.collect(); self.s.links.confirm(p['id'],p['revision'])
        before = self.s.links.get(p['id'])['document']['skuRows']
        with tempfile.TemporaryDirectory() as media, tempfile.TemporaryDirectory() as signals:
            self.s.media.directories({'mediaDirectory':media,'signalDirectory':signals,'requestId':'details-move'})
            self.s.media.run_one()
            p = self.s.links.get(p['id']); detail = Path(self.images(p)['detail'][0])
            self.assertTrue(detail.is_relative_to(Path(media)))
            self.assertTrue(detail.is_file())
            with self.s._transaction() as c:
                c.execute("UPDATE link_products SET state='cancelled' WHERE id=?",(p['id'],))
            self.s.media.enqueue('1','cleanup',{},'details-clean'); self.s.media.run_one()
            self.assertFalse(detail.exists())
            self.s.transfer.publish([p['id']]); self.s.media.run_one(); self.s.advance_queue()
            self.assertTrue(detail.is_file())
            self.assertEqual(len(self.h.creates),1)
            claim = self.s.claim('p4')
            worker = self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
            self.assertEqual(worker['resolved']['images']['detail'],[str(detail)])
            self.assertEqual([r['salePrice'] for r in worker['skuRows']],[r['salePrice'] for r in before])
            restarted = Scheduler(self.h.root)
            try:
                doc = restarted.links.get(p['id'])['document']
                self.assertEqual(doc['resolved']['images']['detail'],[str(detail)])
            finally:
                restarted.stop_dispatch()


if __name__ == '__main__':
    unittest.main()
