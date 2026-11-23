"""Temporary local UI fixture, with no real cloud or Yingdao calls."""
from test_listing_settings import ListingSettingsTests
from main import Server


if __name__=='__main__':
    fixture=ListingSettingsTests();fixture.setUp();s=fixture.s
    s.auto_shutdown.execute=lambda:None
    try:
        old=fixture.product('blocked',auto=True)
        with s._transaction() as c:
            c.execute("UPDATE runs SET status='timeout_waiting_exit'")
        failed=fixture.product('failed');fixture.set_state(failed,'failed')
        success=fixture.product('success');fixture.set_state(success,'success')
        pending=fixture.product('pending')
        s.transfer.save_defaults({'stock':20})
        print('ISOLATED_UI=http://127.0.0.1:18719; all cloud calls mocked',flush=True)
        server=Server(('127.0.0.1',18719),s)
        server.serve_forever()
    finally:fixture.tearDown()
