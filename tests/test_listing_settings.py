import copy
import json
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import test_desktop as fixtures
import test_tmall_transfer as tmall
from main import APIError, Scheduler, Server
import listing_settings as settings
import manual_prices
import spec_selection
from phonecase import digest, encode


class ListingSettingsTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s
        self.s.media.kick=lambda:None
        self.n=0

    def tearDown(self):self.h.tearDown()

    def product(self,key='one',platform='douyin',auto=False):
        self.h.result=tmall.sample() if platform=='tmall' else fixtures.sample(key)
        url=self.h.result['source_url'] if platform=='tmall' else 'https://v.douyin.com/'+key+'/'
        self.s.transfer.save_defaults({'confirmBeforePublish':not auto})
        self.s.transfer.submit({'links':[url],'requestId':key})
        item=self.h.collect()
        return self.s.links.get(item['product_id'])

    def view(self,p):return settings.preview(self.s.transfer,{'productIds':[p['id']]})['items'][0]
    def doc(self,p):return self.s.links.get(p['id'])['document']
    def change(self,p,mode='custom',values=None,clear=False):
        v=self.view(p)
        return {k:v[k] for k in ('productId','revision','generation','defaultsHash')}|{'mode':mode,'values':values or {},'resetManualPrices':clear}
    def save(self,changes,operation='save',key=None):
        self.n+=1
        return settings.execute(self.s.transfer,{'items':changes,'operation':operation,'requestId':key or str(self.n)})
    def set_state(self,p,state):
        with self.s._transaction() as c:c.execute('UPDATE link_products SET state=? WHERE id=?',(state,p['id']))
    def manual(self,p):
        v=manual_prices.preview(self.s.transfer,{'productIds':[p['id']]})['items'][0]
        return manual_prices.save_prices(self.s.transfer,{'items':[{'productId':p['id'],'revision':v['revision'],'generation':v['generation'],'changes':[{'styleId':v['styles'][0]['id'],'action':'set','price':'50'}]}],'mode':'overwrite','requestId':'manual'})

    def test_initial_current_defaults_and_batch_isolation(self):
        self.s.transfer.save_defaults({'priceAdjustment':'2','listingBrand':'原品牌','stock':3})
        self.h.result=fixtures.sample('one')
        submitted=self.s.transfer.submit({'links':['https://v.douyin.com/one/','https://v.douyin.com/two/'],'requestId':'batch','confirmBeforePublish':True})
        first=self.h.collect();p=self.s.links.get(first['product_id']) if first['product_id'] else None
        if p is None:
            p=self.s.links.get(next(i for i in self.s.transfer.state()['items'] if i['product_id'])['product_id'])
        self.h.result=fixtures.sample('two');self.h.collect()
        q=self.s.links.get(next(i for i in self.s.transfer.state()['items'] if i['product_id']!=p['id'])['product_id'])
        self.s.transfer.save_defaults({'priceAdjustment':'9','listingBrand':'新品牌','stock':7})
        before=self.doc(q);v=self.view(p);self.assertEqual(v['initial']['stock'],3);self.assertEqual(v['defaults']['stock'],7)
        self.save([self.change(p,'custom',{'stock':5,'listingBrand':'单品品牌'})])
        self.assertEqual(self.doc(q),before);self.assertEqual(self.s.transfer.defaults('1')['stock'],7)
        v=self.view(p);self.assertEqual(v['initial']['listingBrand'],'原品牌');self.assertEqual(v['current']['listingBrand'],'单品品牌')
        self.assertEqual(v['current']['priceAdjustment'],'2.00');self.assertEqual(self.h.count('runs'),0)
        public=next(i for i in self.s.transfer.state()['items'] if i['product_id']==p['id']);self.assertEqual(public['stock'],5);self.assertTrue(public['canEditSettings'])
        with self.s._connection() as c:batch=json.loads(c.execute('SELECT request_body FROM transfer_batches WHERE id=?',(submitted['batchId'],)).fetchone()[0])
        self.assertEqual(batch['stock'],3)

    def test_mixed_platform_current_and_custom_price(self):
        self.s.transfer.save_defaults({'tmallDefaultPrice':'20','priceAdjustment':'2'})
        p=self.product();q=self.product('tmall','tmall')
        values={'tmallDefaultPrice':'25.555','priceAdjustment':'-1.005','stock':8}
        r=self.save([self.change(p,values=values),self.change(q,values=values)])
        self.assertEqual([x['status'] for x in r['items']],['saved','saved'])
        self.assertEqual(self.doc(p)['skuRows'][0]['salePrice'],'27.00')
        self.assertEqual({r['salePrice'] for r in self.doc(q)['skuRows']},{'25.56'})
        self.assertEqual(self.doc(q)['pricing']['adjustment'],'0.00')
        self.s.transfer.save_defaults({'tmallDefaultPrice':'10','priceAdjustment':'100'})
        self.save([self.change(p,'current'),self.change(q,'current')])
        self.assertEqual(self.doc(p)['skuRows'][0]['salePrice'],'128.01')
        self.assertEqual({r['salePrice'] for r in self.doc(q)['skuRows']},{'10.00'})
        self.assertNotIn('priceAdjustment',self.view(q)['current'])

    def test_manual_retained_cleared_and_restore_initial_not_previous(self):
        self.s.transfer.save_defaults({'priceAdjustment':'2'})
        p=self.product();self.manual(p)
        self.save([self.change(p,values={'priceAdjustment':'8'})])
        self.assertEqual(self.doc(p)['skuRows'][0]['salePrice'],'50.00')
        self.save([self.change(p,values={'priceAdjustment':'10'},clear=True)])
        self.assertNotIn('manualPrices',self.doc(p));self.assertEqual(self.doc(p)['skuRows'][0]['salePrice'],'38.01')
        self.s.transfer.save_defaults({'priceAdjustment':'100'})
        self.save([self.change(p,'restore')]);self.assertEqual(self.doc(p)['skuRows'][0]['salePrice'],'30.01')
        self.assertIsNone(self.doc(p)['skuRows'][2]['salePrice']);self.assertEqual(self.h.count('runs'),0)

    def test_clear_brand_manufacturer_and_sort_from_original(self):
        self.s.transfer.save_defaults({'listingBrand':'店铺品牌','listingManufacturer':'店铺厂家'})
        p=self.product('tmall','tmall');original=copy.deepcopy(self.doc(p)['skuRows'])
        self.save([self.change(p,values={'listingBrand':'','listingManufacturer':'','sortModelsDescending':True})])
        d=self.doc(p);self.assertEqual(d['categoryAttributes']['品牌'],'测试品牌');self.assertEqual(d['categoryAttributes']['生产厂家'],'来源厂家')
        self.assertEqual(d['modelOptions'][0],'iPhone 17 Pro')
        self.save([self.change(p,values={'sortModelsDescending':False})]);d=self.doc(p)
        self.assertEqual([r['id'] for r in d['skuRows']],[r['id'] for r in original]);self.assertEqual(d['modelOptions'][0],'iPhone 9')
        self.assertEqual({r['id']:r['imagePath'] for r in d['skuRows']},{r['id']:r['imagePath'] for r in original})

    def test_restore_keeps_selected_specs_and_manual_identity(self):
        p=self.product('tmall','tmall');v=spec_selection.preview(self.s.transfer,p['id'])
        selection={d['id']:d['valueOrder'][:2] for d in v['dimensions']}
        spec_selection.save(self.s.transfer,p['id'],{'revision':v['revision'],'generation':v['generation'],'selected':selection,'requestId':'select'})
        self.manual(p);ids={r['id'] for r in self.doc(p)['skuRows']};overrides=self.doc(p)['manualPrices']
        self.save([self.change(p,values={'sortModelsDescending':True,'stock':9})]);self.save([self.change(p,'restore')])
        d=self.doc(p);self.assertEqual(d['selectedSpecValues'],selection);self.assertEqual({r['id'] for r in d['skuRows']},ids);self.assertEqual(d['manualPrices'],overrides)

    def test_legacy_baseline_from_batch_and_old_defaults(self):
        p=self.product();d=self.doc(p);d.pop('initialListingSettings')
        with self.s._transaction() as c:
            c.execute('UPDATE link_products SET document=? WHERE id=?',(encode(d),p['id']))
            c.execute("UPDATE transfer_batches SET request_body='{}',adjustment='-3.00',stock=4")
        self.s.transfer.save_defaults({'listingBrand':'新品牌','listingManufacturer':'新厂家','stock':90})
        v=self.view(p);self.assertEqual(v['initial']['stock'],4);self.assertEqual(v['initial']['listingBrand'],'')
        self.save([self.change(p,'restore')]);self.assertEqual(self.doc(p)['target']['stock'],4)
        self.assertEqual(self.doc(p)['skuRows'][0]['salePrice'],'25.01')

    def test_stale_revision_generation_defaults_and_account(self):
        p=self.product();ch=self.change(p,values={'stock':5});self.s.transfer.save_defaults({'stock':8})
        self.assertIn('已变化',self.save([ch])['items'][0]['error'])
        ch=self.change(p,values={'stock':5});ch['generation']+=1
        self.assertIn('已变化',self.save([ch])['items'][0]['error'])
        ch=self.change(p,values={'stock':5});self.save([ch]);self.assertIn('已变化',self.save([ch])['items'][0]['error'])
        self.h.login('other');self.assertIn('不存在',self.view(p)['error'])
        self.assertIn('不存在',self.save([ch])['items'][0]['error'])

    def test_protected_states_and_restore_operation(self):
        p=self.product()
        for state in ('queued','claimed','publishing','success','pending_verification'):
            self.set_state(p,state);v=self.view(p);self.assertFalse(v['canEdit']);self.assertEqual(self.save([self.change(p,'current')])['items'][0]['status'],'failed')
        self.set_state(p,'draft');self.s.media.set_state(p['id'],'restoring','恢复中');self.assertFalse(self.view(p)['canEdit'])
        self.s.media.set_state(p['id'],'available','');self.s.transfer.publish([p['id']]);self.set_state(p,'failed');self.assertIn('取消',self.view(p)['reason'])

    def test_atomic_publish_frozen_worker_hash_and_idempotent_restart(self):
        p=self.product();self.s.transfer.save_defaults({'priceAdjustment':'5','stock':6})
        change=self.change(p,'current');results=[]
        threads=[threading.Thread(target=lambda:results.append(self.save([change],'publish','once'))) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(results[0],results[1]);self.assertEqual(self.h.count('runs'),1)
        claim=self.s.claim('p4');worker=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(worker['skuRows'][0]['salePrice'],'33.01');self.assertEqual(worker['skuRows'][0]['stock'],6)
        self.assertEqual(worker['priceGroups'][0]['salePrice'],'33.01')
        with self.s._connection() as c:r=c.execute('SELECT * FROM link_products WHERE id=?',(p['id'],)).fetchone()
        self.assertEqual(r['snapshot_hash'],digest(json.loads(r['document'])))
        restart=Scheduler(self.h.root)
        restart.media.kick=lambda:None
        restart.cloud_imports.kick=lambda:None
        try:self.assertEqual(settings.execute(restart.transfer,{'items':[change],'operation':'publish','requestId':'once'}),results[0])
        finally:restart.stop_dispatch()
        with self.assertRaises(APIError):self.save([change],'save','once')

    def test_dispatch_race_and_partial_failures(self):
        p=self.product();q=self.product('two');a=self.change(p,values={'stock':99});b=self.change(q,values={'stock':8})
        self.s.transfer.publish([p['id']]);r=self.save([a,b])['items'];self.assertEqual([i['status'] for i in r],['failed','saved'])
        self.assertEqual(self.doc(p)['target']['stock'],1);self.assertEqual(self.doc(q)['target']['stock'],8)
        self.assertEqual(self.h.count('runs'),1)

    def test_interrupted_batch_resumes_and_auto_keeps_frozen_settings(self):
        p=self.product();q=self.product('two');changes=[self.change(p,values={'stock':2}),self.change(q,values={'stock':3})]
        original=settings.context
        def interrupted(service,c,owner,pid):
            if pid==q['id']:raise OSError('interrupted')
            return original(service,c,owner,pid)
        with patch('listing_settings.context',side_effect=interrupted):
            with self.assertRaises(OSError):self.save(changes,key='resume')
        self.save(changes,key='resume');self.assertEqual(self.s.links.get(p['id'])['revision'],2)
        self.s.transfer.save_defaults({'priceAdjustment':'2','confirmBeforePublish':False})
        self.h.result=fixtures.sample('auto');self.s.transfer.submit({'links':['https://v.douyin.com/auto/'],'requestId':'auto'})
        self.s.transfer.save_defaults({'priceAdjustment':'99'});item=self.h.collect();auto=self.s.links.get(item['product_id'])
        self.assertEqual(auto['state'],'queued');self.assertEqual(auto['document']['skuRows'][0]['salePrice'],'30.01')

    def test_media_restore_republish_and_recollect_new_baseline(self):
        p=self.product();self.save([self.change(p,values={'stock':5,'priceAdjustment':'6'})]);self.manual(p);self.set_state(p,'failed')
        self.s.media.enqueue('1','cleanup',{},'cleanup');self.s.media.run_one()
        result=self.save([self.change(p,'keep')],'republish')['items'][0]
        self.assertEqual(result['status'],'restoring');self.assertEqual(result['generation'],2)
        self.s.media.run_one();self.s.advance_queue();d=self.doc(p);self.assertEqual(d['target']['stock'],5);self.assertEqual(d['skuRows'][0]['salePrice'],'50.00')
        self.s.transfer.save_defaults({'stock':9,'priceAdjustment':'3'})
        item=self.s.transfer.state()['items'][0];self.s.transfer.reset(item['id'],{'mode':'recollect','generation':item['generation'],'runId':item['resetRunId'],'requestId':'recollect'})
        new=self.s.links.get(self.h.collect()['product_id']);self.assertEqual(new['document']['initialListingSettings']['stock'],9);self.assertNotIn('manualPrices',new['document'])

    def test_legacy_manual_http_cannot_bypass_comparison(self):
        p=self.product();self.s.transfer.save_defaults({'stock':4});item=self.s.transfer.state()['items'][0]
        server=Server(('127.0.0.1',0),self.s);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def request(path,body):
            with urlopen(Request(f'http://127.0.0.1:{server.server_port}/api/v1/transfer/'+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})) as r:return json.load(r)
        try:
            for path,body in [('publish',{'productIds':[p['id']]}),('items/start',{'itemIds':[item['id']]}),(f"items/{item['id']}/trigger",{}),(f"items/{item['id']}/retry",{}),(f"items/{item['id']}/reset",{'mode':'republish','generation':item['generation']})]:
                with self.assertRaises(HTTPError) as raised:request(path,body)
                self.assertEqual(raised.exception.code,409);self.assertEqual(self.h.count('runs'),0)
            v=request('listing-settings/preview',{'productIds':[p['id']]});self.assertIn('stock',v['items'][0]['differences'])
            request('listing-settings/save',{'items':[self.change(p,'current')],'requestId':'http','operation':'publish'})
            self.assertEqual(self.h.count('runs'),1)
            request(f"items/{item['id']}/trigger",{});self.assertEqual(self.h.count('runs'),1)
        finally:server.shutdown();server.server_close();thread.join()

    def test_manual_price_not_a_default_difference_and_invalid_changes(self):
        p=self.product();self.manual(p);self.assertEqual(self.view(p)['differences'],[])
        for value in ('bad',True,'NaN'):
            self.assertEqual(self.save([self.change(p,values={'priceAdjustment':value})])['items'][0]['status'],'failed')
        self.assertEqual(self.save([self.change(p,values={'confirmBeforePublish':False})])['items'][0]['status'],'failed')
        result=settings.manual_publish(self.s.transfer,[p['id']]);self.assertEqual(result['items'][0]['status'],'queued')
        self.assertEqual(self.doc(p)['skuRows'][0]['salePrice'],'50.00')

    def test_irrelevant_platform_field_is_noop_and_failure_rolls_back(self):
        p=self.product('tmall','tmall');before=self.s.links.get(p['id'])
        r=self.save([self.change(p,values={'priceAdjustment':'9'})])['items'][0]
        self.assertEqual(r['status'],'skipped');self.assertEqual(self.s.links.get(p['id']),before)
        with patch.object(self.s.links,'enqueue_in_transaction',side_effect=APIError(409,'排队失败')):
            r=self.save([self.change(p,values={'stock':8})],'publish')['items'][0]
        self.assertEqual(r['status'],'failed');self.assertEqual(self.s.links.get(p['id']),before);self.assertEqual(self.h.count('runs'),0)

    def test_generic_save_protects_initial_and_old_callback_cannot_change_new_run(self):
        p=self.product();baseline=self.doc(p)['initialListingSettings']
        changed=copy.deepcopy(self.doc(p));changed['initialListingSettings']={'stock':99}
        self.s.links.save(p['id'],p['revision'],changed)
        self.assertEqual(self.doc(p)['initialListingSettings'],baseline)
        self.save([self.change(p,'keep')],'publish');old=self.s.claim('p4');old_doc=self.s.links.products(old['runId'],old['runToken'])['products'][0]
        item=self.s.transfer.state()['items'][0];self.s.transfer.cancel(item['id'],old['runId'])
        self.save([self.change(p,values={'stock':7})],'republish');new=self.s.claim('p4')
        self.assertNotEqual(old['runId'],new['runId'])
        with self.assertRaises(APIError):self.s.links.product_event(old['runId'],old['runToken'],p['id'],{'status':'failed','snapshotHash':old_doc['snapshotHash']})
        self.assertEqual(self.s.links.products(new['runId'],new['runToken'])['products'][0]['skuRows'][0]['stock'],7)

    def test_bulk_retry_finished_failures_requeues_once_in_order(self):
        from datetime import timedelta
        from main import now_local
        p=self.product('failed-one');q=self.product('failed-two');self.manual(p)
        self.save([self.change(p,'keep'),self.change(q,'keep')],'publish','initial-bulk')
        old_runs=[]
        for product in (p,q):
            claim=self.s.claim('p4');old_runs.append(claim)
            self.assertEqual(claim['productIds'],[product['id']])
            doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
            self.s.links.product_event(claim['runId'],claim['runToken'],product['id'],{'status':'failed','snapshotHash':doc['snapshotHash'],'message':'模拟明确失败'})
            active=next(i for i in self.s.transfer.state()['items'] if i['product_id']==product['id'])
            self.assertFalse(active['canEditSettings'])
            self.s.report_result(claim['runId'],claim['runToken'],{'status':'partial_failed'})
            self.s.advance_queue(now_local()+timedelta(minutes=1))
        items=self.s.transfer.state()['items']
        self.assertTrue(all(i['productState']=='failed' and i['canEditSettings'] for i in items))
        self.s.transfer.save_defaults({'stock':8})
        self.assertTrue(all(self.view(product)['differences']==['stock'] for product in (p,q)))
        changes=[self.change(p,'keep'),self.change(q,'current')]
        retried=self.save(changes,'publish','retry-bulk')
        self.assertEqual([i['status'] for i in retried['items']],['queued','queued'])
        self.assertEqual([i['generation'] for i in retried['items']],[2,2])
        self.assertEqual(self.save(changes,'publish','retry-bulk'),retried)
        self.s.advance_queue(now_local()+timedelta(minutes=1))
        self.assertEqual(self.h.count('runs'),3)
        first=self.s.claim('p4');self.assertEqual(first['productIds'],[p['id']])
        self.assertNotEqual(first['runId'],old_runs[0]['runId'])
        self.assertNotEqual(first['runToken'],old_runs[0]['runToken'])
        self.assertEqual(self.s.links.products(first['runId'],first['runToken'])['products'][0]['skuRows'][0]['salePrice'],'50.00')
        self.s.report_result(first['runId'],first['runToken'],{'status':'partial_failed'})
        self.s.advance_queue(now_local()+timedelta(minutes=1))
        second=self.s.claim('p4');self.assertEqual(second['productIds'],[q['id']])
        self.assertEqual(self.s.links.products(second['runId'],second['runToken'])['products'][0]['skuRows'][0]['stock'],8)
        self.assertEqual(self.h.count('runs'),4)
