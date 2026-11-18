"""Isolated UI fixture; cloud calls and shutdown are replaced, no real store runs."""
import sys
from pathlib import Path
sys.path[:0]=[str(Path(__file__).resolve().parents[1]/'desktop'),str(Path(__file__).resolve().parent)]
from main import Server
from test_listing_settings import ListingSettingsTests

def main():
    fixture=ListingSettingsTests();fixture.setUp();s=fixture.s
    try:
        s.transfer.save_defaults({'listingBrand':'采集时品牌','listingManufacturer':'采集时厂家','priceAdjustment':'2','tmallDefaultPrice':'20','stock':10})
        p=fixture.product('ui-douyin');q=fixture.product('ui-tmall','tmall');fixture.manual(p)
        s.transfer.save_defaults({'listingBrand':'当前品牌','listingManufacturer':'当前厂家','priceAdjustment':'5','tmallDefaultPrice':'25','stock':20})
        s.auto_shutdown.executor=lambda:None
        server=Server(('127.0.0.1',18717),s)
        print('ISOLATED_UI=http://127.0.0.1:18717; mock cloud; '+str(fixture.h.root),flush=True)
        server.serve_forever()
    finally:fixture.tearDown()

if __name__=='__main__':main()
