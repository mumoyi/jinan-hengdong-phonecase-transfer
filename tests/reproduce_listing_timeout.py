"""Prove unclaimed batch progress using isolated fixtures and a supplied checkout."""
import argparse
import sys
from datetime import datetime,timedelta
from pathlib import Path
from unittest.mock import patch

parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path,required=True)
parser.add_argument('--expect',choices=('blocked','continued'),required=True)
args=parser.parse_args()
sys.path[:0]=[str(args.source/'tests'),str(args.source/'desktop')]
from test_bulk_publish import BulkPublishTests

fixture=BulkPublishTests();fixture.setUp()
try:
    first=fixture.product('first');second=fixture.product('second')
    fixture.run_bulk([first,second])
    with fixture.s._connection() as c:run=dict(c.execute('SELECT * FROM runs').fetchone())
    start=datetime.fromisoformat(run['created_at'])
    with patch.object(fixture.s,'_active_processes',return_value=[]):
        fixture.s._check_timeout(start+timedelta(seconds=120))
    fixture.s.advance_queue(start+timedelta(seconds=131))
    claim=fixture.s.claim('p4')
    outcome='continued' if claim.get('productIds')==[second['id']] else 'blocked'
    print('INPUT=two products; first unclaimed at 120s; advance at 131s')
    print('QUEUE='+outcome+'; CLAIMED='+('second' if outcome=='continued' else 'first'))
    assert outcome==args.expect
finally:fixture.tearDown()
