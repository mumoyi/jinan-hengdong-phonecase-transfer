import copy
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import test_desktop as fixtures
from main import APIError, Scheduler, Server
from manual_prices import preview, save_prices, style_summary
from phonecase import digest, encode, prepare


class ManualPriceTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s
        self.s.media.kick=lambda:None

    def tearDown(self):self.h.tearDown()

    def product(self,key='one',confirm=True):
        self.h.result=fixtures.sample(key)
        self.h.submit(confirm=confirm,key=key,url='https://v.douyin.com/'+key+'/')
        item=self.h.collect();return self.s.links.get(item['product_id'])

    def load(self,p):return preview(self.s.transfer,{'productIds':[p['id']]})['items'][0]

    def change(self,p,prices=None,action='set'):
        data=self.load(p)
        changes=[{'styleId':s['id'],'action':action,**({'price':(prices or {}).get(s['name'],'30')} if action=='set' else {})} for s in data['styles'] if prices is None or s['name'] in prices]
        return {'productId':p['id'],'revision':data['revision'],'generation':data['generation'],'changes':changes}

    def save(self,items,mode='overwrite',key='save'):
        return save_prices(self.s.transfer,{'items':items,'mode':mode,'requestId':key})

    def doc(self,p):return self.s.links.get(p['id'])['document']

    def reset(self,p,mode,key):
        item=next(i for i in self.s.transfer.state()['items'] if i['product_id']==p['id'])
        return self.s.transfer.reset(item['id'],{'mode':mode,'generation':item['generation'],'runId':item['resetRunId'],'requestId':key})

    def test_styles_ranges_image_identity_and_distinct_prices(self):
        self.s.transfer.save_defaults({'sortModelsDescending':True})
        p=self.product();data=self.load(p);self.assertTrue(data['canSetPrice']);self.assertTrue(data['styleSelection'])
        black,white=data['styles'];self.assertEqual(black['sourcePrice'],{'min':'20','max':'28.005'})
        self.assertEqual(black['imageId'],'sku:0');self.assertEqual(white['missingCount'],1)
        before=copy.deepcopy(p['document'])
        result=self.save([self.change(p,{'黑色':'-1.005','白色':'18.888'})])
        self.assertEqual(result['items'][0]['changedSkuCount'],3)
        doc=self.doc(p);self.assertEqual([r['salePrice'] for r in doc['skuRows']],['-1.01','-1.01','18.89'])
        with self.s._connection() as c:stored=json.loads(c.execute('SELECT document FROM link_products WHERE id=?',(p['id'],)).fetchone()[0])
        self.assertEqual(stored['resolved']['variants'],doc['skuRows'])
        for old,new in zip(before['skuRows'],doc['skuRows']):
            for field in ('id','specs','sourcePrice','imagePath','stock'):self.assertEqual(old[field],new[field])
        self.assertEqual(self.h.count('runs'),0)
        self.assertEqual(self.s.links.get(p['id'])['state'],'draft')
        self.assertEqual([s['id'] for s in self.load(p)['styles']],[s['id'] for s in data['styles']])

    def test_fill_partial_and_manual_existing_prices_and_restore(self):
        p=self.product();doc=p['document'];doc['pricingRuleVersion']='legacy'
        doc['source']['variants'][0]['sourcePrice']=None
        doc,_=prepare(doc,self.s.links.root(p['batch_id']))
        with self.s._transaction() as c:c.execute('UPDATE link_products SET document=? WHERE id=?',(encode(doc),p['id']))
        change=self.change(p);before=self.load(p)
        self.assertEqual(before['styles'][0]['missingCount'],1)
        pr=preview(self.s.transfer,{'items':[change]})['items'][0]
        self.assertEqual(pr['existingStyleCount'],1);self.assertEqual(pr['fill']['changedSkuCount'],2)
        self.save([change],mode='fill')
        self.assertEqual([r['salePrice'] for r in self.doc(p)['skuRows']],['30.00','25.01','30.00'])
        pr=preview(self.s.transfer,{'items':[self.change(p)]})['items'][0]
        self.assertEqual(pr['existingStyleCount'],2)
        self.s.transfer.save_defaults({'priceAdjustment':'100'})
        self.save([self.change(p,action='restore')],key='restore')
        self.assertEqual([r['salePrice'] for r in self.doc(p)['skuRows']],[None,'25.01',None])
        self.assertNotIn('manualPrices',self.doc(p))

    def test_no_color_whole_link_and_batch_mixed_failures(self):
        p=self.product('one');q=self.product('two')
        doc=q['document'];doc['source']['dimensions'][0]['name']='容量'
        doc,_=prepare(doc,self.s.links.root(q['batch_id']))
        with self.s._transaction() as c:c.execute('UPDATE link_products SET document=? WHERE id=?',(encode(doc),q['id']))
        data=self.load(q);self.assertFalse(data['styleSelection']);self.assertEqual(len(data['styles']),1)
        self.assertEqual(data['styles'][0]['name'],'整条链接')
        invalid={'productId':'absent','revision':1,'generation':1,'changes':[]}
        response=self.save([self.change(p),invalid,self.change(q)])['items']
        self.assertEqual([r['status'] for r in response],['saved','failed','saved'])
        self.assertTrue(all(r['salePrice']=='30.00' for r in self.doc(q)['skuRows']))
        self.assertEqual(self.h.count('runs'),0)

    def test_invalid_amounts_stale_versions_generation_and_style(self):
        p=self.product();base=self.change(p)
        for index,value in enumerate(('',None,True,'abc','NaN','Infinity','1e999')):
            change=copy.deepcopy(base);change['changes'][0]['price']=value
            r=self.save([change],key='invalid'+str(index))['items'][0]
            self.assertEqual(r['status'],'failed');self.assertEqual(self.s.links.get(p['id'])['revision'],1)
        self.save([base],key='good')
        self.assertIn('已变化',self.save([base],key='stale')['items'][0]['error'])
        bad=self.change(p);bad['generation']+=1
        self.assertIn('已变化',self.save([bad],key='generation')['items'][0]['error'])
        bad=self.change(p);bad['changes'][0]['styleId']='foreign-style'
        self.assertIn('款式',self.save([bad],key='style')['items'][0]['error'])

    def test_idempotent_concurrent_replay_restart_and_request_conflict(self):
        p=self.product();change=self.change(p);responses=[]
        threads=[threading.Thread(target=lambda:responses.append(self.save([change]))) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(responses[0],responses[1]);self.assertEqual(self.s.links.get(p['id'])['revision'],2)
        restarted=Scheduler(self.h.root)
        try:
            self.assertEqual(save_prices(restarted.transfer,{'items':[change],'mode':'overwrite','requestId':'save'}),responses[0])
        finally:restarted.stop_dispatch()
        with self.assertRaises(APIError):self.save([change],mode='fill')
        self.h.login('other');self.assertIn('不存在',self.save([change])['items'][0]['error'])
        self.assertIn('不存在',self.load(p)['error'])

    def test_interrupted_batch_resumes_without_double_update(self):
        p=self.product('one');q=self.product('two');items=[self.change(p),self.change(q)]
        from manual_prices import read_product
        def fail_second(service,c,owner,pid):
            if pid==q['id']:raise OSError('simulated interruption')
            return read_product(service,c,owner,pid)
        with patch('manual_prices.read_product',side_effect=fail_second):
            with self.assertRaises(OSError):self.save(items)
        self.assertEqual(self.s.links.get(p['id'])['revision'],2)
        result=self.save(items);self.assertTrue(all(r['status']=='saved' for r in result['items']))
        self.assertEqual(self.s.links.get(p['id'])['revision'],2);self.assertEqual(self.s.links.get(q['id'])['revision'],2)

    def test_states_active_runs_and_public_missing_count(self):
        p=self.product();self.assertEqual(self.s.transfer.state()['items'][0]['missingPriceCount'],1)
        for state in ('success','publishing','pending_verification','queued','claimed'):
            with self.s._transaction() as c:c.execute('UPDATE link_products SET state=? WHERE id=?',(state,p['id']))
            self.assertFalse(self.load(p)['canSetPrice'])
            self.assertEqual(self.save([self.change(p)],key=state)['items'][0]['status'],'failed')
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='draft' WHERE id=?",(p['id'],))
        self.s.media.set_state(p['id'],'restoring','恢复中')
        self.assertFalse(self.load(p)['canSetPrice']);self.s.media.set_state(p['id'],'available','')
        self.s.transfer.publish([p['id']])
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='failed' WHERE id=?",(p['id'],))
        self.assertIn('取消',self.load(p)['priceEditReason'])

    def test_dispatch_after_preview_rejects_save_and_missing_does_not_block(self):
        p=self.product();change=self.change(p);self.s.transfer.publish([p['id']])
        result=self.save([change]);self.assertEqual(result['items'][0]['status'],'failed')
        self.assertNotIn('manualPrices',self.doc(p));self.assertEqual(self.h.count('runs'),1)
        claim=self.s.claim('p4');self.assertEqual(claim['action'],'run')
        self.assertIsNone(self.s.links.products(claim['runId'],claim['runToken'])['products'][0]['skuRows'][2]['salePrice'])

    def test_frozen_confirmation_worker_and_existing_save_cannot_erase_manual(self):
        p=self.product();self.save([self.change(p)])
        row=self.s.links.get(p['id']);edited=copy.deepcopy(row['document']);edited.pop('manualPrices')
        self.s.links.save(p['id'],row['revision'],edited)
        self.s.transfer.publish([p['id']]);claim=self.s.claim('p4')
        doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertTrue(all(r['salePrice']=='30.00' for r in doc['skuRows']))
        self.assertTrue(all(g['salePrice']=='30.00' for g in doc['priceGroups']))
        self.assertEqual(doc['priceSummary']['missingPriceCount'],0)

    def test_confirmed_failed_cancelled_hash_and_republish(self):
        for state in ('confirmed','failed','cancelled'):
            p=self.product(state);p=self.s.links.confirm(p['id'],p['revision'])
            with self.s._transaction() as c:c.execute('UPDATE link_products SET state=? WHERE id=?',(state,p['id']))
            self.save([self.change(p)],key=state)
            row=self.s.links.get(p['id']);self.assertEqual(row['state'],state)
            self.assertEqual(row['snapshot_hash'],digest(row['document']))
            self.assertEqual(self.h.count('runs'),0)
        self.reset(p,'republish','retry');self.assertEqual(self.h.count('runs'),1)
        self.assertTrue(all(r['salePrice']=='30.00' for r in self.doc(p)['skuRows']))

    def test_image_restore_retains_manual_and_recollect_clears(self):
        p=self.product();self.save([self.change(p)]);p=self.s.links.get(p['id'])
        self.s.links.confirm(p['id'],p['revision'])
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='failed' WHERE id=?",(p['id'],))
        self.s.media.enqueue('1','cleanup',{},'cleanup');self.s.media.run_one()
        self.assertTrue(self.s.media.missing(self.s.links.get(p['id'])))
        self.reset(p,'republish','restore');self.s.media.run_one();self.s.advance_queue()
        self.assertEqual(self.doc(p)['manualPrices'],p['document']['manualPrices'])
        self.reset(p,'recollect','recollect');self.h.collect()
        new=self.s.links.get(self.s.transfer.state()['items'][0]['product_id'])
        self.assertNotIn('manualPrices',new['document']);self.assertEqual(new['document']['skuRows'][0]['salePrice'],'28.01')
        self.assertEqual(self.doc(p)['manualPrices'],p['document']['manualPrices'])

    def test_http_preview_save_and_detail(self):
        p=self.product();server=Server(('127.0.0.1',0),self.s);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def request(path,body=None):
            with urlopen(Request(f'http://127.0.0.1:{server.server_address[1]}/api/v1/transfer/'+path,
                                 data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json'})) as r:return json.load(r)
        try:
            pr=request('prices/preview',{'items':[self.change(p)]});self.assertEqual(pr['items'][0]['existingStyleCount'],1)
            r=request('prices/save',{'items':[self.change(p)],'mode':'fill','requestId':'http'})
            self.assertEqual(r['items'][0]['changedSkuCount'],1)
            d=request('products/'+p['id'])['document'];self.assertEqual(d['priceSummary']['missingPriceCount'],0)
            self.assertEqual(d['skuRows'][2]['salePrice'],'30.00')
            self.assertEqual(request('state')['items'][0]['missingPriceCount'],0)
        finally:server.shutdown();server.server_close();thread.join()
