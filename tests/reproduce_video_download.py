"""Compare local video ingestion with isolated fixtures, without a live shop."""
import argparse
import sys
from pathlib import Path

parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path,required=True)
parser.add_argument('--expect',choices=('absent','downloaded'),required=True)
args=parser.parse_args()
sys.path[:0]=[str(args.source/'tests'),str(args.source/'desktop')]
from test_desktop import DesktopTests
from phonecase import prepare

def box(kind,data):return (8+len(data)).to_bytes(4,'big')+kind+data
data=box(b'ftyp',b'isom\0\0\0\0isom')+box(b'mdat',b'fixture')+box(b'moov',b'')
h=DesktopTests();h.setUp();h.s.media.kick=lambda:None
try:
    h.result['video']=[{'index':0,'image_url':'/open/v1/tasks/1/images/video/0'}]
    original=h.s.cloud_imports.request
    def request(path,payload=None,**kwargs):
        if kwargs.get('destination'):Path(kwargs['destination']).write_bytes(data);return
        return original(path,payload,**kwargs)
    h.s.cloud_imports.request=request;h.submit(confirm=True);item=h.collect()
    p=h.s.links.get(item['product_id']);doc=prepare(p['document'],h.s.links.root(p['batch_id']))[0]
    videos=doc['resolved'].get('videos',[])
    outcome='downloaded' if videos and Path(videos[0]).read_bytes()==data else 'absent'
    print('INPUT=result.video contains one MP4; confirmation mode')
    print('VIDEO='+outcome+'; RUNS='+str(h.count('runs')))
    assert outcome==args.expect
finally:h.tearDown()
