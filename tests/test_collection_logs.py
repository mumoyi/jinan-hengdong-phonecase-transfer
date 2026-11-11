import unittest
import test_desktop as fixtures
from main import Scheduler


class CollectionLogTests(unittest.TestCase):
    setUp = fixtures.DesktopTests.setUp
    tearDown = fixtures.DesktopTests.tearDown
    login = fixtures.DesktopTests.login
    mock_transport = fixtures.DesktopTests.mock_transport
    submit = fixtures.DesktopTests.submit

    def test_poll_failure_restart_owner_and_reset(self):
        self.submit()
        original = self.s.cloud_imports.request
        response = {'status':'running','log_text':'08:00 抓取机开始'}
        self.s.cloud_imports.request = lambda path, payload=None, **kw: dict(response) if path=='/open/v1/tasks/1' else original(path,payload,**kw)
        def poll():
            item = self.s.transfer.state()['items'][0]
            self.s.cloud_imports.update(item['id'], next_poll=0)
            self.s.cloud_imports.poll_one()
            return self.s.transfer.state()['items'][0]
        item = poll()
        self.assertEqual(item['collection_log'],response['log_text'])
        self.assertEqual(poll()['collection_log'],response['log_text'])  # No duplicate appends.
        response.update(status='failed',log_text='08:00 抓取机开始\n08:05 导出超时',error='导出超时')
        item = poll()
        self.assertEqual(item['status'],'source_failed')
        self.assertEqual(item['collection_log'],response['log_text'])
        self.s = Scheduler(self.root)
        self.s.cloud_imports.kick = lambda: None
        self.assertEqual(self.s.transfer.state()['items'][0]['collection_log'],response['log_text'])
        self.login('2')
        self.assertEqual(self.s.transfer.state()['items'],[])
        self.login()
        self.s.transfer.reset(item['id'],{'mode':'recollect','generation':item['generation'],'runId':None,'requestId':'reset-log'})
        self.assertIsNone(self.s.transfer.state()['items'][0]['collection_log'])
        with self.s._connection() as c:
            self.assertIn('导出超时',c.execute('SELECT previous_item FROM transfer_resets').fetchone()[0])

    def test_completed_record_backfill_without_recollection(self):
        self.submit(confirm=True)
        self.s.cloud_imports.poll_one()
        item = self.s.transfer.state()['items'][0]
        product = self.s.links.get(item['product_id'])
        calls = []
        def read(path, payload=None, **kw):
            calls.append((path,payload))
            return {'status':'success','log_text':'采集完成'}
        self.s.cloud_imports.request = read
        self.s.cloud_imports.poll_one()
        self.s.cloud_imports.poll_one()
        self.assertEqual(calls,[('/open/v1/tasks/1',None)])
        after = self.s.transfer.state()['items'][0]
        self.assertEqual(after['collection_log'],'采集完成')
        self.assertEqual(after['status'],item['status'])
        self.assertEqual(self.s.links.get(item['product_id'])['snapshot_hash'],product['snapshot_hash'])

    def test_missing_log_field_compatibility_and_backfill_failure(self):
        self.submit()
        item = self.s.transfer.state()['items'][0]
        self.s.cloud_imports.update(item['id'],collection_log='已有日志')
        self.s.cloud_imports.poll_one()
        self.assertEqual(self.s.transfer.state()['items'][0]['collection_log'],'已有日志')
        self.s.cloud_imports.update(item['id'],collection_log=None)
        def offline(*a,**kw): raise OSError('offline')
        self.s.cloud_imports.request = offline
        self.s.cloud_imports.poll_one()
        after = self.s.transfer.state()['items'][0]
        self.assertEqual(after['status'],'ready')
        self.assertGreater(after['next_poll'],0)


if __name__ == '__main__': unittest.main()
