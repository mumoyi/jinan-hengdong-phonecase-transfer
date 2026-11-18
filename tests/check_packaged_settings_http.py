"""Exercise the packaged HTTP server using an isolated local account and images."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import Request, urlopen
import uuid

root=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(root/'desktop'),str(root/'tests')]
from main import Scheduler
from desktop_launcher import stop_service
from cloud_product import convert_result
from phonecase import encode
from test_desktop import sample
from test_tmall_transfer import sample as tmall_sample
from PIL import Image

parser=argparse.ArgumentParser();parser.add_argument('exe',type=Path);parser.add_argument('data',type=Path);args=parser.parse_args()
data=args.data.resolve();data.mkdir(parents=True,exist_ok=False)
s=Scheduler(data);s.cloud_imports.save_config({'access_token':'isolated-local-fixture','user':{'id':'fixture','username':'打包验收'}})
s.transfer.save_defaults({'confirmBeforePublish':True,'priceAdjustment':'2','stock':10,'listingBrand':'初始品牌','tmallDefaultPrice':'20'})
image=data/'fixture.jpg';Image.new('RGB',(80,80),'blue').save(image)
products=[]
for source in (sample(),tmall_sample()):
    iid=uuid.uuid4().hex;bid='fixture-'+iid
    defaults=s.transfer.defaults('fixture')
    with s._transaction() as c:c.execute('INSERT INTO transfer_batches VALUES(?,?,?,?,?,?,?)',(bid,'fixture',iid,encode(defaults),'2.00',1,10))
    material=[{'kind':'main','index':0,'path':str(image)}]+[{'kind':'sku','index':v['index'],'path':str(image),'name':v['name']} for v in source['skus']]
    p=s.links.create(iid,convert_result(source),material,settings={**defaults,'owner':'fixture','id':iid,'adjustment':'2.00','pricingRuleVersion':'color-max-v1'})
    with s._transaction() as c:c.execute("INSERT INTO transfer_items(id,transfer_batch,owner,url,product_id,status,collection_log) VALUES(?,?,'fixture',?,?,'ready','本地模拟资料，无云端任务')",(iid,bid,source['source_url'],p['id']))
    products.append(p['id'])
s.stop_dispatch()
exe=subprocess.Popen([str(args.exe.resolve()),'--data-dir',str(data),'--port','18719','--test-shutdown'],creationflags=subprocess.CREATE_NO_WINDOW)
base='http://127.0.0.1:18719'
def request(path,body=None):
    with urlopen(Request(base+path,data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json'}),timeout=20) as r:return json.load(r)
def api(path,body=None):return request('/api/v1/transfer/'+path,body)
try:
    for _ in range(60):
        try:
            if request('/api/v1/health')['ready']:break
        except OSError:pass
        time.sleep(.25)
    else:raise AssertionError('packaged startup timeout')
    assert request('/api/v1/health')['version']=='1.0.17'
    page=urlopen(base).read().decode();assert 'recordSettings' in page and '批量修改设置' in page
    api('settings',{'priceAdjustment':'5','stock':20,'listingBrand':'现用品牌','tmallDefaultPrice':'25'})
    view=api('listing-settings/preview',{'productIds':products})['items']
    assert all(v['initial']['stock']==10 and v['defaults']['stock']==20 for v in view)
    changes=[{k:v[k] for k in ('productId','revision','generation','defaultsHash')}|{'mode':'current'} for v in view]
    body={'items':changes,'operation':'save','requestId':'packaged-save'}
    saved=api('listing-settings/save',body);assert saved==api('listing-settings/save',body)
    assert all(v['status']=='saved' for v in saved['items'])
    state=api('state');assert all(i['productState']=='draft' and i['stock']==20 for i in state['items'])
    assert not list((data/'signals').rglob('*.signal'))
    print('PACKAGED_HTTP_SAVE_REPLAY=PASS; NO_DISPATCH=PASS; CURRENT_DEFAULTS_COMPARE=PASS',flush=True)
    view=api('listing-settings/preview',{'productIds':products})['items']
    changes=[{k:v[k] for k in ('productId','revision','generation','defaultsHash')}|{'mode':'restore'} for v in view]
    assert all(i['status']=='saved' for i in api('listing-settings/save',{'items':changes,'operation':'save','requestId':'restore'})['items'])
    assert all(i['stock']==10 for i in api('state')['items'])
    view=api('listing-settings/preview',{'productIds':products})['items']
    changes=[{k:v[k] for k in ('productId','revision','generation','defaultsHash')}|{'mode':'current'} for v in view]
    body={'items':changes,'operation':'publish','requestId':'packaged-publish'}
    saved=api('listing-settings/save',body);assert saved==api('listing-settings/save',body)
    assert all(i['status']=='queued' for i in saved['items'])
    state=api('state');assert state['assistant']['triggerDirectory'].startswith(str(data))
    claim=request('/api/v1/runs/claim',{'appId':'p4'})
    assert claim['action']=='run',claim
    worker=request('/api/v1/runs/'+claim['runId']+'/products',{'runToken':claim['runToken']})['products'][0]
    detail=api('products/'+worker['productId'])['document']
    assert detail['skuRows']==worker['skuRows'] and detail['priceGroups']==worker['priceGroups']
    assert worker['skuRows'][0]['stock']==20
    print('PACKAGED_RESTORE=PASS; SERIAL_QUEUE_REPLAY=PASS; WORKER_DETAILS_MATCH=PASS; REAL_STORE_PUBLICATION=NOT_RUN',flush=True)
finally:
    stop_service(data,confirm=lambda *a,**kw:True,notify=lambda *a,**kw:None)
    exe.wait(timeout=30)
