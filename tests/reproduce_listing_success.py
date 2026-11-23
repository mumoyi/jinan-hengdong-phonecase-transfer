"""Compare run-only success handling using isolated data, never a live shop."""
import argparse
import sys
from pathlib import Path

parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path,required=True)
parser.add_argument('--expect',choices=('failed','success'),required=True)
args=parser.parse_args()
sys.path[:0]=[str(args.source/'tests'),str(args.source/'desktop')]
from test_listing_settings import ListingSettingsTests

fixture=ListingSettingsTests();fixture.setUp()
try:
    p=fixture.product(auto=True)
    claim=fixture.s.claim('p4')
    result=fixture.s.report_result(claim['runId'],claim['runToken'],{'status':'success'})
    product=fixture.s.links.get(p['id'])
    print('INPUT=run.result(status=success), no product result, no listingId')
    print('PRODUCT_STATE='+product['state']+'; RUN_STATUS='+result['status'])
    assert product['state']==args.expect
finally:fixture.tearDown()
