import threading
import unittest
from datetime import datetime,timedelta
from pathlib import Path
from unittest.mock import Mock,patch

import test_bulk_publish as fixtures
from main import Scheduler,APIError,now_local
import bulk_publish
import listing_history
import listing_retry


class ListingRetryTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.BulkPublishTests();self.h.setUp();self.s=self.h.s

    def tearDown(self):self.h.tearDown()

    def history(self,r):return listing_history.read(self.s.transfer,r['batchId'])

    def test_first_pass_before_retry_and_only_two_rounds(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q]);first=self.s.claim('p4')
        self.s.report_result(first['runId'],first['runToken'],{'status':'partial_failed'})
        self.assertEqual(self.history(r)['counts'],{'waiting_retry':1,'queued':1})
        self.assertTrue(self.h.item(p)['canCancelListing'])
        self.s.advance_queue(now_local()+timedelta(seconds=11));second=self.s.claim('p4')
        self.assertEqual(second['productIds'],[q['id']]);self.h.complete(second,True)
        retry=self.s.claim('p4');self.assertEqual(retry['productIds'],[p['id']])
        self.assertNotEqual(first['runId'],retry['runId']);self.assertNotEqual(first['runToken'],retry['runToken'])
        self.s.heartbeat(first['runId'],first['runToken'],{})
        self.s.report_result(first['runId'],first['runToken'],{'status':'success'})
        self.assertEqual(self.s.transfer.state()['assistant']['runId'],retry['runId'])
        self.h.complete(retry)
        history=self.history(r);self.assertEqual(history['counts'],{'listing_failed':1,'success':1})
        self.assertEqual([a['round'] for a in history['items'][0]['attempts']],[1,2])
        self.assertTrue(all(a['finished_at'] for a in history['items'][0]['attempts']))
        self.s.advance_queue(now_local()+timedelta(hours=1));self.assertEqual(self.h.h.h.count('runs'),3)

    def test_three_errors_do_not_end_internal_retries(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q]);claim=self.s.claim('p4')
        for _ in range(3):
            self.s.report_error(claim['runId'],claim['runToken'],{'message':'内部重试中的报错'})
            self.s.heartbeat(claim['runId'],claim['runToken'],{})
            self.s.advance_queue(now_local()+timedelta(minutes=1))
        self.assertEqual(self.s.transfer.state()['assistant']['runId'],claim['runId'])
        self.assertEqual(self.h.h.h.count('runs'),1)
        self.assertEqual(self.history(r)['items'][0]['status'],'running')
        self.h.complete(claim,True);self.assertEqual(self.s.claim('p4')['productIds'],[q['id']])

    def test_unclaimed_deadline_uses_first_signal_and_cleans_old(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q])
        with self.s._connection() as c:run=dict(c.execute('SELECT * FROM runs').fetchone())
        start=datetime.fromisoformat(run['created_at'])
        for seconds in (30,60,90):self.s._retry_waiting_signal(start+timedelta(seconds=seconds))
        self.s._check_timeout(start+timedelta(seconds=119));self.assertEqual(self.s.transfer.state()['assistant']['runId'],run['id'])
        with patch.object(self.s,'_active_processes',side_effect=AssertionError('must not inspect processes')):
            self.s._check_timeout(start+timedelta(seconds=120))
        self.assertIsNone(self.s.transfer.state()['assistant']['runId'])
        self.assertEqual(self.history(r)['items'][0]['status'],'waiting_retry')
        self.s.advance_queue(start+timedelta(seconds=129));self.assertIsNone(self.s.transfer.state()['assistant']['runId'])
        self.s.advance_queue(start+timedelta(seconds=131));claim=self.s.claim('p4');self.assertEqual(claim['productIds'],[q['id']])
        self.assertEqual(len(list(Path(self.s.settings()['triggerDirectories']['p4']).glob('*.signal'))),1)
        with self.s._connection() as c:self.assertEqual(c.execute('SELECT signal_retries FROM runs WHERE id=?',(run['id'],)).fetchone()[0],3)

    def test_heartbeat_timeout_and_verification_not_retried(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q]);claim=self.s.claim('p4')
        doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.s.links.product_event(claim['runId'],claim['runToken'],p['id'],{'status':'publishing','snapshotHash':doc['snapshotHash']})
        with self.s._connection() as c:stamp=c.execute('SELECT last_heartbeat_at FROM runs WHERE id=?',(claim['runId'],)).fetchone()[0]
        start=datetime.fromisoformat(stamp)
        self.s._check_timeout(start+timedelta(seconds=599));self.assertEqual(self.s.transfer.state()['assistant']['runId'],claim['runId'])
        self.s._check_timeout(start+timedelta(seconds=600));self.s.advance_queue(start+timedelta(seconds=611))
        self.assertEqual(self.s.claim('p4')['productIds'],[q['id']])
        self.assertEqual(self.s.links.get(p['id'])['state'],'pending_verification')
        self.assertEqual(self.history(r)['items'][0]['status'],'verification')
        self.assertEqual(len(self.history(r)['items'][0]['attempts']),1)

    def test_signal_failure_does_not_block_and_retry_keeps_price(self):
        p=self.h.product();self.h.h.manual(p);q=self.h.product('two')
        before=self.s.links.get(p['id'])['document']
        with patch.object(self.s,'_publish_signal',side_effect=PermissionError('test folder locked')):
            r=self.h.run_bulk([p,q])
        self.assertEqual(r['items'][0]['status'],'signal_failed')
        self.assertEqual(self.history(r)['items'][0]['attempts'][0]['status'],'signal_failed')
        self.s.advance_queue(now_local()+timedelta(seconds=11));claim=self.s.claim('p4');self.assertEqual(claim['productIds'],[q['id']])
        self.h.complete(claim,True);retry=self.s.claim('p4');self.assertEqual(retry['productIds'],[p['id']])
        self.assertEqual(self.s.links.products(retry['runId'],retry['runToken'])['products'][0]['skuRows'],before['skuRows'])
        self.assertEqual(len(self.h.h.h.creates),2)

    def test_cancel_waiting_retry_prevents_second_round(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q]);claim=self.s.claim('p4')
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'partial_failed'})
        item=self.h.item(p)
        bulk_publish.cancel_items(self.s.transfer,{'requestId':'cancel-retry','items':[{'itemId':item['id'],'generation':item['generation'],'runId':item['cancelListingRunId']}]})
        self.s.advance_queue(now_local()+timedelta(seconds=11));self.h.complete(self.s.claim('p4'),True)
        self.assertEqual(self.history(r)['counts'],{'cancelled':1,'success':1});self.assertEqual(self.h.h.h.count('runs'),2)

    def test_manual_retry_idempotent_stale_guard_and_restart(self):
        p=self.h.product();r=self.h.run_bulk([p]);item=self.h.item(p)
        body={'requestId':'manual','generation':item['generation'],'runId':item['retryTriggerRunId']}
        results=[]
        threads=[threading.Thread(target=lambda:results.append(listing_retry.manual(self.s.transfer,item['id'],body))) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(len(results),2);self.assertEqual(results[0],results[1]);self.assertEqual(self.h.h.h.count('runs'),2)
        self.assertEqual(self.history(r)['counts'],{'cancelled':1})
        with self.assertRaises(APIError):listing_retry.manual(self.s.transfer,item['id'],dict(body,requestId='stale'))
        restart=Scheduler(self.h.h.h.root);restart.cloud_imports.kick=lambda:None;restart.media.kick=lambda:None
        try:self.assertEqual(listing_retry.manual(restart.transfer,item['id'],body),results[0])
        finally:restart.stop_dispatch()

    def test_restart_preserves_pending_retry_and_shutdown_waits(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q])
        self.s.auto_shutdown.execute=Mock();self.s.auto_shutdown.set(True)
        claim=self.s.claim('p4');self.s.report_result(claim['runId'],claim['runToken'],{'status':'partial_failed'})
        self.s.auto_shutdown.tick();self.assertIsNone(self.s.auto_shutdown.deadline)
        restart=Scheduler(self.h.h.h.root);restart.cloud_imports.kick=lambda:None;restart.media.kick=lambda:None
        try:
            restart.advance_queue(now_local()+timedelta(seconds=11));second=restart.claim('p4')
            restart.report_result(second['runId'],second['runToken'],{'status':'success'})
            restart.advance_queue(now_local()+timedelta(seconds=11));retry=restart.claim('p4')
            self.assertEqual(retry['productIds'],[p['id']]);self.assertEqual(restart.transfer.state()['items'][-1]['generation'],3)
            self.assertFalse(restart.auto_shutdown.enabled)
        finally:restart.stop_dispatch()

    def test_expired_recovery_does_not_resignal_and_claimed_timeout_retries(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q])
        with self.s._connection() as c:run=dict(c.execute('SELECT * FROM runs').fetchone())
        start=datetime.fromisoformat(run['created_at'])
        with patch.object(self.s,'_publish_signal',side_effect=AssertionError('expired signal')),patch.object(self.s,'_rename_signal',side_effect=AssertionError('expired signal')):
            self.s._retry_waiting_signal(start+timedelta(seconds=120),force=True)
        claim=self.s.claim('p4')
        with self.assertRaises(APIError):self.s.confirm_exited(claim['runId'])
        self.s._check_timeout(now_local()+timedelta(seconds=601))
        self.assertEqual(self.history(r)['items'][0]['status'],'waiting_retry')
        self.assertIn('10 分钟',self.history(r)['items'][0]['message'])
        self.s.advance_queue(now_local()+timedelta(seconds=612));self.h.complete(self.s.claim('p4'),True)
        self.assertEqual(self.s.claim('p4')['productIds'],[p['id']])

    def test_resignal_failure_and_second_failure_are_bounded(self):
        p=self.h.product();r=self.h.run_bulk([p])
        with self.s._connection() as c:run=dict(c.execute('SELECT * FROM runs').fetchone())
        at=datetime.fromisoformat(run['created_at'])+timedelta(seconds=30)
        with patch.object(self.s,'_rename_signal',side_effect=PermissionError('rename locked')):
            self.s._retry_waiting_signal(at)
        self.assertEqual(self.history(r)['counts'],{'waiting_retry':1})
        with patch.object(self.s,'_publish_signal',side_effect=PermissionError('folder locked')):
            self.s.advance_queue(at+timedelta(seconds=11))
        self.s.advance_queue(at+timedelta(hours=1))
        self.assertEqual(self.history(r)['counts'],{'signal_failed':1})
        self.assertEqual(self.h.h.h.count('runs'),2)
        self.assertIn('folder locked',self.history(r)['items'][0]['message'])

    def test_manual_lost_response_and_account_isolation(self):
        p=self.h.product();self.h.run_bulk([p]);item=self.h.item(p)
        body={'requestId':'lost','generation':item['generation'],'runId':item['retryTriggerRunId']}
        execute=bulk_publish.execute
        def lost(*args):
            execute(*args)
            raise ConnectionError('response lost after commit')
        with patch.object(bulk_publish,'execute',side_effect=lost):
            with self.assertRaises(ConnectionError):listing_retry.manual(self.s.transfer,item['id'],body)
        result=listing_retry.manual(self.s.transfer,item['id'],body)
        self.assertEqual(self.h.h.h.count('runs'),2)
        self.assertEqual(result,listing_retry.manual(self.s.transfer,item['id'],body))
        self.h.h.h.login('other')
        with self.assertRaises(APIError):listing_retry.manual(self.s.transfer,item['id'],body)

    def test_deleted_first_round_member_does_not_block_supplemental(self):
        p=self.h.product();q=self.h.product('two');r=self.h.run_bulk([p,q]);claim=self.s.claim('p4')
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'partial_failed'})
        item=self.h.item(q)
        with self.s._transaction() as c:
            c.execute("UPDATE transfer_items SET deleted=1 WHERE id=?",(item['id'],))
            bulk_publish.end_batch(self.s,c,q)
        self.s.advance_queue(now_local()+timedelta(seconds=11))
        self.assertEqual(self.s.claim('p4')['productIds'],[p['id']])
        self.assertEqual(self.history(r)['items'][1]['status'],'cancelled')


if __name__=='__main__':unittest.main()
