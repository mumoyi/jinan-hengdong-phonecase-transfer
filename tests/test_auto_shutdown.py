import json
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request,urlopen

import test_desktop as fixtures
from auto_shutdown import shutdown_command, shutdown_windows
from main import APIError, Scheduler, Server


class AutoShutdownTests(unittest.TestCase):
    def setUp(self):
        self.h=fixtures.DesktopTests();self.h.setUp();self.s=self.h.s
        self.a=self.s.auto_shutdown;self.a.execute=Mock();self.a.notify=Mock()
        self.now=100;self.a.clock=lambda:self.now
        self.s.media.kick=lambda:None

    def tearDown(self):self.h.tearDown()

    def collect(self,key='one',confirm=True):
        self.h.result=fixtures.sample(key)
        self.h.submit(confirm=confirm,key=key,url='https://v.douyin.com/'+key+'/')
        item=self.h.collect()
        return self.s.links.get(item['product_id'])

    def finish(self,p,success=False):
        from main import now_local
        from datetime import timedelta
        self.s.transfer.publish([p['id']]);self.s.advance_queue(now_local()+timedelta(seconds=11))
        run=self.s.claim('p4');token=run['runToken'];rid=run['runId']
        worker=self.s.links.products(rid,token)['products'][0]
        if success:
            self.s.links.product_event(rid,token,p['id'],{'status':'publishing','snapshotHash':worker['snapshotHash']})
            self.s.links.product_event(rid,token,p['id'],{'status':'success','snapshotHash':worker['snapshotHash'],'listingId':'isolated-only'})
        else:self.s.links.product_event(rid,token,p['id'],{'status':'failed','snapshotHash':worker['snapshotHash']})
        body={'status':'success' if success else 'partial_failed'}
        self.s.report_result(rid,token,body);self.s.advance_queue()
        return rid,token,body

    def due(self):
        self.a.tick();self.assertIsNotNone(self.a.deadline)
        self.now+=61;self.a.tick()

    def test_default_empty_and_historical_completed_do_not_shutdown(self):
        self.assertFalse(self.a.public()['enabled'])
        p=self.collect();self.finish(p,True)
        self.a.set(True);self.a.tick();self.now+=300;self.a.tick()
        self.assertEqual(self.a.public()['trackedCount'],0)
        self.assertEqual(self.a.public()['reason'],'等待添加搬货任务')
        self.a.execute.assert_not_called()

    def test_new_collection_confirmation_and_success_single_request(self):
        self.a.set(True);p=self.collect()
        self.a.tick();self.assertEqual(self.a.waiting,1);self.assertIsNone(self.a.deadline)
        rid,token,body=self.finish(p,True)
        self.a.tick();self.assertEqual(self.a.public()['remainingSeconds'],60)
        self.a.notify.assert_called_once()
        self.s.report_result(rid,token,body)
        self.now+=59;self.a.tick();self.a.execute.assert_not_called()
        self.now+=1;self.a.tick();self.a.tick()
        self.a.execute.assert_called_once();self.assertFalse(self.a.enabled)
        with self.assertRaises(APIError):self.h.submit(key='after-shutdown')

    def test_failure_and_cancellation_are_finished(self):
        p=self.collect();q=self.collect('two');self.a.set(True)
        self.finish(p)
        self.s.transfer.publish([q['id']])
        self.s.advance_queue()
        with self.s._connection() as c:run=c.execute('SELECT * FROM runs WHERE batch_id=?',(q['batch_id'],)).fetchone()
        if not run:
            from main import now_local
            from datetime import timedelta
            self.s.advance_queue(now_local()+timedelta(seconds=11))
            with self.s._connection() as c:run=c.execute('SELECT * FROM runs WHERE batch_id=?',(q['batch_id'],)).fetchone()
        item=next(i for i in self.s.transfer.state()['items'] if i['product_id']==q['id'])
        self.s.transfer.cancel(item['id'],run['id'])
        self.due();self.a.execute.assert_called_once()

    def test_new_task_revokes_countdown_and_cancel_is_one_shot(self):
        p=self.collect();self.a.set(True);self.finish(p);self.a.tick()
        self.now+=50;q=self.collect('two')
        self.assertIsNone(self.a.deadline);self.a.tick();self.a.execute.assert_not_called()
        self.finish(q);self.a.tick();self.assertEqual(self.a.public()['remainingSeconds'],60)
        self.a.set(False);self.now+=61;self.a.tick();self.a.execute.assert_not_called()
        self.assertFalse(self.a.enabled)

    def test_unresolved_timeout_and_waiting_claim_block(self):
        p=self.collect(confirm=False);self.a.set(True)
        self.a.tick();self.assertIsNone(self.a.deadline)
        with self.s._transaction() as c:c.execute("UPDATE runs SET status='timeout_waiting_exit'")
        self.a.tick();self.assertIsNone(self.a.deadline)
        with self.s._transaction() as c:
            c.execute("UPDATE link_products SET state='pending_verification' WHERE id=?",(p['id'],))
            c.execute("UPDATE runs SET status='cancelled'")
            c.execute("UPDATE night_queue SET status='completed'")
            c.execute('UPDATE service_state SET active_run_id=NULL')
        self.now+=1000;self.a.tick();self.assertIsNone(self.a.deadline)
        self.a.execute.assert_not_called()

    def test_actual_run_and_queue_block_even_if_product_terminal(self):
        p=self.collect(confirm=False);self.a.set(True)
        with self.s._transaction() as c:c.execute("UPDATE link_products SET state='failed' WHERE id=?",(p['id'],))
        self.a.tick();self.assertEqual(self.a.reason,'等待上架队列结束')
        with self.s._transaction() as c:
            c.execute("UPDATE runs SET status='cancelled'");c.execute('UPDATE service_state SET active_run_id=NULL')
        self.a.tick();self.assertIsNone(self.a.deadline)
        with self.s._transaction() as c:c.execute("UPDATE night_queue SET status='completed'")
        self.due();self.a.execute.assert_called_once()

    def test_collection_failures_and_deleted_records_finish(self):
        self.a.set(True);self.h.submit()
        with self.s._transaction() as c:c.execute("UPDATE transfer_items SET status='source_failed'")
        self.a.tick();self.assertIsNotNone(self.a.deadline)
        with self.s._transaction() as c:c.execute('UPDATE transfer_items SET deleted=1')
        self.now+=60;self.a.tick();self.a.execute.assert_called_once()

    def test_reset_generation_invalidates_deadline_and_old_report(self):
        p=self.collect();self.a.set(True);rid,token,body=self.finish(p);self.a.tick()
        item=self.s.transfer.state()['items'][0]
        self.s.transfer.reset(item['id'],{'mode':'recollect','generation':item['generation'],'runId':None,'requestId':'new-round'})
        self.assertIsNone(self.a.deadline)
        self.assertEqual(self.a.members[item['id']][0],item['generation']+1)
        self.s.report_result(rid,token,body)
        self.now+=100;self.a.tick();self.a.execute.assert_not_called()

    def test_media_operations_block_and_resume(self):
        p=self.collect();self.a.set(True);self.finish(p);self.a.tick()
        self.s.media.enqueue('1','cleanup',{},'clean')
        self.assertIsNone(self.a.deadline);self.a.tick();self.assertEqual(self.a.reason,'等待图片处理完成')
        with self.s._transaction() as c:c.execute("UPDATE media_jobs SET status='done'")
        self.due();self.a.execute.assert_called_once()

    def test_media_restore_keeps_task_pending(self):
        p=self.collect();self.a.set(True);self.finish(p)
        self.s.media.set_state(p['id'],'restoring','恢复中')
        self.a.tick();self.assertEqual(self.a.waiting,1);self.a.execute.assert_not_called()
        self.s.media.set_state(p['id'],'restore_failed','恢复失败')
        self.due();self.a.execute.assert_called_once()

    def test_worker_finishing_and_republish_revoke_countdown(self):
        p=self.collect();self.a.set(True);self.finish(p);self.a.tick()
        self.s.media.worker.acquire()
        try:
            deadline=self.a.deadline
            with self.s._transaction() as c:c.execute('SELECT 1')
            self.assertEqual(self.a.deadline,deadline)
            self.a.tick();self.assertIsNone(self.a.deadline)
            self.assertEqual(self.a.reason,'等待后台处理完成')
        finally:self.s.media.worker.release()
        self.a.tick();self.assertIsNotNone(self.a.deadline)
        item=self.s.transfer.state()['items'][0]
        self.s.transfer.reset(item['id'],{'mode':'republish','generation':item['generation'],'runId':None,'requestId':'republish'})
        self.assertIsNone(self.a.deadline);self.now+=100;self.a.tick()
        self.a.execute.assert_not_called()

    def test_repeated_enable_does_not_restart_countdown(self):
        p=self.collect();self.a.set(True);self.finish(p);self.a.tick()
        deadline=self.a.deadline;self.now+=20
        self.a.set(True);self.assertEqual(self.a.deadline,deadline)
        self.a.set(False);self.a.set(True)
        self.assertEqual(self.a.members,{})  # Previous completed work is now historical.
        self.now+=100;self.a.tick();self.a.execute.assert_not_called()

    def test_account_change_exit_and_restart_disable(self):
        self.h.submit();self.a.set(True);self.h.login('other')
        self.assertFalse(self.a.enabled)
        self.a.set(True);self.s.cloud_imports.save_config({});self.assertFalse(self.a.enabled)
        self.h.login();self.a.set(True)
        restarted=Scheduler(self.h.root)
        try:self.assertFalse(restarted.auto_shutdown.enabled)
        finally:restarted.stop_dispatch()
        self.s.stop_dispatch();self.assertFalse(self.a.enabled)

    def test_failed_os_request_not_retried_and_can_resume_work(self):
        self.a.execute.side_effect=OSError('mock OS failure')
        p=self.collect();self.a.set(True);self.finish(p);self.due()
        self.assertFalse(self.a.requested);self.assertEqual(self.a.reason,'关机未成功，请手动关机')
        self.a.tick();self.a.execute.assert_called_once()
        self.h.submit(key='new',url='https://v.douyin.com/new/')

    def test_concurrent_submission_waits_for_final_shutdown_decision(self):
        p=self.collect();self.a.set(True);self.finish(p);self.a.tick();self.now+=60
        entered=threading.Event();release=threading.Event();result=[]
        self.a.execute.side_effect=lambda:(entered.set(),release.wait(5))
        t=threading.Thread(target=self.a.tick);t.start();self.assertTrue(entered.wait(3))
        def submit():
            try:self.h.submit(key='race',url='https://v.douyin.com/race/')
            except APIError as e:result.append(e.status)
        other=threading.Thread(target=submit);other.start()
        release.set();t.join(3);other.join(3)
        self.assertFalse(t.is_alive());self.assertFalse(other.is_alive());self.assertEqual(result,[503])
        self.a.execute.assert_called_once()

    def test_shutdown_command_is_normal_not_forced(self):
        self.assertEqual(shutdown_command()[1:],['/s','/t','0'])
        with patch('auto_shutdown.subprocess.run') as run:
            shutdown_windows()
        self.assertEqual(run.call_args.args[0],shutdown_command())
        self.assertNotIn('/f',run.call_args.args[0]);self.assertTrue(run.call_args.kwargs['check'])

    def test_http_option_state_cancel_and_invalid_value(self):
        server=Server(('127.0.0.1',0),self.s);t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        def api(path,body=None):
            with urlopen(Request(f'http://127.0.0.1:{server.server_port}/api/v1/transfer/'+path,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json'})) as r:return json.load(r)
        try:
            self.assertTrue(api('auto-shutdown',{'enabled':True})['enabled'])
            self.assertTrue(api('state')['autoShutdown']['enabled'])
            self.assertFalse(api('auto-shutdown',{'enabled':False})['enabled'])
            with self.assertRaises(Exception):api('auto-shutdown',{'enabled':'true'})
        finally:server.shutdown();server.server_close();t.join()
