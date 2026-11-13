import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

import test_desktop as fixtures
from cloud_product import convert_result
from main import APIError, Scheduler, Server
from phonecase import encode, prepare
from price_groups import with_price_groups


class PricingRules(unittest.TestCase):
    def document(self, rows, dims=None, sort=False, rule='color-max-v1', adjustment='2'):
        sample = fixtures.sample()
        sample['prices'] = {'dims': dims or ['颜色', '机型'], 'rows': rows}
        source = convert_result(sample)
        return {'source':source, 'originalSource':copy.deepcopy(source), 'materials':[],
                'pricing':{'adjustment':adjustment}, 'target':{'stock':7},
                'pricingRuleVersion':rule, 'sortModelsDescending':sort}

    def prepared(self, rows, **kwargs):
        return prepare(self.document(rows, **kwargs), Path(tempfile.gettempdir()))[0]

    def test_color_max_missing_rounding_negative_and_source_preserved(self):
        rows = [{'specs':[c,m], 'price':p} for c,m,p in [
            ('黑','iPhone 9','20'), ('白','iPhone 9','5.005'),
            ('黑','iPhone 17','28.005'), ('黑','iPhone 16',None),
            ('白','iPhone 17',None), ('透明','iPhone 17',None)]]
        for adjustment, expected in [('2',['30.01','7.01','30.01','30.01','7.01',None]),
                                     ('-30',['-2.00','-25.00','-2.00','-2.00','-25.00',None]),
                                     ('0',['28.01','5.01','28.01','28.01','5.01',None])]:
            doc = self.prepared(rows, adjustment=adjustment)
            self.assertEqual([r['salePrice'] for r in doc['skuRows']], expected)
            self.assertEqual([r['sourcePrice'] for r in doc['skuRows']], [r['price'] for r in rows])
            self.assertEqual(doc['resolved']['variants'], doc['skuRows'])

    def test_legacy_unknown_extra_dimensions_and_equal_prices(self):
        rows = [{'specs':['黑','iPhone 9'],'price':'20'}, {'specs':['黑','iPhone 17'],'price':'28'}]
        for kwargs in ({'rule':'legacy'}, {'dims':['款式','容量']}):
            self.assertEqual([r['salePrice'] for r in self.prepared(rows,**kwargs)['skuRows']], ['22.00','30.00'])
        extra = [dict(r,specs=r['specs']+['大']) for r in rows]
        self.assertEqual([r['salePrice'] for r in self.prepared(extra,dims=['颜色','机型','尺寸'])['skuRows']], ['22.00','30.00'])
        rows[1]['price']='20'
        self.assertEqual([r['salePrice'] for r in self.prepared(rows)['skuRows']], ['22.00','22.00'])
        document=self.document(rows);document.pop('pricingRuleVersion');document.pop('sortModelsDescending')
        self.assertNotIn('modelOptions', prepare(document,Path(tempfile.gettempdir()))[0])

    def test_stable_series_order_rows_options_groups_and_identity(self):
        names=['iPhone 9','华为 60','iphone 17 Pro','IPHONE17 Pro Max','通用','华为 80','iPhone 16','其它']
        expected=['iphone 17 Pro','IPHONE17 Pro Max','iPhone 16','iPhone 9','华为 80','华为 60','通用','其它']
        rows=[{'specs':[color,name],'price':str(20+i)} for color in ('黑色','白色') for i,name in enumerate(names)]
        before=self.prepared(rows)
        doc=self.prepared(rows,sort=True)
        self.assertEqual(doc['modelOptions'],expected)
        self.assertNotIn('modelOptions',before)
        self.assertEqual([r['specs']['机型'] for r in before['skuRows']],names*2)
        self.assertEqual([r['specs']['机型'] for r in doc['skuRows']],expected*2)
        self.assertEqual([r['specs']['颜色'] for r in doc['skuRows']],['黑色']*8+['白色']*8)
        immutable=lambda r:(r['sourceSkuId'],r['sourcePrice'],r['imagePath'],r['specs'])
        self.assertEqual({r['id']:immutable(r) for r in before['skuRows']}, {r['id']:immutable(r) for r in doc['skuRows']})
        group=with_price_groups(doc)['priceGroups'][0]
        self.assertEqual(group['models'],expected)
        self.assertEqual(group['colors'],['黑色','白色'])
        self.assertNotIn('selectAllModels',group)
        dim=next(d for d in doc['source']['dimensions'] if d['name']=='机型')
        self.assertEqual([dim['values'][k] for k in dim['valueOrder']],expected)
        repeated=prepare(json.loads(encode(doc)),Path(tempfile.gettempdir()))[0]
        self.assertEqual(repeated,doc)

    def test_partial_model_sets_and_stock_do_not_change_max_price(self):
        rows=[{'specs':['黑','iPhone 9'],'price':'20'}, {'specs':['黑','iPhone 17'],'price':'28'},
              {'specs':['白','iPhone 9'],'price':'5'}]
        doc=self.prepared(rows,sort=True)
        doc['skuRows'][0]['stock']=0
        result=with_price_groups(doc)
        self.assertEqual([r['salePrice'] for r in result['skuRows']],['30.00','30.00','7.00'])
        self.assertTrue(all('selectAllModels' not in g for g in result['priceGroups']))


