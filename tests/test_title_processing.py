import copy
import io
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import test_desktop as fixtures
from cloud_imports import CloudError, CloudImports
from main import Scheduler
from phonecase import digest
from title_processing import processed_title, title_length


class TitleProcessingTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s
        self.s.media.kick=lambda:None
        self.original='适用苹果手机保护壳防摔轻薄透明外观简约款' * 4
        self.title='适用苹果手机透明防摔保护壳'
        self.calls=[];self.result={'title':self.title,'model_used':True,'truncated':False}
        transport=self.s.cloud_imports.request
        def request(path,payload=None,**kwargs):
            if path=='/open/v1/title/shorten':
                self.calls.append(payload)
                if isinstance(self.result,Exception):raise self.result
                return copy.deepcopy(self.result)
            return transport(path,payload,**kwargs)
        self.s.cloud_imports.request=request
        self.h.result['title']=self.original

    def tearDown(self):self.h.tearDown()

    def collect(self,confirm=True):
        self.h.submit(confirm=confirm);item=self.h.collect()
        return item,self.s.links.get(item['product_id'])

    def test_width_boundaries_and_untrusted_response(self):
        for text in ('中'*30,'a'*60,'Ａ'*30,'中'*20+'iPhone12345678901234'):
            self.assertEqual(title_length(text),60)
            self.assertEqual(processed_title('原始',{'title':text})['length'],60)
        for response in ({'title':'中'*30+'a','length':1},{'title':'a'*61},
                         {'title':'a\nb'},{'title':'a\rb'},{'title':''},{'title':'  '},
                         {'title':42},{},None,[]):
            with self.assertRaises(ValueError):processed_title('原始',response)

    def test_processed_title_file_detail_worker_and_frozen_hash(self):
        item,p=self.collect();d=p['document']
        self.assertEqual(self.calls,[{'title':self.original,'max_len':60}])
        self.assertEqual(d['title'],self.title)
        self.assertEqual(d['source']['title'],self.original)
        self.assertEqual(d['originalSource']['title'],self.original)
        self.assertEqual(d['titleProcessing']['originalTitle'],self.original)
        self.assertTrue(d['titleProcessing']['model_used'])
        self.assertEqual((Path(d['materialDir'])/'标题.txt').read_text(encoding='utf-8-sig'),self.title)
        self.s.transfer.publish([p['id']]);claim=self.s.claim('p4')
        worker=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(worker['title'],self.title)
        self.assertEqual(worker['skuRows'],d['skuRows'])
        frozen=self.s.links.get(p['id'])
        self.assertEqual(frozen['snapshot_hash'],digest(frozen['document']))

    def test_tmall_same_contract(self):
        from test_tmall_transfer import sample
        self.h.result=sample();self.h.result['title']=self.original
        self.h.submit(confirm=True,url=self.h.result['source_url']);item=self.h.collect()
        d=self.s.links.get(item['product_id'])['document']
        self.assertEqual(d['source']['sourcePlatform'],'tmall')
        self.assertEqual(d['title'],self.title);self.assertEqual(len(self.calls),1)

    def test_error_blocks_auto_dispatch_retries_then_recovers(self):
        self.result=CloudError(503,'标题模型暂不可用')
        self.h.submit();item=self.h.collect()
        self.assertFalse(item['product_id']);self.assertEqual(self.h.count('runs'),0)
        self.assertIn('标题处理失败',item['message'])
        self.assertIn('处理上架标题',item['progressText'])
        self.assertEqual(self.h.count('collection_titles'),0)
        self.result={'title':'中'*31,'length':1}
        self.s.cloud_imports.update(item['id'],next_poll=0);item=self.h.collect()
        self.assertFalse(item['product_id']);self.assertEqual(self.h.count('runs'),0)
        self.result={'title':self.title}
        self.s.cloud_imports.update(item['id'],next_poll=0);item=self.h.collect()
        self.assertTrue(item['product_id']);self.assertEqual(self.h.count('runs'),1)

    def test_media_retry_restart_reuses_persisted_result(self):
        transport=self.s.cloud_imports.request
        def broken(path,payload=None,**kwargs):
            if kwargs.get('binary'):raise OSError('图片下载中断')
            return transport(path,payload,**kwargs)
        self.s.cloud_imports.request=broken;self.h.submit(confirm=True);item=self.h.collect()
        self.assertEqual(len(self.calls),1);self.assertFalse(item['product_id'])
        restarted=Scheduler(self.h.root)
        try:
            restarted.cloud_imports.kick=lambda:None
            restarted.cloud_imports.request=transport
            restarted.cloud_imports.update(item['id'],next_poll=0)
            restarted.cloud_imports.poll_one()
            updated=restarted.transfer.state()['items'][0]
            self.assertEqual(restarted.links.get(updated['product_id'])['document']['title'],self.title)
            self.assertEqual(len(self.calls),1)
        finally:restarted.stop_dispatch()

    def test_cache_isolated_by_owner_generation_and_source(self):
        base={'id':'item','owner':'one','generation':1,'cloud_task':1}
        for job,title in ((base,self.original),(base,self.original),
                          ({**base,'owner':'two'},self.original),
                          ({**base,'generation':2},self.original),
                          ({**base,'cloud_task':2},self.original),(base,'新原标题')):
            self.s.cloud_imports.process_title(job,title)
        self.assertEqual(len(self.calls),5)

    def test_recollect_new_title_republish_keeps_previous(self):
        item,p=self.collect(confirm=False)
        def reset(mode,key):
            current=self.s.transfer.state()['items'][0]
            self.s.transfer.reset(current['id'],{'mode':mode,'generation':current['generation'],
                'runId':current['resetRunId'],'requestId':key})
        reset('republish','republish')
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.s.links.get(p['id'])['document']['title'],self.title)
        self.result={'title':'新一轮标题'};reset('recollect','recollect')
        item=self.h.collect();new=self.s.links.get(item['product_id'])
        self.assertEqual(len(self.calls),2);self.assertNotEqual(new['id'],p['id'])
        self.assertEqual(new['document']['title'],'新一轮标题')
        self.assertEqual(self.s.links.get(p['id'])['document']['title'],self.title)

    def test_settings_save_cleanup_restore_preserve_title(self):
        from test_listing_settings import ListingSettingsTests
        helper=ListingSettingsTests();helper.h=self.h;helper.s=self.s;helper.n=0
        item,p=self.collect();d=p['document']
        helper.save([helper.change(p,values={'listingBrand':'新品牌','sortModelsDescending':True})])
        p=self.s.links.get(p['id']);edited=copy.deepcopy(p['document']);edited.pop('titleProcessing')
        p=self.s.links.save(p['id'],p['revision'],edited)
        self.assertEqual(p['document']['titleProcessing'],d['titleProcessing'])
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='cancelled' WHERE id=?",(p['id'],))
        self.s.media.enqueue('1','cleanup',{},'clear');self.s.media.run_one()
        self.s.transfer.publish([p['id']]);self.s.media.run_one();self.s.advance_queue()
        after=self.s.links.get(p['id'])['document']
        self.assertEqual(after['title'],self.title);self.assertEqual(after['titleProcessing'],d['titleProcessing'])
        self.assertEqual(len(self.calls),1)

    def test_short_empty_and_input_limit(self):
        job={'id':'item','owner':'1','generation':1,'cloud_task':1}
        self.assertIsNone(self.s.cloud_imports.process_title(job,'  '))
        self.assertFalse(self.calls)
        self.result={'title':'手机壳'}
        self.s.cloud_imports.process_title(job,'手机壳')
        self.assertEqual(len(self.calls),1)  # short titles also receive cloud cleaning
        original='中'*501;result=self.s.cloud_imports.process_title(job,original)
        self.assertEqual(len(self.calls[-1]['title']),500)
        self.assertEqual(result['originalTitle'],original);self.assertTrue(result['inputTruncated'])
        self.result['truncated']=True
        self.assertTrue(self.s.cloud_imports.process_title({**job,'generation':2},original)['truncated'])

    def test_legacy_product_without_title_metadata_stays_unchanged(self):
        self.s.cloud_imports.process_title=lambda *a:None
        _,p=self.collect();self.assertNotIn('titleProcessing',p['document'])
        self.s.transfer.publish([p['id']]);claim=self.s.claim('p4')
        worker=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(worker['title'],self.original)

    def test_slow_title_request_does_not_block_heartbeat(self):
        _,p=self.collect(confirm=False);claim=self.s.claim('p4')
        entered=threading.Event();release=threading.Event();errors=[]
        class Response(io.BytesIO):
            def read(inner,n=-1):
                entered.set()
                if not release.wait(5):raise TimeoutError('test heartbeat blocked')
                return super().read(n)
        class Opener:
            def open(inner,request,timeout):
                self.assertEqual(timeout,90)
                self.assertEqual(request.get_header('Authorization'),'Bearer test-token')
                return Response(json.dumps({'title':self.title}).encode())
        def request():
            try:CloudImports.request(self.s.cloud_imports,'/open/v1/title/shorten',{'title':self.original,'max_len':60})
            except Exception as exc:errors.append(exc)
        with patch('cloud_imports.build_opener',return_value=Opener()):
            thread=threading.Thread(target=request);thread.start();self.assertTrue(entered.wait(2))
            try:self.s.heartbeat(claim['runId'],claim['runToken'],{})
            finally:release.set();thread.join(6)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[])

    def test_title_token_refresh_replays_payload_with_correct_timeout(self):
        self.s.cloud_imports.request=CloudImports.request.__get__(self.s.cloud_imports)
        calls=[];payload={'title':self.original,'max_len':60}
        class Opener:
            def open(inner,request,timeout):
                calls.append((request.full_url,timeout,json.loads(request.data)))
                if len(calls)==1:raise HTTPError(request.full_url,401,'expired',{},io.BytesIO(b'{}'))
                if request.full_url.endswith('/refresh'):
                    return io.BytesIO(json.dumps({'access_token':'refreshed','refresh_token':'refresh','user':{'id':'1'}}).encode())
                self.assertEqual(request.get_header('Authorization'),'Bearer refreshed')
                return io.BytesIO(json.dumps({'title':self.title}).encode())
        with patch('cloud_imports.build_opener',return_value=Opener()):
            result=self.s.cloud_imports.request('/open/v1/title/shorten',payload)
        self.assertEqual(result['title'],self.title)
        self.assertEqual([c[1] for c in calls],[90,30,90])
        self.assertEqual(calls[0][2],calls[2][2]);self.assertEqual(calls[2][2],payload)


if __name__=='__main__':unittest.main()
