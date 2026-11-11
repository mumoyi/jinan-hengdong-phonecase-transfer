import json
import sys
import threading
from urllib.error import HTTPError
from urllib.request import Request,urlopen

mode=sys.argv[1]
if len(sys.argv)>2:
    sys.path.insert(0,sys.argv[2])
    import main
from test_desktop import DesktopTests,Server

case=DesktopTests();case.setUp();server=None
try:
    case.submit();item=case.collect();claim=case.s.claim('p4')
    server=Server(('127.0.0.1',0),case.s)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    body=json.dumps({'runId':claim['runId']}).encode()
    try:
        with urlopen(Request('http://127.0.0.1:'+str(server.server_port)+'/api/v1/transfer/items/'+item['id']+'/cancel',data=body,headers={'Content-Type':'application/json'})) as r:
            status=r.status;assert json.load(r)['accepted']
    except HTTPError as e:status=e.code
    assert status==(200 if mode=='modified' else 404)
    print('CANCEL_HTTP='+str(status))
    if mode=='modified':
        assert case.s.transfer.state()['assistant']['runId'] is None
        assert case.s.transfer.state()['items'][0]['canTrigger']
        case.s.transfer.trigger(item['id'])
        assert case.s.claim('p4')['action']=='run'
        assert len(case.creates)==1
        print('CANCEL_RELEASES_AND_RESTARTS=PASS')
finally:
    if server:server.shutdown();thread.join();server.server_close()
    case.tearDown()
