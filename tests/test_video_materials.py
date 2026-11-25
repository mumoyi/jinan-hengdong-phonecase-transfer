import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import test_desktop as fixtures
from main import Scheduler
from cloud_imports import CloudImports
from video_files import validate_video


def mp4():
    def box(kind, data):return (8+len(data)).to_bytes(4,'big')+kind+data
    return box(b'ftyp',b'isom\x00\x00\x00\x00isom')+box(b'mdat',b'test-payload')+box(b'moov',b'')


class VideoMaterialsTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s;self.s.media.kick=lambda:None
        self.url='/open/v1/tasks/1/images/video/0';self.downloads=[]
        self.h.result['video']=[{'index':0,'image_url':self.url}]
        original=self.s.cloud_imports.request
        def request(path,payload=None,**kwargs):
            if kwargs.get('destination'):
                self.downloads.append(path);Path(kwargs['destination']).write_bytes(mp4());return
            return original(path,payload,**kwargs)
        self.s.cloud_imports.request=request

    def tearDown(self):self.h.tearDown()

    def collect(self):
        self.h.submit(confirm=True);item=self.h.collect()
        return self.s.links.get(item['product_id'])

    def test_download_and_worker_contract_preserve_prices_and_video(self):
        p=self.collect();doc=p['document'];video=Path(doc['resolved']['videos'][0])
        self.assertEqual(video.parent.name,'主图视频');self.assertEqual(video.suffix,'.mp4')
        self.assertEqual(video.read_bytes(),mp4());self.assertEqual(self.downloads,[self.url])
        self.assertNotIn(str(video),sum(doc['resolved']['images'].values(),[]))
        self.s.transfer.publish([p['id']]);claim=self.s.claim('p4')
        worker=self.s.links.products(claim['runId'],claim['runToken'])['products'][0]
        self.assertEqual(worker['resolved']['videos'],[str(video)])
        self.assertEqual(worker['skuRows'],doc['skuRows'])

    def test_absent_video_compatible_and_no_empty_video_directory(self):
        self.h.result.pop('video');p=self.collect()
        self.assertEqual(p['document']['resolved']['videos'],[])
        self.assertFalse((Path(p['document']['materialDir'])/'主图视频').exists())
        self.assertEqual(self.downloads,[])

    def test_tmall_uses_same_video_contract(self):
        from test_tmall_transfer import sample
        self.h.result=sample();self.h.result['video']=[{'index':0,'image_url':self.url}]
        self.h.submit(confirm=True,url=self.h.result['source_url']);item=self.h.collect()
        doc=self.s.links.get(item['product_id'])['document']
        self.assertEqual(doc['source']['sourcePlatform'],'tmall')
        self.assertEqual(Path(doc['resolved']['videos'][0]).read_bytes(),mp4())

    def test_download_failure_blocks_dispatch_then_reuses_images(self):
        original=self.s.cloud_imports.request
        def bad(path,payload=None,**kwargs):
            if kwargs.get('destination'):Path(kwargs['destination']).write_bytes(b'<html>error</html>');return
            return original(path,payload,**kwargs)
        self.s.cloud_imports.request=bad;self.h.submit();item=self.h.collect()
        self.assertFalse(item['product_id']);self.assertEqual(self.h.count('runs'),0)
        self.assertIn('视频',item['message'])
        self.assertFalse(list(self.h.root.rglob('*.part')))
        self.s.cloud_imports.request=original;self.s.cloud_imports.update(item['id'],next_poll=0)
        item=self.h.collect();self.assertTrue(item['product_id']);self.assertEqual(self.h.count('runs'),1)
        self.assertEqual(len(self.h.creates),1)

    def test_migrate_clean_restore_restart_and_account_isolation(self):
        p=self.collect();before=p['document']['skuRows'];old=Path(p['document']['resolved']['videos'][0])
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as signals:
            self.s.media.directories({'mediaDirectory':folder,'signalDirectory':signals,'requestId':'move-video'})
            self.s.media.run_one();p=self.s.links.get(p['id']);video=Path(p['document']['resolved']['videos'][0])
            self.assertFalse(old.exists());self.assertTrue(video.is_relative_to(Path(folder)))
            self.assertEqual(video.read_bytes(),mp4())
            with self.s._transaction() as c:c.execute("UPDATE link_products SET state='cancelled' WHERE id=?",(p['id'],))
            self.h.login('other');self.s.media.enqueue('other','cleanup',{},'other-clean');self.s.media.run_one()
            self.assertTrue(video.exists());self.h.login()
            self.s.media.enqueue('1','cleanup',{},'video-clean');self.s.media.run_one();self.assertFalse(video.exists())
            self.s.transfer.publish([p['id']]);self.s.media.run_one();self.s.advance_queue()
            self.assertEqual(video.read_bytes(),mp4());self.assertEqual(len(self.h.creates),1)
            restart=Scheduler(self.h.root)
            try:
                doc=restart.links.get(p['id'])['document']
                self.assertEqual(doc['resolved']['videos'],[str(video)])
                without_path=lambda rows:[{k:v for k,v in row.items() if k!='imagePath'} for row in rows]
                self.assertEqual(without_path(doc['skuRows']),without_path(before))
                for row in doc['skuRows']:
                    if row.get('imagePath'):self.assertTrue(Path(row['imagePath']).is_relative_to(Path(folder)))
            finally:restart.stop_dispatch()

    def test_cache_reuse_corruption_and_mp4_validation(self):
        p=self.collect();cache=next((self.h.root/'link-cache').rglob('*.mp4'))
        self.s.cloud_imports.download_video(self.url,cache);self.assertEqual(len(self.downloads),1)
        cache.write_bytes(mp4()[:-2]);self.s.cloud_imports.download_video(self.url,cache)
        self.assertEqual(len(self.downloads),2);validate_video(cache)
        for data in (b'',b'<html>login</html>',mp4()[:-1],b'\x00\x00\x00\x01ftyp'):
            cache.write_bytes(data)
            with self.assertRaises(ValueError):validate_video(cache)

    def test_streaming_transport_limit_and_heartbeat_not_blocked(self):
        self.h.submit();item=self.h.collect();claim=self.s.claim('p4')
        path=self.h.root/'video.part';entered=threading.Event();release=threading.Event()
        class Response(io.BytesIO):
            def read(inner,n=-1):
                self.assertLessEqual(n,1024*1024)
                entered.set();release.wait(3);return super().read(n)
        class Opener:
            def open(inner,request,timeout):
                self.assertEqual(request.get_header('Accept'),'video/mp4')
                self.assertEqual(request.get_header('Authorization'),'Bearer test-token')
                self.assertEqual(timeout,120);return Response(mp4())
        errors=[]
        def download():
            try:CloudImports.request(self.s.cloud_imports,self.url,binary=True,destination=path)
            except Exception as exc:errors.append(exc)
        with patch('cloud_imports.build_opener',return_value=Opener()):
            thread=threading.Thread(target=download);thread.start();self.assertTrue(entered.wait(2))
            try:self.s.heartbeat(claim['runId'],claim['runToken'],{})
            finally:release.set();thread.join(5)
            self.assertFalse(thread.is_alive());self.assertEqual(errors,[]);self.assertEqual(path.read_bytes(),mp4())
            with patch('video_files.MAX_VIDEO_BYTES',10):
                with self.assertRaisesRegex(ValueError,'512 MB'):
                    CloudImports.request(self.s.cloud_imports,self.url,binary=True,destination=path)
        with self.assertRaises(ValueError):
            CloudImports.request(self.s.cloud_imports,'https://example.com/video.mp4',binary=True,destination=path)

    def test_streaming_token_refresh_keeps_destination(self):
        self.s.cloud_imports.request=CloudImports.request.__get__(self.s.cloud_imports)
        calls=[]
        class Opener:
            def open(inner,request,timeout):
                calls.append(request.full_url)
                if len(calls)==1:raise HTTPError(request.full_url,401,'expired',{},io.BytesIO(b'{}'))
                if request.full_url.endswith('/refresh'):
                    return io.BytesIO(json.dumps({'access_token':'new-token','refresh_token':'new-refresh','user':{'id':'1'}}).encode())
                self.assertEqual(request.get_header('Authorization'),'Bearer new-token')
                return io.BytesIO(mp4())
        path=self.h.root/'refreshed.mp4'
        with patch('cloud_imports.build_opener',return_value=Opener()):self.s.cloud_imports.download_video(self.url,path)
        self.assertEqual(path.read_bytes(),mp4());self.assertEqual(len(calls),3)

    def test_restore_video_expired_never_recollects_or_dispatches(self):
        from cloud_imports import CloudError
        p=self.collect()
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='cancelled' WHERE id=?",(p['id'],))
        self.s.media.enqueue('1','cleanup',{},'clear');self.s.media.run_one()
        original=self.s.cloud_imports.request
        def expired(path,payload=None,**kwargs):
            if kwargs.get('destination'):raise CloudError(404,'原视频已过保留期，请重新采集')
            return original(path,payload,**kwargs)
        self.s.cloud_imports.request=expired;self.s.transfer.publish([p['id']]);self.s.media.run_one();self.s.advance_queue()
        state=self.s.media.state(p['id']);self.assertEqual(state['state'],'restore_failed');self.assertIn('原视频',state['message'])
        self.assertEqual(self.h.count('runs'),0);self.assertEqual(len(self.h.creates),1)


if __name__=='__main__':unittest.main()
