import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import test_desktop as fixtures
from main import Scheduler, Server, APIError, now_local
from datetime import timedelta


class ResetTests(unittest.TestCase):
    setUp = fixtures.DesktopTests.setUp
    tearDown = fixtures.DesktopTests.tearDown
    login = fixtures.DesktopTests.login
    mock_transport = fixtures.DesktopTests.mock_transport
    submit = fixtures.DesktopTests.submit
    collect = fixtures.DesktopTests.collect
    count = fixtures.DesktopTests.count

    def item(self, item_id=None):
        return next(i for i in self.s.transfer.state()['items'] if item_id is None or i['id']==item_id)

    def payload(self, mode, key='reset-one', item=None):
        item = item or self.item()
        return {'mode':mode,'generation':item['generation'],'runId':item['resetRunId'],'requestId':key}

    def test_republish_frozen_snapshot_stale_callbacks_and_double_click(self):
        self.submit();item=self.collect();claim=self.s.claim('p4');pid=item['product_id']
        before=self.s.links.get(pid);payload=self.payload('republish')
        self.s.transfer.save_defaults({'priceAdjustment':'99','stock':9})
        with patch.object(self.s,'_active_processes',side_effect=AssertionError('No process check')):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(lambda _:self.s.transfer.reset(item['id'],payload),range(2)))
        self.assertEqual(results[0],results[1]);self.assertEqual(self.count('transfer_resets'),1)
        self.assertEqual(self.count('runs'),2);self.assertEqual(len(self.creates),1)
        after=self.s.links.get(pid)
        self.assertEqual(after['document'],before['document']);self.assertEqual(after['snapshot_hash'],before['snapshot_hash'])
        new=self.s.claim('p4');self.assertNotEqual(new['runId'],claim['runId']);self.assertNotEqual(new['runToken'],claim['runToken'])
        args=(claim['runId'],claim['runToken'])
        self.assertEqual(self.s.heartbeat(*args,{})['status'],'cancelled')
        self.assertEqual(self.s.report_result(*args,{'status':'success'})['status'],'cancelled')
        with self.assertRaises(APIError):self.s.links.product_event(*args,pid,{'status':'publishing','snapshotHash':before['snapshot_hash']})
        self.assertEqual(self.s.transfer.state()['assistant']['runId'],new['runId'])
        with self.assertRaises(APIError):self.s.transfer.reset(item['id'],{**payload,'requestId':'stale'})
        self.assertEqual(self.item()['generation'],2)

    def test_recollect_new_settings_cache_and_canonical_alias_after_restart(self):
        self.submit();item=self.collect();claim=self.s.claim('p4');old=self.s.links.get(item['product_id'])
        old_image=Path(old['document']['resolved']['images']['main'][0])
        self.s.transfer.save_defaults({'priceAdjustment':'5','stock':77,'confirmBeforePublish':True})
        payload=self.payload('recollect');result=self.s.transfer.reset(item['id'],payload)
        self.s=Scheduler(self.root);self.s.cloud_imports.kick=lambda:None;self.mock_transport()
        self.assertEqual(self.s.transfer.reset(item['id'],payload),result)
        self.assertEqual(self.item()['status'],'queued');self.assertEqual(self.item()['product_id'],'')
        self.s.transfer.save_defaults({'priceAdjustment':'99','stock':9,'confirmBeforePublish':False})
        updated=self.collect();new=self.s.links.get(updated['product_id'])
        self.assertNotEqual(new['id'],old['id']);self.assertEqual(updated['productState'],'draft')
        self.assertEqual(new['document']['skuRows'][0]['salePrice'],'25.00')
        self.assertEqual(new['document']['skuRows'][0]['stock'],77)
        self.assertNotEqual(self.creates[-1]['idempotency_key'],item['id'])
        self.assertEqual(len(list((self.root/'link-cache').iterdir())),2)
        self.assertTrue(old_image.is_file());self.assertEqual(self.s.links.get(old['id'])['state'],'cancelled')
        self.assertEqual(self.count('runs'),1)
        self.submit(url='https://v.douyin.com/alias/',key='alias')
        alias=self.collect();self.assertEqual(alias['status'],'duplicate');self.assertEqual(alias['product_id'],new['id'])
        with self.assertRaises(APIError):self.s.links.products(claim['runId'],claim['runToken'])

    def test_recollect_auto_and_interrupted_create_does_not_repeat_collection(self):
        self.submit(confirm=True);item=self.collect()
        self.s.transfer.save_defaults({'priceAdjustment':'2','confirmBeforePublish':False})
        self.s.transfer.reset(item['id'],self.payload('recollect'))
        original=self.s.cloud_imports.request;keys=[]
        def lost(path,payload=None,**kw):
            if path=='/open/v1/tasks':
                keys.append(payload['idempotency_key'])
                if len(keys)==1:raise OSError('response lost')
            return original(path,payload,**kw)
        self.s.cloud_imports.request=lost
        self.s.cloud_imports.poll_one();self.s.cloud_imports.update(item['id'],next_poll=0)
        self.s.cloud_imports.poll_one()
        self.assertEqual(keys[0],keys[1]);self.assertNotEqual(keys[0],item['id'])
        self.assertEqual(self.item()['productState'],'queued');self.assertEqual(self.count('runs'),1)

    def test_publishing_success_and_unverified_block_reset(self):
        self.submit();item=self.collect();claim=self.s.claim('p4');args=(claim['runId'],claim['runToken'])
        doc=self.s.links.products(*args)['products'][0]
        self.s.links.product_event(*args,item['product_id'],{'status':'publishing','snapshotHash':doc['snapshotHash']})
        for mode in ('recollect','republish'):
            with self.assertRaises(APIError):self.s.transfer.reset(item['id'],self.payload(mode))
        self.s.transfer.cancel(item['id'],claim['runId']);self.assertEqual(self.item()['resetModes'],[])
        self.s.links.resolve(item['product_id'],{'verifiedAbsent':True})
        self.assertIn('republish',self.item()['resetModes'])
        self.s.transfer.reset(item['id'],self.payload('republish'))
        fresh=self.s.claim('p4');args=(fresh['runId'],fresh['runToken'])
        self.s.links.product_event(*args,item['product_id'],{'status':'publishing','snapshotHash':doc['snapshotHash']})
        self.s.links.product_event(*args,item['product_id'],{'status':'success','snapshotHash':doc['snapshotHash'],'listingId':'listed'})
        self.assertEqual(self.item()['resetModes'],[])
        for mode in ('recollect','republish'):
            with self.assertRaises(APIError):self.s.transfer.reset(item['id'],self.payload(mode,'success-'+mode))

    def test_mixed_submit_owner_isolation_and_http_reset(self):
        self.submit();item=self.collect();payload=self.payload('recollect')
        response=self.s.transfer.submit({'links':[item['url'],'https://douyin.com/new'],'requestId':'mixed'})
        self.assertEqual([i['submission'] for i in response['items']],['existing','new'])
        replay=self.s.transfer.submit({'links':[item['url'],'https://douyin.com/new'],'requestId':'mixed'})
        self.assertTrue(all(i['submission']=='existing' for i in replay['items']))
        self.login('2')
        with self.assertRaises(APIError):self.s.transfer.reset(item['id'],payload)
        self.login()
        server=Server(('127.0.0.1',0),self.s);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            req=Request(f'http://127.0.0.1:{server.server_port}/api/v1/transfer/items/{item["id"]}/reset',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
            with urlopen(req) as r:self.assertEqual(json.load(r)['generation'],2)
            with urlopen(req) as r:self.assertEqual(json.load(r)['generation'],2)
        finally:server.shutdown();server.server_close();thread.join()

    def test_atomic_failure_and_fifo(self):
        self.submit();first=self.collect();self.s.claim('p4')
        self.result=fixtures.sample('456');self.submit(url='https://douyin.com/second',key='second');second=self.collect()
        payload=self.payload('republish',item=self.item(first['id']))
        with patch.object(self.s.links,'enqueue_in_transaction',side_effect=RuntimeError('injected')):
            with self.assertRaises(RuntimeError):self.s.transfer.reset(first['id'],payload)
        self.assertEqual(self.item(first['id'])['generation'],1)
        self.assertEqual(self.item(first['id'])['productState'],'claimed')
        self.assertEqual(self.count('transfer_resets'),0)
        self.s.transfer.reset(first['id'],payload)
        claim=self.s.claim('p4');self.assertEqual(claim['productIds'],[second['product_id']])
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'partial_failed'})
        self.s.advance_queue(now_local()+timedelta(minutes=1))
        claim=self.s.claim('p4');self.assertEqual(claim['productIds'],[first['product_id']])

    def test_no_materials_only_recollect_and_stale_run(self):
        self.submit();item=self.item();self.assertEqual(item['resetModes'],['recollect'])
        with self.assertRaises(APIError):self.s.transfer.reset(item['id'],self.payload('republish'))
        self.collect();payload=self.payload('republish')
        self.s.transfer.cancel(item['id'],self.item()['resetRunId'])
        self.s.transfer.trigger(item['id'])
        with self.assertRaises(APIError):self.s.transfer.reset(item['id'],payload)
        self.assertEqual(self.count('transfer_resets'),0)

    def test_recollect_recovers_after_product_created_before_pointer_saved(self):
        self.submit(confirm=True);item=self.collect();old=item['product_id']
        self.s.transfer.reset(item['id'],self.payload('recollect'))
        update=self.s.cloud_imports.update
        failed=False
        def interrupted(job_id,**fields):
            nonlocal failed
            if fields.get('product_id') and not failed:
                failed=True
                raise OSError('crash before saving product pointer')
            return update(job_id,**fields)
        with patch.object(self.s.cloud_imports,'update',side_effect=interrupted):
            self.s.cloud_imports.poll_one()
        self.assertEqual(self.count('link_products'),2)
        self.s.cloud_imports.update(item['id'],next_poll=0)
        self.s.cloud_imports.poll_one()
        self.assertEqual(self.count('link_products'),2)
        self.assertNotEqual(self.item()['product_id'],old)
        self.assertEqual(len(self.creates),2)

    def test_draft_explicit_republish_and_same_request_conflict(self):
        self.submit(confirm=True);item=self.collect();payload=self.payload('republish')
        self.s.transfer.reset(item['id'],payload)
        self.assertEqual(self.item()['productState'],'queued')
        self.assertEqual(self.count('runs'),1)
        with self.assertRaises(APIError):self.s.transfer.reset(item['id'],{**payload,'mode':'recollect'})


if __name__=='__main__':unittest.main()
