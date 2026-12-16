import json
import threading
import unittest
from datetime import timedelta
from urllib.request import urlopen

import test_bulk_publish as fixtures
from main import APIError, Scheduler, Server, now_local
import bulk_publish
import listing_history as history


class ListingHistoryTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.BulkPublishTests(); self.h.setUp(); self.s=self.h.s

    def tearDown(self): self.h.tearDown()

    def batch(self, result): return history.read(self.s.transfer,result['batchId'])

    def test_run_success_without_product_callback_is_success(self):
        p=self.h.product(); r=self.h.run_bulk([p]); claim=self.s.claim('p4')
        self.assertEqual(self.batch(r)['counts'],{'running':1})
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'success'})
        product=self.s.links.get(p['id'])
        self.assertEqual(product['state'],'success'); self.assertFalse(product['listing_id'])
        self.assertEqual(self.h.item(p)['recordStatus'],'success')
        self.assertEqual(self.batch(r)['counts'],{'success':1})
        second=self.h.run_bulk([p]); self.assertEqual(self.batch(second)['counts'],{'waiting_claim':1})
        self.assertEqual(self.batch(r)['counts'],{'success':1})

    def test_explicit_product_failure_or_uncertainty_wins_over_run_success(self):
        for state in ('failed','pending_verification'):
            p=self.h.product(state); result=self.h.run_bulk([p]); claim=self.s.claim('p4')
            doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
            self.s.links.product_event(claim['runId'],claim['runToken'],p['id'],{'status':state,'snapshotHash':doc['snapshotHash']})
            response=self.s.report_result(claim['runId'],claim['runToken'],{'status':'success'})
            self.assertEqual(response['status'],'partial_failed')
            product=self.s.links.get(p['id']);self.assertEqual(product['state'],'queued' if state=='failed' else state)
            self.assertIn('运行回报成功',product['message'])
            self.assertEqual(self.batch(result)['items'][0]['status'],'waiting_retry' if state=='failed' else 'verification')

    def test_retry_preserves_finished_history_and_republishes_selected_success(self):
        p=self.h.product();q=self.h.product('two');result=self.h.run_bulk([p,q])
        claim=self.s.claim('p4');self.h.complete(claim)
        second=self.s.claim('p4');self.h.complete(second,True)
        supplemental=self.s.claim('p4');self.h.complete(supplemental)
        before=self.batch(result);self.assertEqual(before['counts'],{'listing_failed':1,'success':1})
        self.h.counter+=1;body=self.h.request([self.h.item(p)['id'],self.h.item(q)['id']]);body['parentBatchId']=result['batchId']
        retry=bulk_publish.execute(self.s.transfer,body)
        self.assertEqual(self.batch(retry)['parentId'],result['batchId'])
        self.assertEqual(self.batch(retry)['counts'],{'waiting_claim':1,'queued':1})
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'success'})
        old=self.batch(result);self.assertEqual(old['counts'],before['counts']);self.assertEqual(old['items'][0]['runId'],supplemental['runId'])
        self.assertEqual(old['items'][0]['attempts'][0]['run_id'],claim['runId'])
        self.assertEqual(bulk_publish.execute(self.s.transfer,body),retry)

    def test_unselected_old_run_cancelled_and_queue_order_recorded(self):
        p=self.h.product();q=self.h.product('two');old=self.h.run_bulk([p,q]);old_claim=self.s.claim('p4')
        new_product=self.h.product('three');new=self.h.run_bulk([new_product])
        self.assertEqual(self.batch(old)['counts'],{'cancelled':1,'queued':1})
        self.assertEqual(self.batch(new)['counts'],{'waiting_claim':1})
        self.s.report_result(old_claim['runId'],old_claim['runToken'],{'status':'success'})
        self.assertEqual(self.batch(old)['items'][0]['status'],'cancelled')
        self.h.complete(self.s.claim('p4'),True)
        self.assertEqual(self.s.claim('p4')['productIds'],[q['id']])

    def test_error_exact_link_survives_recollection_and_same_title(self):
        p=self.h.product();q=self.h.product('same-title');r=self.h.run_bulk([p]);claim=self.s.claim('p4')
        self.s.report_error(claim['runId'],claim['runToken'],{'stage':'填写价格','product':'测试款号','message':'未找到输入框'})
        event=self.s.flow_errors()[0];iid=self.h.item(p)['id']
        self.assertEqual(event['itemId'],iid);self.assertNotEqual(event['itemId'],self.h.item(q)['id'])
        self.h.complete(claim)
        item=self.h.item(p)
        self.s.transfer.reset(iid,{'mode':'recollect','generation':item['generation'],'runId':item['resetRunId'],'requestId':'recollect'})
        event=self.s.flow_errors()[0];self.assertEqual(event['itemId'],iid);self.assertTrue(event['historicalGeneration'])
        with self.s._transaction() as c:c.execute('UPDATE transfer_items SET deleted=1 WHERE id=?',(iid,))
        event=self.s.flow_errors()[0];self.assertIsNone(event['itemId']);self.assertTrue(event['recordReason'])
        self.h.h.h.login('other');self.assertEqual(self.s.flow_errors(),[]);self.assertEqual(history.read(self.s.transfer)['batches'],[])
        with self.assertRaises(APIError):history.read(self.s.transfer,r['batchId'])

    def test_collection_restore_timeout_and_restart(self):
        item=self.s.transfer.submit({'links':['https://v.douyin.com/new/'],'requestId':'new'})['items'][0]
        r=bulk_publish.execute(self.s.transfer,self.h.request([item['id']]))
        self.assertEqual(self.batch(r)['counts'],{'collecting':1})
        self.s.cloud_imports.poll_one();self.assertEqual(self.batch(r)['counts'],{'waiting_claim':1})
        claim=self.s.claim('p4')
        with self.s._transaction() as c:c.execute("UPDATE runs SET status='timeout_waiting_exit' WHERE id=?",(claim['runId'],))
        self.assertEqual(self.batch(r)['counts'],{'timeout':1})
        restart=Scheduler(self.h.h.h.root);restart.media.kick=lambda:None;restart.cloud_imports.kick=lambda:None
        try:self.assertEqual(history.read(restart.transfer,r['batchId']),self.batch(r))
        finally:restart.stop_dispatch()
        self.h.complete(claim)
        p=self.s.links.get(self.s.transfer.state()['items'][0]['product_id'])
        self.s.media.enqueue('1','cleanup',{},'cleanup');self.s.media.run_one()
        restored=self.h.run_bulk([p]);self.assertEqual(self.batch(restored)['counts'],{'restoring':1})
        self.s.media.run_one();self.s.advance_queue();self.assertEqual(self.batch(restored)['counts'],{'waiting_claim':1})

    def test_empty_categories_timestamp_http_and_history_migration(self):
        p=self.h.product();item=self.h.item(p);self.assertTrue(item['created_at'])
        r=self.h.run_bulk([p]);server=Server(('127.0.0.1',0),self.s)
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            with urlopen(f'http://127.0.0.1:{server.server_port}/api/v1/transfer/listing-batches/{r["batchId"]}') as response:
                self.assertEqual(json.load(response)['counts'],{'waiting_claim':1})
        finally:server.shutdown();server.server_close();t.join()
        with self.s._connection() as c:
            c.execute('DELETE FROM listing_members');c.execute('DELETE FROM listing_batches');c.commit()
            history.init_schema(c)
        old=self.batch(r);self.assertTrue(old['historical']);self.assertEqual(old['total'],1)

    def test_signal_failure_and_cancel_pending_intent(self):
        from unittest.mock import patch
        p=self.h.product()
        with patch.object(self.s,'_publish_signal',side_effect=PermissionError('signal locked')):
            r=self.h.run_bulk([p])
        self.assertEqual(r['items'][0]['status'],'signal_failed')
        self.assertEqual(self.batch(r)['counts'],{'waiting_retry':1})
        self.assertEqual(self.batch(r)['items'][0]['attempts'][0]['status'],'signal_failed')
        self.s.advance_queue(now_local()+timedelta(seconds=11));self.assertEqual(self.batch(r)['counts'],{'waiting_claim':1})
        item=self.h.item(p)
        bulk_publish.cancel_items(self.s.transfer,{'requestId':'cancel','items':[{'itemId':item['id'],'generation':item['generation'],'runId':item['cancelListingRunId']}]})
        self.assertEqual(self.batch(r)['counts'],{'cancelled':1})

    def test_legacy_backfill_uses_run_evidence_not_current_product(self):
        p=self.h.product();r=self.h.run_bulk([p]);claim=self.s.claim('p4');self.h.complete(claim,True)
        with self.s._connection() as c:
            c.execute('DELETE FROM listing_members');c.execute('DELETE FROM listing_batches')
            c.execute('DELETE FROM bulk_publish_intents')
            c.execute('UPDATE transfer_items SET generation=generation+1');c.commit()
            history.init_schema(c)
        self.assertEqual(self.batch(r)['counts'],{'success':1})
        item=self.s.transfer.submit({'links':['https://v.douyin.com/unknown/'],'requestId':'unknown'})['items'][0]
        self.h.counter+=1;r=bulk_publish.execute(self.s.transfer,self.h.request([item['id']]))
        with self.s._connection() as c:
            c.execute('DELETE FROM listing_members WHERE batch_id=?',(r['batchId'],))
            c.execute('DELETE FROM listing_batches WHERE id=?',(r['batchId'],))
            c.execute('DELETE FROM bulk_publish_intents');c.commit();history.init_schema(c)
        self.assertEqual(self.batch(r)['counts'],{'incomplete':1})

    def test_collection_alias_tracks_actual_run_or_previous_success(self):
        p=self.h.product()
        item=self.s.transfer.submit({'links':['https://v.douyin.com/alias-new/'],'requestId':'alias-new'})['items'][0]
        r=bulk_publish.execute(self.s.transfer,self.h.request([item['id']]))
        self.s.cloud_imports.poll_one()
        self.assertEqual(self.batch(r)['counts'],{'waiting_claim':1})
        claim=self.s.claim('p4');self.assertEqual(self.batch(r)['items'][0]['runId'],claim['runId'])
        self.h.complete(claim,True)
        self.assertEqual(self.batch(r)['counts'],{'success':1})
        item=self.s.transfer.submit({'links':['https://v.douyin.com/alias-success/'],'requestId':'alias-success'})['items'][0]
        self.h.counter+=1;r=bulk_publish.execute(self.s.transfer,self.h.request([item['id']]))
        self.s.cloud_imports.poll_one()
        self.assertEqual(self.batch(r)['counts'],{'skipped':1})


if __name__=='__main__':unittest.main()
