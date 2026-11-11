import json
import sys
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

mode=sys.argv[1]
if len(sys.argv)>2:
    sys.path.insert(0,sys.argv[2])
    import main
from test_desktop import DesktopTests,Server

case=DesktopTests();case.setUp();server=None
try:
    case.submit();item=case.collect()
    server=Server(('127.0.0.1',0),case.s)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    base='http://127.0.0.1:'+str(server.server_port)
    def post(path,body):
        try:
            with urlopen(Request(base+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})) as r:
                return r.status,json.load(r)
        except HTTPError as e:return e.code,{}
    trigger,_=post('/api/v1/transfer/items/'+item['id']+'/trigger',{})
    batch,batch_result=post('/api/v1/transfer/items/start',{'itemIds':[item['id'],item['id']]})
    delete,result=post('/api/v1/transfer/items/delete',{'itemIds':[item['id']]})
    assert trigger==batch==delete==(200 if mode=='modified' else 404)
    if mode=='modified':
        assert result['items'][0]['deleted']
        assert len(batch_result['items'])==1
        assert case.count('runs')==1
        assert case.s.transfer.state()['items']==[]
        assert case.s.claim('p4')['action']=='skip'
    print('TRIGGER_HTTP='+str(trigger))
    print('DELETE_HTTP='+str(delete))
    print('BATCH_START_HTTP='+str(batch))
    if mode=='modified':print('ONE_RUN_AND_CANCELLED_CLAIM=PASS')
finally:
    if server:server.shutdown();thread.join();server.server_close()
    case.tearDown()
