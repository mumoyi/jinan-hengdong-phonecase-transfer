"""Real packaged HTTP process, isolated files and simulated worker callbacks."""
import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen

root=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(root/'desktop'),str(root/'tests')]
from desktop_launcher import stop_service
from test_listing_settings import ListingSettingsTests
from test_video_materials import mp4

parser=argparse.ArgumentParser();parser.add_argument('exe',type=Path);args=parser.parse_args()
base='http://127.0.0.1:18720'


def request(path, body=None):
    with urlopen(Request(base+path,data=json.dumps(body).encode() if body is not None else None,
                         headers={'Content-Type':'application/json'}),timeout=15) as r:return json.load(r)


def api(path,body=None): return request('/api/v1/transfer/'+path,body)


def launch(data, check):
    process=subprocess.Popen([str(args.exe.resolve()),'--data-dir',str(data),'--port','18720','--test-shutdown'],
                             creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        for _ in range(80):
            if process.poll() is not None:raise AssertionError('packaged process exited before ready')
            try:
                health=request('/api/v1/health')
                if health['ready']:break
            except OSError:pass
            time.sleep(.25)
        else:raise AssertionError('packaged startup timeout')
        assert health['version']=='1.0.24'
        check()
    finally:
        stop_service(data,confirm=lambda *a,**kw:True,notify=lambda *a,**kw:None)
        process.wait(timeout=30)
        assert process.returncode==0


def empty():
    state=api('state')
    assert not state['account']['authorized'] and not state['items'] and not state['autoShutdown']['enabled']
    print('PACKAGED_EMPTY_START=PASS; VERSION=1.0.24',flush=True)


with tempfile.TemporaryDirectory(prefix='phonecase-empty-') as folder:launch(Path(folder),empty)
fixture=ListingSettingsTests();fixture.setUp()
try:
    original=fixture.s.cloud_imports.request
    def transport(path,payload=None,**kwargs):
        if path=='/open/v1/title/shorten':return {'title':'适用苹果手机保护壳','model_used':True,'truncated':False}
        if kwargs.get('destination'):Path(kwargs['destination']).write_bytes(mp4());return
        result=original(path,payload,**kwargs)
        if path.endswith('/result') and isinstance(result,dict):
            result['title']='适用苹果手机保护壳防摔轻薄透明外观简约款' * 4
            result['video']=[{'index':0,'image_url':'/open/v1/tasks/1/images/video/0'}]
        return result
    fixture.s.cloud_imports.request=transport
    p=fixture.product('first');q=fixture.product('second');published=fixture.product('already-success')
    fixture.set_state(published,'success')
    with fixture.s._transaction() as c:
        c.execute("UPDATE transfer_items SET collection_log='隔离验收资料，不需要云端补读日志'")
    fixture.s.stop_dispatch()
    # Source fixtures skip the signal settling sleep; a real process needs real polling time.
    fixture.h.delay.stop()

    def check():
        state=api('state');ids=[i['id'] for i in state['items']]
        assert all(i['created_at'] for i in state['items'])
        view=api('items/bulk-preview',{'itemIds':ids})
        body={'items':[dict(v,mode='keep') for v in view['items']],'requestId':'packaged-batch'}
        first=api('items/bulk-publish',body);assert api('items/bulk-publish',body)==first
        bid=first['batchId'];get=lambda:api('listing-batches/'+str(bid))
        assert get()['counts']=={'waiting_claim':1,'queued':2}
        claim=request('/api/v1/runs/claim',{'appId':'p4'})
        token={'runToken':claim['runToken']};endpoint='/api/v1/runs/'+claim['runId']
        worker=request(endpoint+'/products',token)['products'][0]
        detail=api('products/'+worker['id'])['document']
        assert detail['title']==worker['title']=='适用苹果手机保护壳'
        assert detail['source']['title']==detail['titleProcessing']['originalTitle']
        assert len(detail['source']['title'])>60
        assert (Path(worker['materialDir'])/'标题.txt').read_text(encoding='utf-8-sig')==worker['title']
        assert detail['skuRows']==worker['skuRows'] and detail['priceGroups']==worker['priceGroups']
        assert detail['resolved']['videos']==worker['resolved']['videos']
        assert Path(worker['resolved']['videos'][0]).read_bytes()==mp4()
        request(endpoint+'/error',{**token,'stage':'隔离验收','product':'fixture','message':'定位测试'})
        error=api('errors')['events'][0];assert error['itemId'] in ids
        assert request(endpoint+'/result',{**token,'status':'success'})['status']=='success'
        assert get()['counts']=={'success':1,'queued':2}
        for _ in range(65):
            second=request('/api/v1/runs/claim',{'appId':'p4'})
            if second.get('action')=='run':break
            time.sleep(.25)
        else:raise AssertionError('next serial item was not dispatched')
        request('/api/v1/runs/'+second['runId']+'/result',{'runToken':second['runToken'],'status':'partial_failed'})
        assert get()['counts']=={'success':1,'waiting_retry':1,'queued':1}
        for _ in range(65):
            third=request('/api/v1/runs/claim',{'appId':'p4'})
            if third.get('action')=='run':break
            time.sleep(.25)
        else:raise AssertionError('third selected product was not dispatched')
        request('/api/v1/runs/'+third['runId']+'/result',{'runToken':third['runToken'],'status':'success'})
        assert get()['counts']=={'success':2,'waiting_retry':1}
        for _ in range(65):
            supplemental=request('/api/v1/runs/claim',{'appId':'p4'})
            if supplemental.get('action')=='run':break
            time.sleep(.25)
        else:raise AssertionError('supplemental pass was not dispatched')
        assert supplemental['productIds']==second['productIds'] and supplemental['runId']!=second['runId']
        request('/api/v1/runs/'+supplemental['runId']+'/result',{'runToken':supplemental['runToken'],'status':'partial_failed'})
        attempts=next(i['attempts'] for i in get()['items'] if i['status']=='listing_failed')
        assert [a['round'] for a in attempts]==[1,2]
        assert get()['counts']=={'success':2,'listing_failed':1}
        view=api('items/bulk-preview',{'itemIds':ids})
        retry=api('items/bulk-publish',{'items':[dict(v,mode='keep') for v in view['items']],
                    'requestId':'packaged-retry','parentBatchId':bid})
        assert api('listing-batches/'+str(retry['batchId']))['counts']=={'queued':2,'waiting_claim':1}
        request(endpoint+'/result',{**token,'status':'success'})
        assert get()['counts']=={'success':2,'listing_failed':1}
        assert api('state')['assistant']['runId']!=claim['runId']
        print('PACKAGED_PROCESSED_TITLE=PASS; PACKAGED_VIDEO_PATHS=PASS; PACKAGED_SUPPLEMENTAL_PASS=PASS; PACKAGED_BATCH_HISTORY=PASS; RUN_SUCCESS_COMPATIBILITY=PASS; SERIAL_DISPATCH=PASS; ERROR_LINK=PASS; RETRY_PARENT=PASS; OLD_RESULT_ISOLATION=PASS; WORKER_CONTRACT=PASS; REAL_STORE_PUBLICATION=NOT_RUN',flush=True)

    launch(fixture.h.root,check)
finally:fixture.tearDown()
