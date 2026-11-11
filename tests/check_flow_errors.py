"""Exercise a reported ShadowBot error with an isolated local database/server."""
import json
from pathlib import Path
import sys
import threading
from urllib.request import Request, urlopen

if len(sys.argv) > 2:
    sys.path.insert(0, sys.argv[2])
    import main
from test_desktop import DesktopTests, Server

mode = sys.argv[1]
case = DesktopTests()
case.setUp()
server = None
try:
    case.submit()
    case.collect()
    claim = case.s.claim('p4')
    server = Server(('127.0.0.1', 0), case.s)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    base = 'http://127.0.0.1:' + str(server.server_port)
    payload = {'runToken': claim['runToken'], 'stage': 'A6 填写属性', 'product': '测试手机壳', 'message': '未找到材质选项\n请检查页面'}
    with urlopen(Request(base + '/api/v1/runs/' + claim['runId'] + '/error', data=json.dumps(payload).encode(), headers={'Content-Type':'application/json'})) as r:
        assert json.load(r)['accepted']
    with urlopen(base + '/api/v1/errors') as r:
        assert len(json.load(r)['events']) == 1
    with urlopen(base + '/') as r:
        visible = '流程报错' in r.read().decode()
    with urlopen(base + '/api/v1/transfer/logs') as r:
        exported = len(json.load(r).get('flowErrors', [])) == 1
    assert visible == exported == (mode == 'modified')
    print('STORED_ERRORS=1')
    print('ERROR_PAGE=' + str(visible).lower())
    print('ERROR_EXPORT=' + str(exported).lower())
finally:
    if server:
        server.shutdown()
        thread.join()
        server.server_close()
    case.tearDown()
