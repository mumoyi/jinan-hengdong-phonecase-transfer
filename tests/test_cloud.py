import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import timedelta

TEMP = tempfile.TemporaryDirectory()
os.environ['AGENT_HOME'] = TEMP.name
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cloud'))
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from app.db import init_db, SessionLocal, Base, engine
from app.models import User, Task, ApiToken, DesktopTaskRequest, utcnow
from app.api.auth import hash_password
from app.api.open_api import open_app, _hash
from app.api.tasks import create_task_core


class CloudTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client=TestClient(open_app)

    def setUp(self):
        Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
        with SessionLocal() as s:
            for name in ('alice','bob'):
                s.add(User(username=name,password_hash=hash_password('test-password'),quota_total=20))
            s.commit()

    def login(self,name='alice'):
        r=self.client.post('/desktop/login',json={'username':name,'password':'test-password'})
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    def headers(self,tokens):
        return {'Authorization':'Bearer '+tokens['access_token']}

    def test_login_refresh_rotation_logout_family(self):
        tokens=self.login(); headers=self.headers(tokens)
        self.assertEqual(self.client.get('/v1/tasks',headers=headers).status_code,200)
        fresh=self.client.post('/desktop/refresh',json={'refresh_token':tokens['refresh_token']})
        self.assertEqual(fresh.status_code,200,fresh.text)
        self.assertEqual(self.client.post('/desktop/refresh',json={'refresh_token':tokens['refresh_token']}).status_code,401)
        self.assertEqual(self.client.post('/desktop/logout',json={'refresh_token':tokens['refresh_token']}).status_code,200)
        for value in (tokens,fresh.json()):
            self.assertEqual(self.client.get('/v1/tasks',headers=self.headers(value)).status_code,401)

    def test_wrong_password_disabled_expired_and_limits(self):
        self.assertEqual(self.client.post('/desktop/login',json={'username':'alice','password':'wrong'}).status_code,401)
        tokens=self.login()
        with SessionLocal() as s:
            user=s.scalar(select(User).where(User.username=='alice')); user.quota_total=0;s.commit()
        self.assertEqual(self.client.post('/v1/tasks',headers=self.headers(tokens),json={'url':'https://douyin.com/a','idempotency_key':'a'}).status_code,403)
        with SessionLocal() as s:
            user=s.scalar(select(User).where(User.username=='alice'));user.enabled=False;s.commit()
        self.assertEqual(self.client.post('/desktop/login',json={'username':'alice','password':'test-password'}).status_code,403)
        with SessionLocal() as s:
            user=s.scalar(select(User).where(User.username=='alice'));user.enabled=True;user.expires_at=utcnow()-timedelta(days=1);s.commit()
        self.assertEqual(self.client.post('/desktop/refresh',json={'refresh_token':tokens['refresh_token']}).status_code,403)

    def test_concurrent_idempotency_and_accounts(self):
        tokens=self.login(); headers=self.headers(tokens)
        body={'url':'https://v.douyin.com/test/?a=1&b=2','idempotency_key':'request-one'}
        def submit(_): return self.client.post('/v1/tasks',json=body,headers=headers)
        with ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(submit,range(8)))
        self.assertTrue(all(r.status_code==200 for r in results),[r.text for r in results])
        ids={r.json()['task_id'] for r in results};self.assertEqual(len(ids),1)
        with SessionLocal() as s:
            self.assertEqual(s.scalar(select(func.count()).select_from(Task)),1)
            self.assertEqual(s.scalar(select(User.quota_used).where(User.username=='alice')),1)
        engine.dispose()  # replay after new database connections, not in-memory dedup
        self.assertEqual(submit(0).json()['task_id'],next(iter(ids)))
        self.assertEqual(self.client.post('/v1/tasks',json={**body,'url':'https://douyin.com/different'},headers=headers).status_code,409)
        bob=self.login('bob')
        self.assertEqual(self.client.get('/v1/tasks/'+str(next(iter(ids))),headers=self.headers(bob)).status_code,404)
        new=self.client.post('/v1/tasks',json=body,headers=self.headers(bob))
        self.assertEqual(new.status_code,200,new.text);self.assertNotIn(new.json()['task_id'],ids)

    def test_existing_website_core_and_oauth_access_compatible(self):
        with SessionLocal() as s:
            alice=s.scalar(select(User).where(User.username=='alice'))
            task=create_task_core(s,alice.id,'https://douyin.com/legacy')
            self.assertIsNotNone(task.id)
            s.add(ApiToken(token_hash=_hash('legacy-access'),kind='access',user_id=alice.id,client_id='old-client',scope='',expires_at=utcnow()+timedelta(days=1)))
            s.commit()
        r=self.client.post('/v1/tasks',headers={'Authorization':'Bearer legacy-access'},json={'url':'https://douyin.com/old-open-api'})
        self.assertEqual(r.status_code,200,r.text)
        paths=self.client.get('/openapi.json').json()['paths']
        self.assertIn('/oauth/token',paths);self.assertIn('/desktop/login',paths)

    def test_cloud_result_to_local_http_rpa_contract(self):
        import io, json, threading
        from unittest.mock import patch
        from urllib.request import Request,urlopen
        from urllib.error import HTTPError
        from PIL import Image
        from app.models import PageImage, Sku
        from app.config import MEDIA_DIR
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'desktop'))
        from main import Scheduler, Server
        with tempfile.TemporaryDirectory() as folder:
            scheduler=Scheduler(Path(folder));scheduler.cloud_imports.kick=lambda:None
            client=self.client
            class Transport:
                def open(inner,request,timeout):
                    path=request.full_url.split('/open',1)[1]
                    response=client.request(request.get_method(),path,content=request.data,headers=dict(request.header_items()))
                    if response.status_code>=400:
                        raise HTTPError(request.full_url,response.status_code,'cloud error',{},io.BytesIO(response.content))
                    return io.BytesIO(response.content)
            with patch('cloud_imports.build_opener',return_value=Transport()), patch('main.time.sleep',lambda _:None):
                scheduler.cloud_imports.login('alice','test-password')
                batch=scheduler.transfer.submit({'links':['https://douyin.com/item'],'priceAdjustment':'2.50','requestId':'bridge'})
                scheduler.cloud_imports.poll_one()  # real API creates the queued task
                with SessionLocal() as s:
                    task=s.scalar(select(Task));task.status='success';task.title='桥接测试手机壳'
                    task.params_json=json.dumps([['商品ID','bridge-product'],['材质','硅胶、塑料']])
                    task.prices_json=json.dumps({'dims':['颜色','机型'],'rows':[{'specs':['黑色','型号A'],'price':'20','stock':''}]})
                    rel=f'tasks/{task.id}/main/1.png';path=MEDIA_DIR/rel;path.parent.mkdir(parents=True,exist_ok=True);Image.new('RGB',(8,8)).save(path)
                    s.add(PageImage(task_id=task.id,kind='main',image_path=rel));s.commit()
                with scheduler._transaction() as c:c.execute('UPDATE transfer_items SET next_poll=0')
                scheduler.cloud_imports.poll_one()  # real result and image HTTP handlers
                server=Server(('127.0.0.1',0),scheduler);thread=threading.Thread(target=server.serve_forever);thread.start()
                def post(path,body):
                    req=Request('http://127.0.0.1:'+str(server.server_port)+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})
                    with urlopen(req) as response:return json.load(response)
                try:
                    claim=post('/api/v1/runs/claim',{'appId':'p4'})
                    prefix='/api/v1/runs/'+claim['runId'];auth={'runToken':claim['runToken']}
                    product=post(prefix+'/products',auth)['products'][0]
                    self.assertEqual(product['skuRows'][0]['salePrice'],'22.50')
                    self.assertEqual(product['categoryAttributes']['材质'],['硅胶','塑料'])
                    self.assertTrue(Path(product['resolved']['images']['main'][0]).exists())
                    post(prefix+'/heartbeat',{**auth,'stage':'测试填写'})
                    event=prefix+'/products/'+product['id']+'/result';body={**auth,'snapshotHash':product['snapshotHash']}
                    post(event,{**body,'status':'publishing'})
                    post(event,{**body,'status':'success','listingId':'test-listing-id'})
                    self.assertEqual(post(prefix+'/result',{**auth,'status':'success'})['status'],'success')
                finally:
                    server.shutdown();thread.join();server.server_close();scheduler.stop_dispatch()


def tearDownModule():
    engine.dispose();TEMP.cleanup()


if __name__=='__main__':unittest.main()
