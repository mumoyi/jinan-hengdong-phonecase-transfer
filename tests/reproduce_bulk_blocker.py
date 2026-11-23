"""Run the same blocked-queue scenario against a specified source checkout."""
import argparse
from pathlib import Path
import sys

parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path,required=True)
args=parser.parse_args()
sys.path[:0]=[str(args.source/'tests'),str(args.source/'desktop')]
from test_listing_settings import ListingSettingsTests

fixture=ListingSettingsTests();fixture.setUp();s=fixture.s
try:
    old=fixture.product('old',auto=True);selected=fixture.product('selected')
    with s._connection() as c:
        run=c.execute('SELECT * FROM runs WHERE batch_id=?',(old['batch_id'],)).fetchone()
    item=next(i for i in s.transfer.state()['items'] if i['product_id']==selected['id'])
    if (args.source/'desktop/bulk_publish.py').exists():
        import bulk_publish
        view=bulk_publish.preview(s.transfer,{'itemIds':[item['id']]})
        bulk_publish.execute(s.transfer,{'items':[dict(view['items'][0],mode='keep')],'requestId':'reproduction'})
    else:
        import listing_settings
        listing_settings.manual_items(s.transfer,[item['id']],{'requestId':'reproduction'})
    with s._connection() as c:
        active=c.execute('SELECT r.* FROM runs r JOIN service_state a ON a.active_run_id=r.id').fetchone()
        previous=c.execute('SELECT status FROM runs WHERE id=?',(run['id'],)).fetchone()[0]
    emitted=bool(active and active['batch_id']==selected['batch_id'] and
        (Path(s.settings()['triggerDirectories']['p4'])/active['trigger_file']).is_file())
    print('INPUT=unselected waiting run + selected prepared product')
    print('SELECTED_NEW_SIGNAL='+('YES' if emitted else 'NO'))
    print('OLD_RUN='+previous)
    print('RESULT='+('PASS' if emitted and previous=='cancelled' else 'BLOCKED'))
    sys.exit(0 if emitted and previous=='cancelled' else 1)
finally:fixture.tearDown()
