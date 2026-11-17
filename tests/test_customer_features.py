import copy
import io
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
import zipfile
import test_desktop as fixtures

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'desktop'))
from main import Scheduler, APIError
from phonecase import digest
from excel_links import parse_excel
from media_store import file_hash


class CustomerFeatures(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s
        self.s.media.kick=lambda:None

    def tearDown(self):self.h.tearDown()

    def product(self,confirm=True,key='one',url='https://v.douyin.com/a/'):
        self.h.submit(confirm=confirm,key=key,url=url)
        item=self.h.collect()
        return item,self.s.links.get(item['product_id'])

    def terminal(self,product,state='failed'):
        with self.s._transaction() as c:c.execute('UPDATE link_products SET state=? WHERE id=?',(state,product['id']))

    def clean(self):
        self.s.media.enqueue(self.s.transfer.owner(),'cleanup',{},'clean-'+str(time.time_ns()))
        self.s.media.run_one()

    def test_brand_freeze_mapping_reset_and_accounts(self):
        self.s.transfer.save_defaults({'listingBrand':'测试上架品牌'})
        item,p=self.product()
        self.assertEqual(p['document']['categoryAttributes']['品牌'],'测试上架品牌')
        self.s.transfer.save_defaults({'listingBrand':'后来品牌'})
        changed=copy.deepcopy(p['document']);changed.pop('listingBrand');changed.pop('auxiliaryMaterials')
        p=self.s.links.save(p['id'],p['revision'],changed)
        self.assertEqual(p['document']['listingBrand'],'测试上架品牌')
        self.assertTrue(p['document']['auxiliaryMaterials'])
        self.s.links.confirm(p['id'],p['revision'])
        self.assertEqual(self.s.links.get(p['id'])['document']['categoryAttributes']['品牌'],'测试上架品牌')
        self.s.transfer.brands('测试上架品牌');self.s.transfer.brands('测试上架品牌')
        self.assertEqual(self.s.transfer.brands()['brands'],['测试上架品牌'])
        self.s.transfer.brands('测试上架品牌',True)
        self.assertEqual(self.s.transfer.defaults('1')['listingBrand'],'后来品牌')
        self.h.login('other');self.assertEqual(self.s.transfer.brands()['brands'],[])
        self.assertEqual(self.s.transfer.defaults('other')['listingBrand'],'')
        self.h.login('1')
        latest=self.s.transfer.state()['items'][0]
        self.s.transfer.reset(item['id'],{'mode':'recollect','generation':latest['generation'],'runId':latest['resetRunId'],'requestId':'recollect'})
        self.h.collect();p2=self.s.links.get(self.s.transfer.state()['items'][0]['product_id'])
        self.assertEqual(p2['document']['categoryAttributes']['品牌'],'后来品牌')

    def test_empty_brand_uses_source(self):
        _,p=self.product();self.assertEqual(p['document']['categoryAttributes']['品牌'],'测试品牌')

    def migrate(self,target=None,signal=None,key='move'):
        return self.s.media.directories({'mediaDirectory':str(target or (self.h.root.parent/(self.h.root.name+'-media'))),
            'signalDirectory':str(signal or (self.h.root.parent/(self.h.root.name+'-signals'))),'requestId':key})

    def test_migrate_all_media_paths_snapshot_and_signal(self):
        import tempfile
        _,p=self.product();self.s.links.confirm(p['id'],p['revision'])
        before=self.s.links.get(p['id'])['document'];oldroot=self.s.links.root(p['batch_id'])
        with tempfile.TemporaryDirectory() as target,tempfile.TemporaryDirectory() as signal:
            unknown=oldroot/'customer.txt';unknown.write_text('keep')
            result=self.migrate(Path(target),Path(signal));self.s.media.run_one()
            after=self.s.links.get(p['id'])
            self.assertEqual(after['snapshot_hash'],digest(after['document']))
            self.assertEqual(after['document']['skuRows'][0]['salePrice'],before['skuRows'][0]['salePrice'])
            self.assertTrue(Path(after['document']['skuRows'][0]['imagePath']).is_file())
            self.assertTrue(unknown.exists());self.assertFalse(Path(before['skuRows'][0]['imagePath']).exists())
            root=self.s.links.root(p['batch_id']);self.assertTrue((Path(after['document']['materialDir'])/'1比1主图/主图 (1).jpg').is_file())
            replay=self.migrate(Path(target),Path(signal));self.assertEqual(replay['jobId'],result['jobId'])
            restarted=Scheduler(self.h.root);self.assertEqual(restarted.links.root(p['batch_id']),root);restarted.stop_dispatch()
            self.s.transfer.publish([p['id']]);self.assertEqual(len(list(Path(signal).glob('*.signal'))),1)
            self.assertEqual(len(list((self.s.signals_dir/'p4').glob('*.signal'))),0)
            with self.assertRaises(APIError):self.migrate(Path(target),Path(signal),'active-denied')
            current=self.s.transfer.state()['items'][0]
            self.s.transfer.cancel(current['id'],current['cancelRunId'])
            self.assertEqual(list(Path(signal).glob('*.signal')),[])
            unrelated=Path(signal)/'customer.signal';unrelated.write_text('keep')
            self.s.transfer.publish([p['id']]);self.s.transfer.remove([current['id']])
            self.assertEqual(list(Path(signal).glob('*.signal')),[unrelated])

    def test_migration_locked_old_file_cleanup_and_other_accounts(self):
        import tempfile
        _,p=self.product();old=Path(p['document']['skuRows'][0]['imagePath'])
        unlink=Path.unlink
        def locked(path,*args,**kwargs):
            if path==old:raise PermissionError('file in use')
            return unlink(path,*args,**kwargs)
        with tempfile.TemporaryDirectory() as target,tempfile.TemporaryDirectory() as signal:
            self.migrate(Path(target),Path(signal))
            with patch.object(Path,'unlink',locked):self.s.media.run_one()
            self.assertEqual(self.s.media.config()['mediaDirectory'],target)
            self.assertTrue(old.exists())
            self.assertTrue(self.s.media.public('1')['jobs'][0]['result']['pendingOldFiles'])
            self.h.login('other');self.clean();self.assertTrue(old.exists())
            self.h.login('1');self.clean();self.assertFalse(old.exists())
            self.assertEqual(self.s.media.public('1')['jobs'][-1]['result']['pendingOldFiles'],[])

    def test_cleanup_locked_images_does_not_claim_cleared(self):
        _,p=self.product();self.terminal(p)
        with patch.object(Path,'unlink',side_effect=PermissionError('file in use')):self.clean()
        self.assertEqual(self.s.media.state(p['id'])['state'],'available')
        self.assertFalse(self.s.media.missing(p))

    def test_old_database_bootstrap_registers_cached_and_product_files(self):
        _,p=self.product()
        with self.s._transaction() as c:
            c.execute('DELETE FROM media_roots');c.execute('DELETE FROM media_files')
        restart=Scheduler(self.h.root)
        with restart._connection() as c:
            self.assertGreater(c.execute("SELECT COUNT(*) FROM media_files WHERE kind='cache'").fetchone()[0],0)
            self.assertGreater(c.execute('SELECT COUNT(*) FROM media_files WHERE product=?',(p['id'],)).fetchone()[0],0)
        restart.stop_dispatch()

    def test_restore_resume_and_active_run_protection(self):
        _,p=self.product(confirm=False);self.terminal(p)
        Path(p['document']['skuRows'][0]['imagePath']).unlink()
        with self.assertRaises(APIError):self.s.transfer.publish([p['id']])
        item=self.s.transfer.state()['items'][0]
        self.s.transfer.cancel(item['id'],item['cancelRunId'])
        self.s.transfer.publish([p['id']])
        restart=Scheduler(self.h.root);restart.cloud_imports.request=self.s.cloud_imports.request
        restart.media.run_one();restart.advance_queue();restart.media.run_one()
        with restart._connection() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM runs').fetchone()[0],2)
        restart.stop_dispatch()

    def test_migration_failure_preserves_original_and_restart_resume(self):
        import tempfile
        _,p=self.product();old=self.s.media.config()
        with tempfile.TemporaryDirectory() as target,tempfile.TemporaryDirectory() as signal:
            job=self.migrate(Path(target),Path(signal))
            with patch('media_store.shutil.copyfile',side_effect=OSError('disk full')):self.s.media.run_one()
            self.assertEqual(self.s.media.config(),old)
            self.assertTrue(Path(p['document']['skuRows'][0]['imagePath']).exists())
            self.s.media.update_job(job['jobId'],status='running')
            restart=Scheduler(self.h.root);restart.cloud_imports.request=self.s.cloud_imports.request
            restart.media.run_one();self.assertEqual(restart.media.config()['mediaDirectory'],target);restart.stop_dispatch()

    def test_cleanup_skip_protected_and_restore_frozen_prices_once(self):
        item,p=self.product()
        self.assertEqual(self.s.media.cleanup_preview('1')['products'],0)
        self.s.links.confirm(p['id'],p['revision']);self.terminal(p)
        before=self.s.links.get(p['id'])['document'];self.clean()
        self.assertTrue(self.s.media.missing(self.s.links.get(p['id'])))
        self.assertEqual(self.s.media.state(p['id'])['state'],'cleared')
        self.s.transfer.save_defaults({'priceAdjustment':'999','stock':999,'listingBrand':'新品牌'})
        latest=self.s.transfer.state()['items'][0]
        payload={'mode':'republish','generation':latest['generation'],'runId':latest['resetRunId'],'requestId':'restore-reset'}
        first=self.s.transfer.reset(item['id'],payload);self.assertEqual(first,self.s.transfer.reset(item['id'],payload))
        entered=threading.Event();release=threading.Event()
        def downloading():
            with self.s.cloud_imports.lock:entered.set();release.wait(4)
        thread=threading.Thread(target=downloading);thread.start();self.assertTrue(entered.wait(2))
        try:
            start=time.monotonic();self.assertEqual(first,self.s.transfer.reset(item['id'],payload))
            self.assertLess(time.monotonic()-start,1)
        finally:release.set();thread.join()
        self.assertEqual(self.h.count('runs'),0)
        self.s.media.run_one();self.s.advance_queue()
        self.assertEqual(self.h.count('runs'),1)
        self.s.media.run_one();self.assertEqual(self.h.count('runs'),1)
        after=self.s.links.get(p['id'])['document']
        self.assertEqual([r['salePrice'] for r in after['skuRows']],[r['salePrice'] for r in before['skuRows']])
        self.assertEqual(after['target']['stock'],before['target']['stock'])
        self.assertEqual(after['categoryAttributes'],before['categoryAttributes'])
        self.assertFalse(self.s.media.missing(self.s.links.get(p['id'])))
        self.assertEqual(len(self.h.creates),1)

    def test_cleanup_owner_unknown_file_and_missing_sources(self):
        _,p=self.product();self.terminal(p)
        unknown=Path(p['document']['materialDir'])/'my-photo.jpg';unknown.write_bytes(b'user')
        self.h.login('other');self.assertEqual(self.s.media.cleanup_preview('other')['files'],0)
        self.h.login('1')
        with self.s._transaction() as c:
            d=json.loads(c.execute('SELECT document FROM link_products WHERE id=?',(p['id'],)).fetchone()[0])
            for m in d['materials']:m.pop('sourceUrl',None)
            c.execute('UPDATE link_products SET document=? WHERE id=?',(json.dumps(d),p['id']))
        self.assertEqual(self.s.media.cleanup_preview('1')['products'],0)
        self.clean();self.assertTrue(unknown.exists());self.assertTrue(Path(p['document']['skuRows'][0]['imagePath']).exists())

    def test_restore_failure_does_not_recollect_or_queue(self):
        _,p=self.product();self.s.links.confirm(p['id'],p['revision']);self.terminal(p);self.clean()
        self.s.transfer.publish([p['id']])
        self.s.cloud_imports.request=lambda *a,**k:(_ for _ in ()).throw(ValueError('原图片已失效，请重新采集'))
        self.s.media.run_one()
        self.assertEqual(self.s.media.state(p['id'])['state'],'restore_failed')
        self.assertEqual(self.h.count('runs'),0);self.assertEqual(len(self.h.creates),1)

    def test_cleanup_background_does_not_block_heartbeat(self):
        item,p=self.product(confirm=False)
        claim=self.s.claim('p4')
        entered=threading.Event();release=threading.Event()
        self.s.media.enqueue('1','cleanup',{},'slow-clean')
        def slow(*args):entered.set();release.wait(5);return {'bytes':0}
        with patch.object(self.s.media,'cleanup',side_effect=slow):
            thread=threading.Thread(target=self.s.media.run_one);thread.start()
            self.assertTrue(entered.wait(2));start=time.monotonic()
            self.assertTrue(self.s.heartbeat(claim['runId'],claim['runToken'],{})['accepted'])
            self.assertLess(time.monotonic()-start,1)
            release.set();thread.join(5);self.assertFalse(thread.is_alive())

    def test_cleanup_respects_pending_verification(self):
        _,p=self.product();self.terminal(p,'pending_verification')
        self.assertEqual(self.s.media.cleanup_preview('1')['products'],0)


class ExcelImportTests(unittest.TestCase):
    def workbook(self):
        from openpyxl import Workbook
        w=Workbook();s=w.active;s.title='链接'
        s['A1']='分享 https://v.douyin.com/a/?x=1&b=2#f，https://v.douyin.com/b/\nhttps://v.douyin.com/c/'
        s['C1']='https://v.douyin.com/a/?x=1&b=2#f'
        s['A2']='点击查看';s['A2'].hyperlink='https://v.douyin.com/d/'
        s['B2']='=HYPERLINK("https://v.douyin.com/e/","链接")'
        s['C2']='https://unsupported.example/x';s.merge_cells('A3:B3');s['A3']='https://v.douyin.com/f/'
        hidden=w.create_sheet('隐藏');hidden.sheet_state='hidden';hidden['A1']='https://v.douyin.com/hidden/'
        s.row_dimensions[2].hidden=True;s.column_dimensions['C'].hidden=True
        output=io.BytesIO();w.save(output);return output.getvalue()

    def test_xlsx_all_shapes_formulas_hyperlinks_order_hidden(self):
        raw=self.workbook();r=parse_excel('book.xlsx',raw)
        self.assertEqual(r['count'],6);self.assertEqual(r['duplicates'],1);self.assertEqual(len(r['unsupported']),1)
        self.assertEqual(r['entries'][3]['cell'],'A2');self.assertTrue(r['links'][0].endswith('?x=1&b=2#f'))
        self.assertEqual(parse_excel('book.xlsx',raw,['隐藏'])['links'],['https://v.douyin.com/hidden/'])

    def test_xls_literal_hyperlink_and_rows(self):
        import xlwt
        w=xlwt.Workbook();s=w.add_sheet('来源');s.write(0,0,'https://v.douyin.com/a/|https://v.douyin.com/b/')
        s.write(1,1,xlwt.Formula('HYPERLINK("https://v.douyin.com/c/";"打开")'))
        buf=io.BytesIO();w.save(buf)
        self.assertEqual(parse_excel('book.xls',buf.getvalue())['count'],3)
        with patch('excel_links.MAX_CELLS',1),self.assertRaisesRegex(ValueError,'20万'):
            parse_excel('book.xls',buf.getvalue())

    def test_limits_corruption_and_selection(self):
        raw=self.workbook()
        with patch('excel_links.MAX_CELLS',2),self.assertRaisesRegex(ValueError,'20万'):parse_excel('a.xlsx',raw)
        with patch('excel_links.MAX_CELLS',2):self.assertEqual(len(parse_excel('a.xlsx',raw,[])['sheets']),2)
        with self.assertRaises(ValueError):parse_excel('a.xlsx',b'broken')
        with self.assertRaises(ValueError):parse_excel('a.xlsx',raw,['不存在'])
        with patch('excel_links.MAX_FILE',10),self.assertRaisesRegex(ValueError,'20 MB'):parse_excel('a.xlsx',raw)

    def test_excel_jobs_account_isolation(self):
        import base64
        from excel_jobs import ExcelJobs
        jobs=ExcelJobs(APIError)
        key=jobs.submit('one',{'filename':'a.xlsx','data':base64.b64encode(self.workbook()).decode()})['jobId']
        with self.assertRaises(APIError):jobs.get('two',key)
        jobs.executor.shutdown(wait=True)
        self.assertEqual(jobs.get('one',key)['count'],6)


if __name__=='__main__':unittest.main()
