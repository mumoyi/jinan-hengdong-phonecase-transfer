import json
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import test_listing_settings as fixtures
import test_desktop
from main import APIError, Scheduler, Server, now_local
import bulk_publish as bulk


class BulkPublishTests(unittest.TestCase):
    def setUp(self):
        self.h = fixtures.ListingSettingsTests(); self.h.setUp(); self.s = self.h.s; self.counter = 0

    def tearDown(self): self.h.tearDown()

    def product(self, key='one', auto=False): return self.h.product(key,auto=auto)

    def item(self, p):
        return next(i for i in self.s.transfer.state()['items'] if i['product_id']==p['id'] and i['status']!='duplicate')

    def request(self, ids, mode='keep'):
        return {'requestId':str(self.counter),'items':[dict(i,mode=mode) for i in bulk.preview(self.s.transfer,{'itemIds':ids})['items']]}

    def run_bulk(self, products, mode='keep'):
        self.counter += 1
        body = self.request([self.item(p)['id'] for p in products],mode)
        return bulk.execute(self.s.transfer,body)

    def complete(self, claim, success=False):
        if success:
            doc = self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
            for event in ('publishing','success'):
                self.s.links.product_event(claim['runId'],claim['runToken'],doc['id'],
                    {'status':event,'listingId':'test-published','snapshotHash':doc['snapshotHash']})
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'success' if success else 'partial_failed'})
        self.s.advance_queue(now_local()+timedelta(minutes=1))

    def test_success_can_republish_with_frozen_prices_and_old_result_isolated(self):
        import listing_history
        p=self.product();self.h.manual(p)
        first=self.run_bulk([p]);old=self.s.claim('p4');self.complete(old,True)
        original=self.s.links.get(p['id']);before=self.item(p)
        collected=len(self.h.h.creates)
        body=self.request([before['id']]);body['requestId']='republish-success'
        preview=body['items'][0]
        self.assertEqual(preview['action'],'publish')
        result=bulk.execute(self.s.transfer,body)
        self.assertEqual(result['items'][0]['status'],'signaled')
        self.assertEqual(result['items'][0]['generation'],before['generation']+1)
        self.assertEqual(bulk.execute(self.s.transfer,body),result)
        fresh=self.s.claim('p4')
        self.assertNotEqual(fresh['runId'],old['runId'])
        self.assertNotEqual(fresh['runToken'],old['runToken'])
        updated=self.s.links.get(p['id'])
        self.assertEqual(updated['document'],original['document'])
        self.assertFalse(updated['listing_id'])
        self.assertEqual(len(self.h.h.creates),collected)
        self.s.report_result(old['runId'],old['runToken'],{'status':'success'})
        with self.assertRaises(APIError):
            self.s.links.product_event(old['runId'],old['runToken'],p['id'],
                {'status':'success','listingId':'old','snapshotHash':original['snapshot_hash']})
        self.assertEqual(self.s.links.get(p['id'])['state'],'claimed')
        self.assertEqual(listing_history.read(self.s.transfer,first['batchId'])['counts'],{'success':1})
        self.assertEqual(self.h.h.count('runs'),2)
        self.complete(fresh,True)
        self.assertEqual(listing_history.read(self.s.transfer,result['batchId'])['counts'],{'success':1})
        self.assertEqual(self.h.h.count('runs'),2,'success must not start an automatic retry')

    def test_multiple_successes_republish_serially_and_resume_after_restart(self):
        p=self.product();q=self.product('two')
        self.run_bulk([p,q]);self.complete(self.s.claim('p4'),True);self.complete(self.s.claim('p4'),True)
        body=self.request([self.item(p)['id'],self.item(q)['id']]);body['requestId']='successes'
        result=bulk.execute(self.s.transfer,body)
        self.assertEqual([r['status'] for r in result['items']],['signaled','queued'])
        restart=Scheduler(self.h.h.root);restart.media.kick=lambda:None;restart.cloud_imports.kick=lambda:None
        try:
            self.assertEqual(bulk.execute(restart.transfer,body),result)
            claim=restart.claim('p4');self.assertEqual(claim['productIds'],[p['id']])
            restart.report_result(claim['runId'],claim['runToken'],{'status':'success'})
            restart.advance_queue(now_local()+timedelta(minutes=1))
            self.assertEqual(restart.claim('p4')['productIds'],[q['id']])
            self.assertEqual(self.h.h.count('runs'),4)
        finally:restart.stop_dispatch()

    def test_success_with_cleaned_images_restores_before_republish(self):
        p=self.product();self.h.manual(p);self.run_bulk([p]);self.complete(self.s.claim('p4'),True)
        self.s.media.enqueue('1','cleanup',{},'clean-success');self.s.media.run_one()
        self.assertTrue(self.s.media.missing(self.s.links.get(p['id'])))
        result=self.run_bulk([p]);self.assertEqual(result['items'][0]['status'],'restoring')
        self.assertEqual(self.h.h.count('runs'),1)
        self.s.media.run_one();self.s.advance_queue();claim=self.s.claim('p4')
        self.assertEqual(claim['productIds'],[p['id']])
        doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(doc['skuRows'][0]['salePrice'],'50.00')
        self.assertEqual(len(self.h.h.creates),1)

    def test_success_republish_double_click_and_alias_only_creates_one_run(self):
        from concurrent.futures import ThreadPoolExecutor
        p=self.product();self.run_bulk([p]);self.complete(self.s.claim('p4'),True)
        alias=self.s.transfer.submit({'links':['https://v.douyin.com/alias/'],'requestId':'alias-success'})['items'][0]
        with self.s._transaction() as c:
            c.execute("UPDATE transfer_items SET status='duplicate',product_id=? WHERE id=?",(p['id'],alias['id']))
        body=self.request([alias['id'],self.item(p)['id']]);body['requestId']='success-double-click'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:bulk.execute(self.s.transfer,body),range(2)))
        self.assertEqual(results[0],results[1])
        self.assertEqual([r['status'] for r in results[0]['items']],['signaled','duplicate'])
        self.assertEqual(self.h.h.count('runs'),2)
        stale=bulk.execute(self.s.transfer,{**body,'requestId':'stale-success-preview'})
        self.assertTrue(all(r['status']=='failed' for r in stale['items']))
        self.assertEqual(self.h.h.count('runs'),2)

    def test_ends_unselected_timeout_and_emits_new_signal_with_priority(self):
        old = self.product('old',auto=True); claim = self.s.claim('p4')
        other = self.product('other',auto=True); first = self.product('first'); second = self.product('second')
        with self.s._transaction() as c:
            c.execute("UPDATE runs SET status='timeout_waiting_exit' WHERE id=?",(claim['runId'],))
        self.assertEqual(self.item(old)['recordStatus'],'timeout')
        with self.s._connection() as c: old_file=c.execute('SELECT trigger_file FROM runs WHERE id=?',(claim['runId'],)).fetchone()[0]
        result = self.run_bulk([first,second])
        self.assertEqual([i['status'] for i in result['items']],['signaled','queued'])
        folder = Path(self.s.settings()['triggerDirectories']['p4'])
        self.assertFalse((folder/old_file).exists()); self.assertEqual(len(list(folder.glob('*.signal'))),1)
        self.assertEqual(self.s.claim('p4',old_file)['action'],'skip')
        new = self.s.claim('p4'); self.assertEqual(new['productIds'],[first['id']])
        self.assertNotEqual(new['runId'],claim['runId']); self.assertNotEqual(new['runToken'],claim['runToken'])
        self.s.heartbeat(claim['runId'],claim['runToken'],{})
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'success'})
        with self.assertRaises(APIError): self.s.links.products(claim['runId'],claim['runToken'])
        self.assertEqual(self.s.transfer.state()['assistant']['runId'],new['runId'])
        self.complete(new,True); two = self.s.claim('p4'); self.assertEqual(two['productIds'],[second['id']])
        self.complete(two,True); self.assertEqual(self.s.claim('p4')['productIds'],[other['id']])
        self.assertEqual(self.s.links.get(old['id'])['state'],'cancelled')

    def test_every_state_manual_prices_and_settings(self):
        products = []
        for index,state in enumerate(('draft','confirmed','failed','cancelled','pending_verification','publishing','queued','claimed')):
            p=self.product(str(index)); self.h.set_state(p,state); products.append(p)
        self.h.set_state(products[0],'draft'); self.h.manual(products[0])
        success=self.product('success'); self.h.set_state(success,'success')
        self.s.transfer.save_defaults({'stock':9})
        result=self.run_bulk(products+[success],'current')
        self.assertEqual([r['status'] for r in result['items']],['signaled']+['queued']*8)
        self.assertEqual(self.s.links.get(success['id'])['state'],'queued')
        self.assertEqual(self.s.links.get(success['id'])['document']['target']['stock'],9)
        claim=self.s.claim('p4');doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(doc['skuRows'][0]['salePrice'],'50.00');self.assertEqual(doc['skuRows'][0]['stock'],9)
        self.assertTrue(all(self.s.links.get(p['id'])['document']['target']['stock']==9 for p in products))

    def test_double_click_lost_response_restart_and_explicit_second_click(self):
        p=self.product(auto=True); iid=self.item(p)['id']; body=self.request([iid]); result=[]
        threads=[threading.Thread(target=lambda:result.append(bulk.execute(self.s.transfer,body))) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(len(result),2);self.assertEqual(result[0],result[1]);self.assertEqual(self.h.h.count('runs'),2)
        restart=Scheduler(self.h.h.root);restart.media.kick=lambda:None;restart.cloud_imports.kick=lambda:None
        try:self.assertEqual(bulk.execute(restart.transfer,body),result[0])
        finally:restart.stop_dispatch()
        again=self.run_bulk([p]);self.assertNotEqual(again['items'][0]['runId'],result[0]['items'][0]['runId'])
        self.assertEqual(self.h.h.count('runs'),3)
        self.assertEqual(self.item(p)['generation'],3)

    def test_recollect_failed_with_new_defaults_and_continue_collecting(self):
        self.s.transfer.save_defaults({'confirmBeforePublish':True,'stock':2})
        a=self.s.transfer.submit({'links':['https://v.douyin.com/failed/'],'requestId':'failed'})['items'][0]
        b=self.s.transfer.submit({'links':['https://v.douyin.com/busy/'],'requestId':'busy'})['items'][0]
        self.s.cloud_imports.update(a['id'],status='source_failed',cloud_task=4)
        self.s.cloud_imports.update(b['id'],status='collecting',cloud_task=5)
        self.s.transfer.save_defaults({'stock':7})
        body=self.request([a['id'],b['id']]);r=bulk.execute(self.s.transfer,body)
        self.assertEqual([x['status'] for x in r['items']],['collecting','collecting'])
        self.s.cloud_imports.poll_one()
        claim=self.s.claim('p4');self.assertIn('runId',claim)
        doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(doc['target']['stock'],7);self.assertEqual(len(self.h.h.creates),1)
        self.assertNotEqual(self.h.h.creates[0]['idempotency_key'],a['id'])
        self.h.h.result=test_desktop.sample('busy');self.s.cloud_imports.poll_one()
        self.assertEqual(len(self.h.h.creates),1)
        self.complete(claim);second=self.s.claim('p4')
        self.assertEqual(self.s.links.products(second['runId'],second['runToken'])['products'][0]['target']['stock'],2)

    def test_restore_and_deferred_settings_before_claim(self):
        p=self.product();self.h.manual(p);self.h.set_state(p,'failed')
        self.s.media.enqueue('1','cleanup',{},'cleanup');self.s.media.run_one()
        first=self.run_bulk([p]);self.assertEqual(first['items'][0]['status'],'restoring')
        self.s.transfer.save_defaults({'stock':8})
        again=self.run_bulk([p],'current');self.assertEqual(again['items'][0]['status'],'restoring')
        self.s.media.run_one();self.s.advance_queue();claim=self.s.claim('p4')
        doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(doc['target']['stock'],8);self.assertEqual(doc['skuRows'][0]['salePrice'],'50.00')
        self.assertEqual(self.h.h.count('runs'),1)

    def test_duplicate_alias_success_skip_and_account_isolation(self):
        p=self.product()
        alias=self.s.transfer.submit({'links':['https://v.douyin.com/alias/'],'requestId':'alias'})['items'][0]
        with self.s._transaction() as c:c.execute("UPDATE transfer_items SET status='duplicate',product_id=? WHERE id=?",(p['id'],alias['id']))
        r=bulk.execute(self.s.transfer,self.request([alias['id'],self.item(p)['id']]))
        self.assertEqual([i['status'] for i in r['items']],['signaled','duplicate']);self.assertEqual(self.h.h.count('runs'),1)
        self.h.h.login('other');r=bulk.preview(self.s.transfer,{'itemIds':[alias['id']]})
        self.assertIn('不存在',r['items'][0]['error'])

    def test_stale_preview_and_per_item_failure(self):
        p=self.product();q=self.product('two');body=self.request([self.item(p)['id'],self.item(q)['id']])
        body['items'][0]['revision']+=1
        r=bulk.execute(self.s.transfer,body);self.assertEqual([x['status'] for x in r['items']],['failed','signaled'])
        self.assertEqual(self.s.links.get(p['id'])['state'],'draft')

    def test_signal_failure_is_explicit_and_restart_can_dispatch(self):
        p=self.product();body=self.request([self.item(p)['id']])
        with patch.object(self.s,'_publish_signal',side_effect=PermissionError('test signal locked')):
            r=bulk.execute(self.s.transfer,body)
        self.assertEqual(r['items'][0]['status'],'signal_failed');self.assertIn('test signal locked',r['items'][0]['error'])
        self.assertEqual(self.h.h.count('runs'),1)
        restart=Scheduler(self.h.h.root);restart.media.kick=lambda:None;restart.cloud_imports.kick=lambda:None
        try:
            restart.advance_queue(now_local()+timedelta(seconds=11));self.assertIn('runId',restart.claim('p4'))
            self.assertEqual(bulk.execute(restart.transfer,body),r)
        finally:restart.stop_dispatch()

    def test_ready_intent_recovers_after_collection_commit(self):
        p=self.product();item=self.item(p)
        with self.s._transaction() as c:
            c.execute("INSERT INTO bulk_publish_intents VALUES(?,?,?,?,?,'pending','{}')",('1',item['id'],item['generation'],1,0))
        restart=Scheduler(self.h.h.root);restart.media.kick=lambda:None;restart.cloud_imports.kick=lambda:None
        try:
            restart.advance_queue();self.assertEqual(restart.claim('p4')['productIds'],[p['id']])
        finally:restart.stop_dispatch()

    def test_http_and_status_filter_contract(self):
        p=self.product();item=self.item(p);self.assertEqual(item['recordStatus'],'pending')
        server=Server(('127.0.0.1',0),self.s);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def post(path,payload):
            with urlopen(Request(f'http://127.0.0.1:{server.server_port}/api/v1/transfer/items/'+path,
                data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})) as r:return json.load(r)
        try:
            v=post('bulk-preview',{'itemIds':[item['id']]});r=post('bulk-publish',{'items':[dict(v['items'][0],mode='keep')],'requestId':'http'})
            self.assertEqual(r['items'][0]['status'],'signaled');self.assertEqual(self.item(p)['recordStatus'],'waiting_claim')
            claim=self.s.claim('p4');self.assertEqual(self.item(p)['recordStatus'],'running')
            self.complete(claim,True);self.assertEqual(self.item(p)['recordStatus'],'success')
        finally:server.shutdown();server.server_close();thread.join()

    def test_batch_cancel_active_and_queue_without_dispatch_between_items(self):
        first=self.product('first',auto=True);other=self.product('other',auto=True);last=self.product('last',auto=True)
        old=self.s.claim('p4')
        items=[self.item(p) for p in (first,other)]
        body={'requestId':'cancel','items':[{'itemId':i['id'],'generation':i['cancelGeneration'],'runId':i['cancelListingRunId']} for i in items]}
        self.assertTrue(all(i['canCancelListing'] for i in items))
        view=self.h.view(first);self.assertTrue(view['canCancelListing']);self.assertEqual(view['cancelListingRunId'],old['runId'])
        result=bulk.cancel_items(self.s.transfer,body)
        self.assertEqual([r['status'] for r in result['items']],['cancelled','cancelled'])
        self.assertEqual(self.h.h.count('runs'),2)
        self.assertEqual(self.s.claim('p4')['productIds'],[last['id']])
        self.assertEqual(bulk.cancel_items(self.s.transfer,body),result)
        self.assertTrue(self.h.view(first)['canEdit']);self.assertTrue(self.h.view(other)['canEdit'])

    def test_cancel_stale_generation_cannot_cancel_new_run(self):
        p=self.product(auto=True);item=self.item(p)
        old={'requestId':'stale','items':[{'itemId':item['id'],'generation':item['generation'],'runId':item['cancelListingRunId']}]}
        new=self.run_bulk([p]);r=bulk.cancel_items(self.s.transfer,old)
        self.assertEqual(r['items'][0]['status'],'failed')
        self.assertEqual(self.s.transfer.state()['assistant']['runId'],new['items'][0]['runId'])

    def test_cancel_collection_intent_prevents_auto_publish(self):
        item=self.s.transfer.submit({'links':['https://v.douyin.com/a/'],'requestId':'auto','confirmBeforePublish':False})['items'][0]
        bulk.execute(self.s.transfer,self.request([item['id']]))
        item=self.s.transfer.state()['items'][0];self.assertTrue(item['canCancelListing'])
        bulk.cancel_items(self.s.transfer,{'requestId':'cancel','items':[{'itemId':item['id'],'generation':item['generation'],'runId':None}]})
        self.s.cloud_imports.poll_one();self.assertEqual(self.h.h.count('runs'),0)
        self.assertEqual(self.s.transfer.state()['items'][0]['recordStatus'],'pending')

    def test_cancel_pending_image_restore_does_not_requeue(self):
        p=self.product();self.h.set_state(p,'failed')
        self.s.media.enqueue('1','cleanup',{},'cleanup');self.s.media.run_one()
        self.run_bulk([p]);item=self.item(p)
        bulk.cancel_items(self.s.transfer,{'requestId':'cancel-restore','items':[{'itemId':item['id'],'generation':item['generation'],'runId':None}]})
        self.s.media.run_one();self.s.advance_queue()
        self.assertEqual(self.h.h.count('runs'),0);self.assertEqual(self.s.links.get(p['id'])['state'],'cancelled')
        self.assertEqual(self.s.media.state(p['id'])['state'],'restore_failed')

    def test_crash_after_commit_before_signal_recovers_without_second_generation(self):
        p=self.product(auto=True);iid=self.item(p)['id'];body=self.request([iid])
        with patch('bulk_publish.finalize',side_effect=RuntimeError('crash')):
            with self.assertRaises(RuntimeError):bulk.execute(self.s.transfer,body)
        restart=Scheduler(self.h.h.root);restart.media.kick=lambda:None;restart.cloud_imports.kick=lambda:None
        try:
            result=bulk.execute(restart.transfer,body)
            self.assertEqual(result['items'][0]['status'],'signaled');self.assertEqual(result['items'][0]['generation'],2)
            self.assertEqual(len(list(Path(restart.settings()['triggerDirectories']['p4']).glob('*.signal'))),1)
        finally:restart.stop_dispatch()

    def test_unselected_queue_waits_for_selected_collection(self):
        blocker=self.product('blocker',auto=True);other=self.product('other',auto=True)
        item=self.s.transfer.submit({'links':['https://v.douyin.com/new/'],'requestId':'new'})['items'][0]
        r=bulk.execute(self.s.transfer,self.request([item['id']]))
        self.assertEqual(r['items'][0]['status'],'collecting');self.assertIsNone(self.s.transfer.state()['assistant']['runId'])
        self.h.h.result=test_desktop.sample('new');self.s.cloud_imports.poll_one()
        claim=self.s.claim('p4');self.assertNotEqual(claim['productIds'],[other['id']])
        self.complete(claim,True);self.assertEqual(self.s.claim('p4')['productIds'],[other['id']])


if __name__=='__main__':unittest.main()
