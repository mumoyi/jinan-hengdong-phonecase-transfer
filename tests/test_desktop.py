import copy
import io
import json
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from main import Scheduler, Server, APIError, now_local
from credentials import protect, unprotect
from link_input import parse_links
from phonecase import sale_price
from price_groups import pricing_fields
from PIL import Image


def sample(pid='123'):
    return {'task_id': 1, 'title': '测试手机壳', 'source_url': 'https://v.douyin.com/a/',
            'params': [{'name':'商品ID','value':pid}, {'name':'品牌','value':'测试品牌'},
                       {'name':'材质','value':'硅胶、塑料'}, {'name':'功能','value':['防摔']}],
            'prices': {'dims':['颜色','机型'], 'rows':[
                {'specs':['黑色','iPhone 16'],'price':'20'},
                {'specs':['黑色','iPhone 17'],'price':'28.005'},
                {'specs':['白色','iPhone 16'],'price':None}]},
            'main':[{'index':0,'image_url':'/open/v1/tasks/1/images/main/0'}],
            'detail':[], 'skus':[{'index':0,'name':'黑色','image_url':'/open/v1/tasks/1/images/sku/0'}]}


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.s = Scheduler(self.root)
        self.login()
        self.s.cloud_imports.kick = lambda: None
        self.result = sample()
        self.creates = []
        self.mock_transport()
        # The signal rename is real; omit only its 2-second settling delay in unit tests.
        self.delay = patch('main.time.sleep', lambda _: None)
        self.delay.start()

    def tearDown(self):
        self.delay.stop()
        self.s.stop_dispatch()
        self.tmp.cleanup()

    def login(self, owner='1'):
        self.s.cloud_imports.save_config({'access_token':'test-token','refresh_token':'test-refresh',
                                         'user':{'id':owner,'username':'test'+owner}})

    def mock_transport(self):
        def request(path, payload=None, **kwargs):
            if path == '/open/v1/title/shorten':
                return {'title':payload['title'], 'truncated':False, 'model_used':False}
            if kwargs.get('binary'):
                data=io.BytesIO(); Image.new('RGB',(8,8),'blue').save(data,'PNG'); return data.getvalue()
            if path == '/open/v1/tasks':
                self.creates.append(payload)
                return {'task_id':1,'status':'queued'}
            if path.endswith('/result'):
                return copy.deepcopy(self.result)
            return {'task_id':1,'status':'success'}
        self.s.cloud_imports.request=request

    def submit(self, confirm=False, adjustment='-3.00', url='https://v.douyin.com/a/', key='request1'):
        return self.s.transfer.submit({'links':[url], 'priceAdjustment':adjustment,
                                      'confirmBeforePublish':confirm,'requestId':key})

    def collect(self):
        self.s.cloud_imports.poll_one()
        return self.s.transfer.state()['items'][0]

    def count(self, table):
        with self.s._connection() as c:
            return c.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]

    def test_link_separators_query_and_invalid(self):
        text='分享 https://v.douyin.com/a/?x=1&y=2#part，https://douyin.com/b;https://douyin.com/c | https://douyin.com/d\nhttps://douyin.com/e https://douyin.com/b https://unsupported.example/x https://[bad'
        result=parse_links(text)
        self.assertEqual(result['count'],5)
        self.assertEqual(result['links'][0],'https://v.douyin.com/a/?x=1&y=2#part')
        self.assertEqual(result['duplicates'],1)
        self.assertEqual(len(result['unsupported']),2)
        self.assertIn('分享',result['ignoredText'])
        self.assertEqual(parse_links('https://douyin.com/a?q=a,b;c')['links'],['https://douyin.com/a?q=a,b;c'])

    def test_collection_progress_poll_download_restart_and_confirmation(self):
        self.submit(confirm=True)
        self.assertEqual(self.s.transfer.state()['items'][0]['progressText'],'等待采集')
        original = self.s.cloud_imports.request
        cloud_status = 'queued'
        observed = []
        def request(path, payload=None, **kwargs):
            if path == '/open/v1/tasks/1':
                return {'task_id':1,'status':cloud_status}
            if kwargs.get('binary'):
                observed.append(self.s.transfer.state()['items'][0]['progressText'])
            return original(path,payload,**kwargs)
        self.s.cloud_imports.request = request
        self.s.cloud_imports.poll_one()
        item = self.s.transfer.state()['items'][0]
        self.assertEqual(item['progressText'],'等待采集')
        cloud_status = 'running'
        self.s.cloud_imports.update(item['id'],next_poll=0)
        self.s.cloud_imports.poll_one()
        self.assertEqual(self.s.transfer.state()['items'][0]['progressText'],'正在采集')
        restarted = Scheduler(self.root)
        self.assertEqual(restarted.transfer.state()['items'][0]['progressText'],'正在采集')
        restarted.stop_dispatch()
        cloud_status = 'success'
        self.s.cloud_imports.update(item['id'],next_poll=0)
        self.s.cloud_imports.poll_one()
        self.assertEqual(observed,['下载图片（0/2）','下载图片（1/2）'])
        self.assertEqual(self.s.transfer.state()['items'][0]['progressText'],'等待确认')
        self.assertEqual(self.count('runs'),0)

    def test_download_failure_retains_stage_and_recovers(self):
        self.submit(confirm=True)
        original = self.s.cloud_imports.request
        def broken(path, payload=None, **kwargs):
            if kwargs.get('binary'):raise OSError('network interrupted')
            return original(path,payload,**kwargs)
        self.s.cloud_imports.request = broken
        self.s.cloud_imports.poll_one()
        item = self.s.transfer.state()['items'][0]
        self.assertEqual(item['status'],'downloading')
        self.assertEqual(item['progressText'],'稍后重试 · 下载图片（0/2）')
        self.s.cloud_imports.request = original
        self.s.cloud_imports.update(item['id'],next_poll=0)
        self.s.cloud_imports.poll_one()
        self.assertEqual(self.s.transfer.state()['items'][0]['progressText'],'等待确认')
        self.assertEqual(len(self.creates),1)

    def test_dpapi_and_no_plaintext(self):
        value={'access_token':'secret-value','user':{'id':'1'}}
        encrypted=protect(value)
        self.assertNotIn('secret-value',encrypted)
        self.assertEqual(unprotect(encrypted),value)
        self.assertNotIn(b'test-token',self.s.db_path.read_bytes())

    def test_signed_price_rounding(self):
        for original, delta, expected in [('20','3','23.00'),('28','-3','25.00'),('1.005','0','1.01'),('2','-3','-1.00')]:
            self.assertEqual(sale_price(original,'1',delta),expected)

    def test_auto_end_to_end_and_single_active(self):
        self.submit(); item=self.collect(); pid=item['product_id']
        self.assertEqual(item['status'],'ready')
        self.assertEqual(item['productState'],'queued')
        claim=self.s.claim('p4')
        self.assertEqual(claim['action'],'run')
        self.assertEqual(claim['mode'],'link')
        self.assertEqual(self.s.claim('p4')['action'],'skip')
        args=(claim['runId'],claim['runToken'])
        doc=self.s.links.products(*args)['products'][0]
        self.assertEqual(doc['priceGroups'], pricing_fields(doc['skuRows'])['priceGroups'])
        self.assertEqual(len(doc['priceGroups']), 2)
        self.assertNotIn('priceGroups', self.s.links.get(pid)['document'])
        server = Server(('127.0.0.1', 0), self.s)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f'http://127.0.0.1:{server.server_address[1]}/api/v1/transfer/products/{pid}') as response:
                preview = json.load(response)['document']
            self.assertEqual(preview['priceGroups'], doc['priceGroups'])
        finally:
            server.shutdown(); server.server_close(); thread.join()
        self.assertEqual([x['salePrice'] for x in doc['skuRows']],['25.01','25.01',None])
        self.assertEqual(len(doc['categoryAttributes']),14)
        self.assertEqual(doc['categoryAttributes']['材质'],['硅胶','塑料'])
        self.assertEqual(doc['categoryAttributes']['品牌'],'测试品牌')
        for name,value in doc['categoryAttributes'].items():
            self.assertTrue(isinstance(value,list) if name in ('功能','材质') else value is None or isinstance(value,str))
        self.assertEqual(len(doc['skuRows']),3)  # no Cartesian expansion
        self.assertEqual(doc['skuRows'][0]['imagePath'],doc['skuRows'][1]['imagePath'])
        for paths in doc['resolved']['images'].values():
            for path in paths:
                with Image.open(path) as im: self.assertEqual(im.format,'JPEG')
        self.s.heartbeat(*args,{'stage':'填写属性'})
        self.s.links.product_event(*args,pid,{'status':'publishing','snapshotHash':doc['snapshotHash']})
        self.s.links.product_event(*args,pid,{'status':'success','snapshotHash':doc['snapshotHash'],'listingId':'listing-test'})
        self.s.report_result(*args,{'status':'success'})
        self.assertEqual(self.s.links.get(pid)['state'],'success')
        self.s.transfer.publish([pid]); self.assertEqual(self.count('runs'),1)

    def test_confirmation_snapshot_idempotency_and_restart(self):
        first=self.submit(confirm=True); item=self.collect(); pid=item['product_id']
        self.assertEqual(item['productState'],'draft'); self.assertEqual(self.count('runs'),0)
        self.assertTrue(self.submit(confirm=True)['reused'])
        with self.assertRaises(APIError): self.submit(confirm=True,adjustment='8')
        self.s.transfer.save_defaults({'priceAdjustment':'8'})
        self.submit(confirm=True,adjustment='8',url='https://douyin.com/new',key='request2')
        self.assertEqual(self.s.links.get(pid)['document']['pricing']['adjustment'],'-3.00')
        self.s=Scheduler(self.root); self.s.cloud_imports.kick=lambda:None; self.mock_transport()
        self.s.transfer.publish([pid,pid]); self.s.transfer.publish([pid])
        self.assertEqual(self.count('runs'),1); self.assertEqual(self.count('night_queue'),1)
        self.assertEqual(self.s.transfer.defaults('1')['priceAdjustment'],'8.00')

    def test_common_settings_persist_and_only_affect_new_batches(self):
        saved={'priceAdjustment':'-3.00','confirmBeforePublish':True,'stock':888,'listingBrand':'','listingManufacturer':'','sortModelsDescending':False,'tmallDefaultPrice':None,'tmallExcludedKeywords':[]}
        self.assertEqual(self.s.transfer.save_defaults(saved),saved)
        self.assertEqual(self.count('transfer_items'),0)
        self.s=Scheduler(self.root);self.s.cloud_imports.kick=lambda:None;self.mock_transport()
        self.assertEqual(self.s.transfer.defaults('1'),saved)
        payload={'links':['https://douyin.com/common-settings'],'requestId':'common-first'}
        first=self.s.transfer.submit(payload)
        item=self.collect();self.assertEqual(item['productState'],'draft')
        doc=self.s.links.get(item['product_id'])['document']
        self.assertEqual(doc['skuRows'][0]['salePrice'],'25.01')
        self.assertEqual(doc['skuRows'][0]['stock'],888)
        self.s.transfer.save_defaults({'priceAdjustment':'2.00','confirmBeforePublish':False,'stock':99})
        replay=self.s.transfer.submit(payload)
        self.assertTrue(replay['reused']);self.assertEqual(replay['batchId'],first['batchId'])
        second=self.s.transfer.submit({'links':['https://douyin.com/other-common'],'requestId':'common-second'})
        with self.s._connection() as c:
            row=c.execute('SELECT adjustment,confirm_first,stock FROM transfer_batches WHERE id=?',(second['batchId'],)).fetchone()
        self.assertEqual(tuple(row),('2.00',0,99))
        self.assertEqual(self.s.links.get(item['product_id'])['document']['skuRows'][0]['stock'],888)
        self.login('2');self.assertEqual(self.s.transfer.defaults('2')['stock'],1)

    def test_source_alias_duplicate(self):
        self.submit(); self.collect()
        self.submit(url='https://v.douyin.com/alias/',key='second'); item=self.collect()
        self.assertEqual(item['status'],'duplicate')
        self.assertEqual(self.count('link_products'),1); self.assertEqual(self.count('runs'),1)

    def test_restart_after_cloud_create_response_loss(self):
        self.submit(); original=self.s.cloud_imports.request; keys=[]
        def lost(path,payload=None,**kwargs):
            if path=='/open/v1/tasks':
                keys.append(payload['idempotency_key'])
                raise OSError('response lost after server commit')
            return original(path,payload,**kwargs)
        self.s.cloud_imports.request=lost; self.s.cloud_imports.poll_one()
        self.s=Scheduler(self.root);self.s.cloud_imports.kick=lambda:None;self.mock_transport()
        with self.s._transaction() as c: c.execute('UPDATE transfer_items SET next_poll=0')
        self.collect()
        self.assertEqual(self.creates[0]['idempotency_key'],keys[0])
        self.assertEqual(self.count('link_products'),1)
        self.assertEqual(self.count('runs'),1)

    def test_restart_between_freeze_and_enqueue(self):
        self.submit(); original=self.s.links.enqueue
        def fail(_): raise OSError('interrupted before enqueue')
        self.s.links.enqueue=fail;self.collect()
        self.assertEqual(self.count('runs'),0)
        self.s=Scheduler(self.root);self.s.cloud_imports.kick=lambda:None;self.mock_transport()
        with self.s._transaction() as c: c.execute('UPDATE transfer_items SET next_poll=0')
        self.collect();self.s.cloud_imports.poll_one()
        self.assertEqual(self.count('runs'),1);self.assertEqual(len(self.creates),1)

    def test_http_token_refresh_and_expiry_pause(self):
        from cloud_imports import CloudImports, CloudError
        class Response(io.BytesIO):
            pass
        calls=[]
        class Transport:
            def open(inner,request,timeout):
                calls.append(request)
                if request.full_url.endswith('/desktop/refresh'):
                    return Response(json.dumps({'access_token':'renewed','refresh_token':'next','user':{'id':'1','username':'test1'}}).encode())
                if request.headers.get('Authorization')!='Bearer renewed':
                    raise HTTPError(request.full_url,401,'expired',{},Response(b'{"detail":"expired"}'))
                return Response(b'{"ok":true}')
        self.s.cloud_imports.request=CloudImports.request.__get__(self.s.cloud_imports)
        with patch('cloud_imports.build_opener',return_value=Transport()):
            self.assertTrue(CloudImports.request(self.s.cloud_imports,'/open/v1/tasks')['ok'])
        self.assertEqual(len(calls),3)
        self.assertEqual(self.s.cloud_imports.config()['access_token'],'renewed')
        class Rejected:
            def open(inner,request,timeout):
                raise HTTPError(request.full_url,401,'expired',{},Response(b'{"detail":"expired"}'))
        with patch('cloud_imports.build_opener',return_value=Rejected()):
            # Bind the real request for recursive refresh calls as well.
            self.s.cloud_imports.request=CloudImports.request.__get__(self.s.cloud_imports)
            with self.assertRaises(CloudError):self.s.cloud_imports.request('/open/v1/tasks')
        self.assertFalse(self.s.cloud_imports.account_id())

    def test_multiple_confirmations_serial_and_failed_item_does_not_block(self):
        self.submit(confirm=True);first=self.collect()
        self.result=sample('456');self.submit(confirm=True,url='https://douyin.com/second',key='second');second=self.collect()
        ids=[first['product_id'],second['product_id']]
        self.s.transfer.publish(ids); self.assertEqual(self.count('runs'),1)
        claim=self.s.claim('p4');self.s.report_result(claim['runId'],claim['runToken'],{'status':'partial_failed'})
        self.s.advance_queue(now_local()+timedelta(minutes=1)); self.assertEqual(self.count('runs'),2)
        next_claim=self.s.claim('p4');self.assertEqual(next_claim['productIds'],[ids[1]])
        self.assertEqual(self.s.links.get(ids[0])['state'],'failed')

    def test_missing_images_and_price_do_not_block(self):
        self.result['main']=[]; self.result['skus']=[]
        self.submit(adjustment='-30'); item=self.collect()
        self.assertEqual(item['productState'],'queued')
        doc=self.s.links.get(item['product_id'])['document']
        self.assertEqual(doc['skuRows'][0]['salePrice'],'-2.00')
        self.assertEqual(doc['materials'],[])

    def test_download_failure_is_retryable_and_other_item_continues(self):
        self.submit(); original=self.s.cloud_imports.request
        def fail(path,payload=None,**kw):
            if kw.get('binary'): raise OSError('image download failed')
            return original(path,payload,**kw)
        self.s.cloud_imports.request=fail
        for _ in range(5):
            with self.s._transaction() as c: c.execute('UPDATE transfer_items SET next_poll=0')
            self.s.cloud_imports.poll_one()
        item=self.s.transfer.state()['items'][0]
        self.assertEqual(item['status'],'error'); self.assertEqual(self.count('runs'),0)
        self.s.cloud_imports.request=original
        self.result=sample('456'); self.submit(url='https://douyin.com/second',key='second')
        self.assertEqual(self.collect()['productState'],'queued')
        self.s.transfer.retry(item['id']); self.s.cloud_imports.poll_one()
        self.assertEqual(len(self.creates),2)  # retry resumes existing collection

    def test_accounts_do_not_take_over(self):
        self.submit(); item=self.collect(); self.login('2')
        self.assertEqual(self.s.transfer.state()['items'],[])
        self.assertEqual(self.s.claim('p4')['action'],'skip')
        with self.assertRaises(APIError): self.s.transfer.product(item['product_id'])
        self.s.cloud_imports.save_config({}); self.assertEqual(self.s.claim('p4')['action'],'skip')
        self.login(); self.assertEqual(self.s.claim('p4')['action'],'run')

    def test_lost_publish_report_requires_verification(self):
        self.submit(); item=self.collect(); pid=item['product_id']; claim=self.s.claim('p4')
        args=(claim['runId'],claim['runToken']); doc=self.s.links.products(*args)['products'][0]
        self.s.links.product_event(*args,pid,{'status':'publishing','snapshotHash':doc['snapshotHash']})
        self.s._check_timeout(now_local()+timedelta(hours=1))
        self.assertEqual(self.s.links.get(pid)['state'],'pending_verification')
        with self.assertRaises(APIError): self.s.transfer.retry(item['id'])
        self.assertIsNone(self.s.transfer.state()['assistant']['runId'])
        with self.s._connection() as c:
            self.assertEqual(c.execute('SELECT status FROM runs WHERE id=?',(claim['runId'],)).fetchone()[0],'timeout')
        self.s.links.resolve(pid,{'listingId':'found-in-store'})
        self.s.transfer.publish([pid]); self.assertEqual(self.count('runs'),1)

    def test_http_legacy_closed_and_p4_only(self):
        server=Server(('127.0.0.1',0),self.s)
        thread=threading.Thread(target=server.serve_forever);thread.start()
        base='http://127.0.0.1:'+str(server.server_port)
        try:
            with urlopen(base+'/') as r: self.assertIn('手机壳搬货'.encode(),r.read())
            settings={'priceAdjustment':'-2.555','stock':888,'confirmBeforePublish':True}
            with urlopen(Request(base+'/api/v1/transfer/settings',data=json.dumps(settings).encode(),headers={'Content-Type':'application/json'})) as r:
                saved=json.load(r)
            self.assertEqual(saved,{**settings,'priceAdjustment':'-2.56','listingBrand':'','listingManufacturer':'','sortModelsDescending':False,'tmallDefaultPrice':None,'tmallExcludedKeywords':[]})
            with urlopen(base+'/api/v1/transfer/state') as r:
                state=json.load(r)
            self.assertEqual(state['defaults'],saved)
            self.assertEqual(state['items'],[])
            for route in ['/api/v1/batches','/api/v1/config']:
                with self.assertRaises(HTTPError) as cm: urlopen(Request(base+route,data=b'{}',headers={'Content-Type':'application/json'}))
                self.assertEqual(cm.exception.code,404)
            with self.assertRaises(HTTPError) as cm:
                urlopen(Request(base+'/api/v1/runs/claim',data=b'{"appId":"p1"}',headers={'Content-Type':'application/json'}))
            self.assertEqual(cm.exception.code,404)
            with self.assertRaises(HTTPError) as cm:
                urlopen(Request(base+'/api/v1/transfer/parse',data=b'{}',headers={'Content-Type':'application/json','Origin':'http://127.0.0.1:8787'}))
            self.assertEqual(cm.exception.code,403)
        finally:
            server.shutdown();thread.join();server.server_close()

    def test_flow_errors_report_export_restart_and_account_isolation(self):
        self.submit(); self.collect(); claim=self.s.claim('p4')
        server=Server(('127.0.0.1',0),self.s)
        thread=threading.Thread(target=server.serve_forever);thread.start()
        base='http://127.0.0.1:'+str(server.server_port)
        payload={'runToken':claim['runToken'],'product':'商品款号','stage':'A6 填写属性','message':'未找到材质\n<错误原文>'}
        def post(body):
            with urlopen(Request(base+'/api/v1/runs/'+claim['runId']+'/error',data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})) as r:
                return json.load(r)
        def get(path):
            with urlopen(base+path) as r:return json.load(r)
        try:
            self.assertEqual(get('/api/v1/transfer/errors')['events'],[])
            with self.assertRaises(HTTPError) as cm:post({**payload,'runToken':'wrong-token'})
            self.assertEqual(cm.exception.code,404)
            self.assertTrue(post(payload)['accepted'])
            errors=get('/api/v1/transfer/errors')['events']
            self.assertEqual(len(errors),1)
            error=errors[0]
            self.assertEqual(error['productTitle'],'测试手机壳')
            for key in ('stage','product','message'):self.assertEqual(error['data'][key],payload[key])
            self.assertTrue(error['createdAt'])
            exported=get('/api/v1/transfer/logs')
            self.assertEqual(exported['flowErrors'],errors)
            self.assertNotIn(claim['runToken'],json.dumps(exported))
            self.assertNotIn('test-token',json.dumps(exported))
            self.assertEqual(get('/api/v1/errors?limit=1')['events'],errors)
            self.login('2')
            self.assertEqual(get('/api/v1/transfer/errors')['events'],[])
            self.assertEqual(get('/api/v1/errors')['events'],[])
            self.assertEqual(get('/api/v1/transfer/logs')['flowErrors'],[])
            self.s.cloud_imports.save_config({})
            self.assertEqual(get('/api/v1/transfer/errors')['events'],[])
            self.login()
        finally:
            server.shutdown();thread.join();server.server_close()
        restarted=Scheduler(self.root)
        self.assertEqual(restarted.flow_errors(),errors)

    def test_manual_trigger_reuses_task_after_retry_limit(self):
        self.submit();item=self.collect();pid=item['product_id']
        with self.s._transaction() as c:
            run=dict(c.execute('SELECT * FROM runs').fetchone())
            c.execute("UPDATE runs SET signal_retries=3,status='timeout_waiting_exit' WHERE id=?",(run['id'],))
        snapshot=self.s.links.get(pid)['snapshot_hash']
        self.assertTrue(self.s.transfer.state()['items'][0]['canTrigger'])
        self.assertTrue(self.s.transfer.trigger(item['id'])['accepted'])
        with self.s._connection() as c:new=dict(c.execute('SELECT * FROM runs').fetchone())
        self.assertEqual(new['id'],run['id']);self.assertEqual(self.count('runs'),1)
        self.assertNotEqual(new['trigger_file'],run['trigger_file'])
        self.assertEqual(new['signal_retries'],0)
        self.assertEqual(self.s.links.get(pid)['snapshot_hash'],snapshot)
        self.assertEqual(len(self.creates),1)
        self.assertEqual(self.s.claim('p4',run['trigger_file'])['action'],'skip')
        self.assertEqual(self.s.claim('p4',new['trigger_file'])['action'],'run')
        with self.assertRaises(APIError):self.s.transfer.trigger(item['id'])
        self.assertEqual(self.count('runs'),1)

    def test_delete_waiting_cancels_and_restore_keeps_frozen_settings(self):
        self.submit();item=self.collect();pid=item['product_id']
        old=self.s.links.get(pid)['snapshot_hash']
        self.assertTrue(self.s.transfer.remove([item['id']])['items'][0]['deleted'])
        self.assertEqual(self.s.transfer.state()['items'],[])
        self.assertEqual(list((self.s.signals_dir/'p4').glob('*.signal')),[])
        self.assertEqual(self.s.claim('p4')['action'],'skip')
        self.assertEqual(self.s.links.get(pid)['state'],'cancelled')
        self.assertTrue(self.s.transfer.remove([item['id']])['items'][0]['deleted'])
        self.assertEqual(Scheduler(self.root).transfer.state()['items'],[])
        with self.assertRaises(APIError):self.s.transfer.publish([pid])
        self.submit() # lost submission-response replay must not restore deleted record
        self.assertEqual(self.s.transfer.state()['items'],[])
        self.submit(key='new-explicit-submission',adjustment='99')
        restored=self.collect()
        self.assertEqual(restored['id'],item['id']);self.assertEqual(restored['adjustment'],'-3.00')
        self.assertEqual(self.s.links.get(pid)['snapshot_hash'],old)
        self.assertEqual(len(self.creates),1)
        self.assertEqual(self.s.claim('p4')['action'],'run')

    def test_delete_collecting_and_mixed_active_items(self):
        self.submit();pending=self.s.transfer.state()['items'][0]
        self.s.transfer.remove([pending['id']]);self.s.cloud_imports.poll_one()
        self.assertEqual(self.creates,[])
        self.submit(key='restore');first=self.collect();claim=self.s.claim('p4')
        self.result=sample('456');self.submit(url='https://douyin.com/second',key='second',confirm=True);second=self.collect()
        result=self.s.transfer.remove([first['id'],second['id']])['items']
        self.assertIn('error',result[0]);self.assertTrue(result[1]['deleted'])
        self.assertEqual([i['id'] for i in self.s.transfer.state()['items']],[first['id']])
        self.assertFalse(self.s.transfer.state()['items'][0]['canDelete'])
        self.login('2')
        self.assertIn('error',self.s.transfer.remove([first['id']])['items'][0])
        with self.assertRaises(APIError):self.s.transfer.trigger(first['id'])
        self.login()
        doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.s.links.product_event(claim['runId'],claim['runToken'],first['product_id'],{'status':'publishing','snapshotHash':doc['snapshotHash']})
        self.s.links.product_event(claim['runId'],claim['runToken'],first['product_id'],{'status':'pending_verification','snapshotHash':doc['snapshotHash']})
        self.assertIn('error',self.s.transfer.remove([first['id']])['items'][0])

    def test_delete_success_preserves_listing_and_prevents_republish(self):
        self.submit();item=self.collect();claim=self.s.claim('p4');args=(claim['runId'],claim['runToken'],item['product_id'])
        doc=self.s.links.products(*args[:2])['products'][0]
        self.s.links.product_event(*args,{'status':'publishing','snapshotHash':doc['snapshotHash']})
        self.s.links.product_event(*args,{'status':'success','snapshotHash':doc['snapshotHash'],'listingId':'listed-123'})
        self.s.report_result(*args[:2],{'status':'success'})
        self.assertTrue(self.s.transfer.remove([item['id']])['items'][0]['deleted'])
        self.assertEqual(self.s.links.get(item['product_id'])['listing_id'],'listed-123')
        self.submit(key='resubmitted')
        restored=self.s.transfer.state()['items'][0]
        self.assertEqual(restored['productState'],'success');self.assertFalse(restored['canTrigger'])
        self.s.cloud_imports.poll_one();self.assertEqual(self.count('runs'),1)

    def test_delete_first_advances_next_without_reordering_manual_trigger(self):
        self.submit();first=self.collect()
        self.result=sample('456');self.submit(url='https://douyin.com/second',key='second');second=self.collect()
        self.assertTrue(self.s.transfer.trigger(second['id'])['accepted'])
        self.assertEqual(self.count('runs'),1)
        self.s.transfer.remove([first['id']])
        claim=self.s.claim('p4');self.assertEqual(claim['productIds'],[second['product_id']])

    def test_batch_start_confirms_and_queues_serially_without_duplicate_runs(self):
        self.submit();first=self.collect()
        self.result=sample('456');self.submit(url='https://douyin.com/second',key='second',confirm=True);second=self.collect()
        ids=[first['id'],second['id']]
        result=self.s.transfer.start_items(ids+ids)
        self.assertEqual(len(result['items']),2)
        self.assertTrue(all('error' not in r for r in result['items']))
        self.s.transfer.start_items(ids)
        self.assertEqual(self.count('runs'),1)
        claim=self.s.claim('p4');self.assertEqual(claim['productIds'],[first['product_id']])
        result=self.s.transfer.start_items(ids)
        self.assertIn('error',result['items'][0]);self.assertNotIn('error',result['items'][1])
        self.assertEqual(self.count('runs'),1)
        self.s.report_result(claim['runId'],claim['runToken'],{'status':'partial_failed'})
        self.s.advance_queue(now_local()+timedelta(minutes=1))
        self.assertEqual(self.count('runs'),2)
        next_claim=self.s.claim('p4');self.assertEqual(next_claim['productIds'],[second['product_id']])

    def test_cancel_running_then_restart_without_process_check_or_stale_callbacks(self):
        self.submit();item=self.collect();claim=self.s.claim('p4')
        pid=item['product_id'];args=(claim['runId'],claim['runToken'])
        snapshot=self.s.links.get(pid)['snapshot_hash']
        self.assertTrue(self.s.transfer.state()['items'][0]['canCancel'])
        with patch.object(self.s,'_active_processes',side_effect=AssertionError('Must not inspect ShadowBot')):
            result=self.s.transfer.cancel(item['id'],claim['runId'])
        self.assertTrue(result['accepted'])
        state=self.s.transfer.state();self.assertIsNone(state['assistant']['runId'])
        row=state['items'][0];self.assertEqual(row['productState'],'cancelled')
        self.assertTrue(row['canDelete']);self.assertTrue(row['canTrigger']);self.assertFalse(row['canCancel'])
        self.assertEqual(self.s.claim('p4')['action'],'skip')
        self.assertEqual(list((self.s.signals_dir/'p4').glob('*.signal')),[])
        self.assertEqual(Scheduler(self.root).links.get(pid)['state'],'cancelled')
        self.s.transfer.trigger(item['id']);new_id=self.s.transfer.state()['assistant']['runId']
        self.assertNotEqual(new_id,claim['runId'])
        self.assertTrue(self.s.transfer.cancel(item['id'],claim['runId'])['duplicate'])
        self.assertEqual(self.s.heartbeat(*args,{})['status'],'cancelled')
        self.assertEqual(self.s.report_result(*args,{'status':'success'})['status'],'cancelled')
        with self.assertRaises(APIError):self.s.links.product_event(*args,pid,{'status':'publishing','snapshotHash':snapshot})
        self.assertEqual(self.s.transfer.state()['assistant']['runId'],new_id)
        self.assertEqual(self.s.links.get(pid)['snapshot_hash'],snapshot)
        self.assertEqual(self.s.claim('p4')['action'],'run');self.assertEqual(len(self.creates),1)

    def test_cancel_owner_isolation_and_release_next_serial_item(self):
        self.submit();first=self.collect();claim=self.s.claim('p4')
        self.result=sample('456');self.submit(url='https://douyin.com/second',key='second');second=self.collect()
        self.login('2')
        with self.assertRaises(APIError):self.s.transfer.cancel(first['id'],claim['runId'])
        self.login()
        self.s.transfer.cancel(first['id'],claim['runId'])
        next_claim=self.s.claim('p4');self.assertEqual(next_claim['productIds'],[second['product_id']])
        self.assertEqual(self.s.transfer.state()['assistant']['runId'],next_claim['runId'])

    def test_cancel_during_publication_releases_run_and_retains_uncertainty(self):
        self.submit();item=self.collect();claim=self.s.claim('p4');pid=item['product_id']
        doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.s.links.product_event(claim['runId'],claim['runToken'],pid,{'status':'publishing','snapshotHash':doc['snapshotHash']})
        self.s.transfer.cancel(item['id'],claim['runId'])
        self.assertIsNone(self.s.transfer.state()['assistant']['runId'])
        self.assertEqual(self.s.links.get(pid)['state'],'pending_verification')
        self.s.links.resolve(pid,{'listingId':'already-listed'})
        self.assertEqual(self.s.links.get(pid)['listing_id'],'already-listed')


if __name__=='__main__': unittest.main()
