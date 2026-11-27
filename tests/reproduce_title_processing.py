"""Compare isolated pre/post-upgrade title ingestion without publishing to a shop."""
import argparse
import sys
import unicodedata
from pathlib import Path

parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path,required=True)
parser.add_argument('--expect',choices=('original','processed'),required=True)
args=parser.parse_args()
sys.path[:0]=[str(args.source/'tests'),str(args.source/'desktop')]
from test_desktop import DesktopTests

h=DesktopTests();h.setUp();h.s.media.kick=lambda:None
try:
    h.result['title']='手机壳'*20
    transport=h.s.cloud_imports.request
    calls=[]
    def request(path,payload=None,**kwargs):
        if path=='/open/v1/title/shorten':
            calls.append(payload);return {'title':'手机壳','model_used':True,'truncated':False}
        return transport(path,payload,**kwargs)
    h.s.cloud_imports.request=request
    h.submit(confirm=True);item=h.collect();doc=h.s.links.get(item['product_id'])['document']
    outcome='processed' if doc['title']=='手机壳' else 'original'
    width=sum(2 if unicodedata.east_asian_width(ch) in ('W','F') else 1 for ch in doc['title'])
    assert doc['source']['title']=='手机壳'*20
    assert (Path(doc['materialDir'])/'标题.txt').read_text(encoding='utf-8-sig')==doc['title']
    print('TITLE='+outcome+'; WIDTH='+str(width)+'; API_CALLS='+str(len(calls))+'; SOURCE_PRESERVED=YES; RUNS='+str(h.count('runs')))
    assert outcome==args.expect
finally:h.tearDown()