class FrozenSettings(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s
        self.s.media.kick=lambda:None
        self.h.result['params'].append({'name':'生产厂家','value':'来源厂家'})

    def tearDown(self):self.h.tearDown()

    def product(self):
        self.h.submit(confirm=True);item=self.h.collect()
        return item,self.s.links.get(item['product_id'])

    def reset(self,item,mode,key):
        latest=next(i for i in self.s.transfer.state()['items'] if i['id']==item['id'])
        return self.s.transfer.reset(item['id'],{'mode':mode,'generation':latest['generation'],
                                     'runId':latest['resetRunId'],'requestId':key})

    def test_manufacturer_frozen_common_accounts_and_recollect(self):
        self.s.transfer.save_defaults({'listingManufacturer':'  厂家甲  ','sortModelsDescending':True})
        first=self.h.submit(confirm=True)
        self.s.transfer.save_defaults({'listingManufacturer':'厂家乙','sortModelsDescending':False})
        item=self.h.collect();p=self.s.links.get(item['product_id']);doc=p['document']
        self.assertEqual(doc['categoryAttributes']['生产厂家'],'厂家甲')
        self.assertTrue(doc['sortModelsDescending'])
        self.assertEqual(doc['pricingRuleVersion'],'color-max-v1')
        changed=copy.deepcopy(doc)
        for k in ('listingManufacturer','sortModelsDescending','pricingRuleVersion'):changed.pop(k)
        p=self.s.links.save(p['id'],p['revision'],changed)
        self.assertEqual(p['document']['listingManufacturer'],'厂家甲')
        self.assertTrue(p['document']['sortModelsDescending'])
        self.s.transfer.manufacturers('厂家甲');self.s.transfer.manufacturers('厂家甲')
        self.assertEqual(self.s.transfer.manufacturers()['manufacturers'],['厂家甲'])
        self.s.transfer.manufacturers('厂家甲',True)
        self.assertEqual(self.s.transfer.manufacturers()['manufacturers'],[])
        self.assertEqual(self.s.transfer.defaults('1')['listingManufacturer'],'厂家乙')
        self.s.transfer.manufacturers('厂家甲');self.h.login('2')
        self.assertEqual(self.s.transfer.manufacturers()['manufacturers'],[])
        self.assertEqual(self.s.transfer.defaults('2')['listingManufacturer'],'')
        self.assertFalse(self.s.transfer.defaults('2')['sortModelsDescending']);self.h.login('1')
        self.assertEqual(self.h.submit(confirm=True)['batchId'],first['batchId'])
        self.reset(item,'recollect','new-collect');item=self.h.collect()
        new=self.s.links.get(item['product_id'])['document']
        self.assertEqual(new['categoryAttributes']['生产厂家'],'厂家乙')
        self.assertFalse(new['sortModelsDescending'])
        self.assertEqual(self.s.links.get(p['id'])['document']['listingManufacturer'],'厂家甲')

    def test_blank_and_strict_settings_types(self):
        _,p=self.product();self.assertEqual(p['document']['categoryAttributes']['生产厂家'],'来源厂家')
        for body in ({'sortModelsDescending':'false'},{'listingManufacturer':[]},{'listingManufacturer':'x'*201}):
            with self.assertRaises(APIError):self.s.transfer.save_defaults(body)

    def test_legacy_batch_replay_pending_collect_and_republish(self):
        first=self.h.submit(confirm=True)
        with self.s._transaction() as c:
            row=c.execute('SELECT request_body FROM transfer_batches WHERE id=?',(first['batchId'],)).fetchone()
            body=json.loads(row[0])
            for k in ('listingManufacturer','sortModelsDescending','pricingRuleVersion'):body.pop(k)
            c.execute('UPDATE transfer_batches SET request_body=? WHERE id=?',(encode(body),first['batchId']))
        self.s.transfer.save_defaults({'listingManufacturer':'新厂家','sortModelsDescending':True})
        self.assertTrue(self.h.submit(confirm=True)['reused'])
        item=self.h.collect();p=self.s.links.get(item['product_id'])
        self.assertEqual([r['salePrice'] for r in p['document']['skuRows']],['17.00','25.01',None])
        self.assertEqual(p['document']['categoryAttributes']['生产厂家'],'来源厂家')
        self.assertFalse(p['document']['sortModelsDescending'])
        self.reset(item,'republish','legacy-publish')
        claim=self.s.claim('p4');doc=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(doc['skuRows'],p['document']['skuRows'])

    def test_restore_retains_original_settings_and_prices(self):
        self.s.transfer.save_defaults({'listingManufacturer':'原厂家','sortModelsDescending':True})
        item,p=self.product();p=self.s.links.confirm(p['id'],p['revision'])
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='failed' WHERE id=?",(p['id'],))
        self.s.media.enqueue('1','cleanup',{},'cleanup');self.s.media.run_one()
        self.assertTrue(self.s.media.missing(self.s.links.get(p['id'])))
        self.s.transfer.save_defaults({'listingManufacturer':'新厂家','sortModelsDescending':False,'priceAdjustment':'99'})
        self.reset(item,'republish','restore');self.s.media.run_one();self.s.advance_queue()
        after=self.s.links.get(p['id'])['document']
        for field in ('listingManufacturer','sortModelsDescending','pricingRuleVersion','categoryAttributes','skuRows','modelOptions'):
            self.assertEqual(after[field],p['document'][field])
        self.assertEqual(len(self.h.creates),1)
        self.assertEqual(self.h.count('runs'),1)

    def test_http_manufacturers_settings_detail_and_worker_consistency(self):
        server=Server(('127.0.0.1',0),self.s)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def request(path,body=None):
            data=json.dumps(body).encode() if body is not None else None
            with urlopen(Request(f'http://127.0.0.1:{server.server_address[1]}/api/v1/transfer/'+path,
                                 data=data,headers={'Content-Type':'application/json'})) as response:return json.load(response)
        try:
            self.assertEqual(request('manufacturers',{'name':'接口厂家'})['manufacturers'],['接口厂家'])
            self.assertEqual(request('manufacturers')['manufacturers'],['接口厂家'])
            request('settings',{'listingManufacturer':'接口厂家','sortModelsDescending':True})
            _,p=self.product();self.s.transfer.publish([p['id']]);claim=self.s.claim('p4')
            detail=request('products/'+p['id'])['document']
            worker=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
            for field in ('skuRows','modelOptions','categoryAttributes','priceGroups'):
                self.assertEqual(worker[field],detail[field])
            self.assertEqual(detail['categoryAttributes']['生产厂家'],'接口厂家')
            self.assertEqual(request('manufacturers',{'name':'接口厂家','remove':True})['manufacturers'],[])
        finally:server.shutdown();server.server_close();thread.join()
        restarted=Scheduler(self.h.root)
        try:
            self.assertTrue(restarted.transfer.defaults('1')['sortModelsDescending'])
            self.assertEqual(restarted.links.get(p['id'])['document']['skuRows'],detail['skuRows'])
        finally:restarted.stop_dispatch()
