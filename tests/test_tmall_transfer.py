import copy
import io
import json
import threading
import unittest
from urllib.request import urlopen, Request

import test_desktop as fixtures
from cloud_product import convert_result
from link_input import parse_links
from main import APIError, Scheduler, Server
from manual_prices import preview, save_prices
from phonecase import prepare
from price_groups import with_price_groups
import spec_selection


def sample():
    value = fixtures.sample('991099806113')
    value.update(platform='tmall', prices=None, source_url='https://detail.tmall.com/item.htm?id=991099806113')
    names = ['黑色，透明,防摔', '白色', '收藏＋加购', '无图款']
    value['structured_specs'] = {'version':1, 'properties':[
        {'name':'颜色分类','values':names, 'valueIds':{names[0]:['1:2']}},
        {'name':'适用手机型号','values':['iPhone 9','iPhone 17 Pro','iPhone 17 Pro Max','通用']},
        {'name':'适用手机机型','values':['Apple/苹果']},
        {'name':'保护套质地','values':['硅胶']}],
        'skuImages':[{'index':i,'name':name,'propertyIds':['1:2'] if i==0 else []} for i,name in enumerate(names[:3])]}
    value['structured_specs']['skuImages'][0]['name']='有来源ID时不用名称猜测'
    value['skus']=[{'index':i,'name':name[:2],'image_url':f'/open/v1/tasks/1/images/sku/{i}'} for i,name in enumerate(names[:3])]
    value['params']=[p for p in value['params'] if p['name']!='材质']+[
        {'name':'工艺技术','value':'电镀'}, {'name':'生产企业','value':'来源厂家'}, {'name':'型号','value':'透明壳系列'}]
    return value


class TmallTransferTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s
        self.s.media.kick=lambda:None
        self.h.result=sample()
        self.s.transfer.save_defaults({'tmallDefaultPrice':'20.005','priceAdjustment':'100', 'confirmBeforePublish':True})

    def tearDown(self):self.h.tearDown()

    def collect(self, url=None, key='tmall'):
        self.s.transfer.submit({'links':[url or self.h.result['source_url']], 'requestId':key})
        item=self.h.collect()
        self.assertTrue(item['product_id'], item)
        return item,self.s.links.get(item['product_id'])

    def price(self,p,amount,action='set',key='price'):
        data=preview(self.s.transfer,{'productIds':[p['id']]})['items'][0]
        change={'productId':p['id'],'revision':data['revision'],'generation':data['generation'],
                'changes':[{'styleId':data['styles'][0]['id'],'action':action,'price':amount}]}
        return save_prices(self.s.transfer,{'items':[change],'mode':'overwrite','requestId':key})

    def select(self,p):
        data=spec_selection.preview(self.s.transfer,p['id'])
        return {'revision':data['revision'],'generation':data['generation'],'requestId':'spec1',
                'selected':{d['id']:d['valueOrder'][:1] for d in data['dimensions']}}

    def test_lossless_combinations_images_attributes_and_default(self):
        _,p=self.collect();doc=p['document']
        self.assertEqual(len(doc['skuRows']),12)
        self.assertEqual({r['salePrice'] for r in doc['skuRows']},{'20.01'})
        self.assertTrue(all(r['sourcePrice'] is None for r in doc['skuRows']))
        self.assertEqual({r['specs']['颜色分类'] for r in doc['skuRows']},{'黑色，透明,防摔','白色','收藏＋加购'})
        self.assertEqual(len({r['imagePath'] for r in doc['skuRows']}),3)
        self.assertEqual(doc['categoryAttributes']['工艺'],'电镀')
        self.assertEqual(doc['categoryAttributes']['材质'],['硅胶'])
        self.assertEqual(doc['categoryAttributes']['生产厂家'],'来源厂家')
        self.assertEqual(doc['categoryAttributes']['型号'],'透明壳系列')
        self.assertEqual(len(doc['categoryAttributes']),14)
        self.assertEqual(self.h.count('runs'),0)

    def test_defaults_keywords_freeze_owner_and_old_result(self):
        self.s.transfer.save_defaults({'tmallExcludedKeywords':['收藏',' 白色 ']})
        self.s.transfer.submit({'links':[self.h.result['source_url']],'requestId':'frozen'})
        self.s.transfer.save_defaults({'tmallDefaultPrice':'99','tmallExcludedKeywords':[]})
        item=self.h.collect();doc=self.s.links.get(item['product_id'])['document']
        self.assertEqual(len(doc['skuRows']),4)
        self.assertEqual(doc['tmallDefaultPrice'],'20.01')
        self.assertEqual(doc['tmallExcludedKeywords'],['收藏','白色'])
        self.h.login('2');self.assertIsNone(self.s.transfer.defaults('2')['tmallDefaultPrice'])
        self.assertEqual(self.s.transfer.defaults('2')['tmallExcludedKeywords'],[])
        with self.assertRaises(APIError):spec_selection.preview(self.s.transfer,item['product_id'])
        old=sample();old.pop('structured_specs')
        with self.assertRaisesRegex(ValueError,'重新采集'):convert_result(old)
        for invalid in (True,'NaN','infinity','abc'):
            with self.assertRaises(APIError):self.s.transfer.save_defaults({'tmallDefaultPrice':invalid})

    def test_missing_and_nonpositive_price_do_not_block_auto(self):
        self.s.transfer.save_defaults({'tmallDefaultPrice':None,'confirmBeforePublish':False})
        _,p=self.collect()
        self.assertEqual(p['state'],'queued')
        self.assertTrue(all(r['salePrice'] is None for r in p['document']['skuRows']))
        self.s.transfer.save_defaults({'tmallDefaultPrice':'-1.005'})
        self.assertEqual(self.s.transfer.defaults('1')['tmallDefaultPrice'],'-1.01')

    def test_batch_manual_override_restore_and_restart(self):
        _,p=self.collect()
        self.assertEqual(self.price(p,'25')['items'][0]['status'],'saved')
        self.s.transfer.save_defaults({'tmallDefaultPrice':'200'})
        restart=Scheduler(self.h.root)
        try:
            doc=restart.links.get(p['id'])['document']
            self.assertEqual([r['salePrice'] for r in doc['skuRows']][:4],['25.00']*4)
            self.assertEqual({g['salePrice'] for g in with_price_groups(doc)['priceGroups']},{'25.00','20.01'})
        finally:restart.stop_dispatch()
        self.price(p,None,action='restore',key='restore')
        self.assertEqual({r['salePrice'] for r in self.s.links.get(p['id'])['document']['skuRows']},{'20.01'})

    def test_spec_save_replay_stale_manual_prices_and_worker_contract(self):
        item,p=self.collect();self.price(p,'25')
        payload=self.select(p)
        first=spec_selection.save(self.s.transfer,p['id'],payload)
        self.assertEqual(first,spec_selection.save(self.s.transfer,p['id'],payload))
        with self.assertRaises(APIError):spec_selection.save(self.s.transfer,p['id'],dict(payload,requestId='stale'))
        doc=self.s.links.get(p['id'])['document']
        self.assertEqual(len(doc['skuRows']),1)
        self.assertEqual(len(prepare(doc,self.s.links.root(p['batch_id']))[0]['resolved']['images']['sku']),1)
        self.assertEqual(doc['skuRows'][0]['salePrice'],'25.00')
        self.assertEqual(len(doc['originalSource']['variants']),12)
        self.assertEqual(len(doc['materials']),5)
        self.assertEqual(self.h.count('runs'),0)
        self.s.transfer.publish([p['id']]);claim=self.s.claim('p4')
        worker=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(worker['skuRows'],doc['skuRows'])
        self.assertEqual(worker['priceGroups'],with_price_groups(doc)['priceGroups'])
        self.assertNotIn('selectAllModels',worker['priceGroups'][0])
        with self.assertRaises(APIError):spec_selection.save(self.s.transfer,p['id'],dict(payload,requestId='running'))
        self.s.links.product_event(claim['runId'],claim['runToken'],p['id'],{'status':'publishing','snapshotHash':worker['snapshotHash']})
        self.s.links.product_event(claim['runId'],claim['runToken'],p['id'],{'status':'success','listingId':'SIMULATED','snapshotHash':worker['snapshotHash']})
        self.assertFalse(spec_selection.preview(self.s.transfer,p['id'])['canEdit'])

    def test_select_then_restore_options_retains_sku_identity_and_prices(self):
        _,p=self.collect();before=p['document']
        self.price(p,'25');spec_selection.save(self.s.transfer,p['id'],self.select(p))
        data=spec_selection.preview(self.s.transfer,p['id'])
        payload={'revision':data['revision'],'generation':data['generation'],'requestId':'all',
                 'selected':{d['id']:list(d['values']) for d in data['dimensions']}}
        spec_selection.save(self.s.transfer,p['id'],payload)
        doc=self.s.links.get(p['id'])['document']
        self.assertEqual([r['id'] for r in doc['skuRows']],[r['id'] for r in before['skuRows']])
        self.assertEqual([r['imagePath'] for r in doc['skuRows']],[r['imagePath'] for r in before['skuRows']])
        self.assertEqual(doc['skuRows'][0]['salePrice'],'25.00')

    def test_sort_and_recollect_new_settings_not_old_overrides(self):
        self.s.transfer.save_defaults({'sortModelsDescending':True})
        item,p=self.collect();self.price(p,'25')
        self.assertEqual(p['document']['modelOptions'],['iPhone 17 Pro','iPhone 17 Pro Max','iPhone 9','通用'])
        self.s.transfer.save_defaults({'tmallDefaultPrice':'35','tmallExcludedKeywords':['收藏']})
        current=self.s.transfer.state()['items'][0]
        self.s.transfer.reset(item['id'],{'mode':'recollect','generation':current['generation'],'runId':current['resetRunId'],'requestId':'new'})
        item=self.h.collect();doc=self.s.links.get(item['product_id'])['document']
        self.assertEqual({r['salePrice'] for r in doc['skuRows']},{'35.00'})
        self.assertNotIn('manualPrices',doc);self.assertEqual(len(doc['skuRows']),8)
        self.assertEqual(len(self.h.creates),2)
        self.assertNotEqual(self.h.creates[0]['idempotency_key'],self.h.creates[1]['idempotency_key'])

    def test_taobao_tmall_dedup_and_same_id_douyin_is_separate(self):
        _,p=self.collect()
        self.collect('https://e.tb.cn/h.test','short')
        self.assertEqual(self.h.count('link_products'),1)
        self.h.result=fixtures.sample('991099806113')
        self.collect('https://v.douyin.com/same/','douyin')
        self.assertEqual(self.h.count('link_products'),2)
        with self.s._connection() as c:
            keys=[r[0] for r in c.execute('SELECT source_key FROM link_products')]
        self.assertEqual(set(keys),{'1:tmall:991099806113','1:douyin:991099806113'})

    def test_image_restore_preserves_default_selection_and_manual_prices(self):
        _,p=self.collect();self.price(p,'25');spec_selection.save(self.s.transfer,p['id'],self.select(p))
        p=self.s.links.get(p['id']);self.s.links.confirm(p['id'],p['revision'])
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='cancelled' WHERE id=?",(p['id'],))
        p=self.s.links.get(p['id']);before=p['document']
        from pathlib import Path
        Path(before['skuRows'][0]['imagePath']).unlink()
        self.s.transfer.publish([p['id']]);self.s.media.run_one();self.s.advance_queue()
        after=self.s.links.get(p['id'])['document']
        for key in ('selectedSpecValues','tmallDefaultPrice','manualPrices','skuRows'):
            self.assertEqual(after[key],before[key])
        self.assertEqual(self.h.count('runs'),1);self.assertEqual(len(self.h.creates),1)

    def test_mixed_excel_query_and_host_validation(self):
        from openpyxl import Workbook
        from excel_links import parse_excel
        links=['https://detail.tmall.com/item.htm?id=123&x=a,b#part','https://e.tb.cn/h.x','https://v.douyin.com/a/']
        raw='，'.join(links+links[:1]+['https://tmall.com.evil.example/x'])
        parsed=parse_links(raw);self.assertEqual(parsed['links'],links)
        self.assertEqual(parsed['duplicates'],1);self.assertEqual(len(parsed['unsupported']),1)
        w=Workbook();w.active['A1']=raw;buf=io.BytesIO();w.save(buf)
        self.assertEqual(parse_excel('mixed.xlsx',buf.getvalue())['links'],links)

    def test_specs_http_and_empty_selection(self):
        _,p=self.collect();server=Server(('127.0.0.1',0),self.s)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            url=f'http://127.0.0.1:{server.server_address[1]}/api/v1/transfer/products/{p["id"]}/specs'
            with urlopen(url) as r:self.assertTrue(json.load(r)['canEdit'])
            payload=self.select(p)
            request=Request(url,json.dumps(payload).encode(),{'Content-Type':'application/json'})
            with urlopen(request) as r:self.assertEqual(json.load(r)['skuCount'],1)
            payload['requestId']='empty';payload['revision']+=1
            payload['selected'][next(iter(payload['selected']))]=[]
            with self.assertRaises(APIError):spec_selection.save(self.s.transfer,p['id'],payload)
        finally:server.shutdown();server.server_close();thread.join()


if __name__=='__main__':unittest.main()
