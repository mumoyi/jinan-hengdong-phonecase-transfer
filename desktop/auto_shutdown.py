"""One-session shutdown after tracked work drains; never armed after restart."""
import math
import os
from pathlib import Path
import subprocess
import time


def shutdown_command():
    # A positive shutdown.exe timeout implicitly forces applications closed.
    return [str(Path(os.environ.get('SystemRoot', r'C:\Windows'))/'System32/shutdown.exe'), '/s', '/t', '0']


def shutdown_windows():
    subprocess.run(shutdown_command(), check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)


class AutoShutdown:
    def __init__(self, scheduler, executor=None, clock=time.monotonic):
        self.s = scheduler
        self.execute = executor or shutdown_windows
        self.clock = clock
        self.enabled = False
        self.requested = False
        self.owner = ''
        self.seen = {}
        self.members = {}
        self.waiting = 0
        self.reason = ''
        self.deadline = None
        self.notify = lambda message: None

    def rows(self, c):
        return c.execute('''SELECT i.id,i.generation,i.status,i.deleted,i.product_id,
            p.state,p.run_id,p.batch_id,m.state AS media_state
            FROM transfer_items i LEFT JOIN link_products p ON p.id=i.product_id
            LEFT JOIN media_products m ON m.product=p.id WHERE i.owner=?''',(self.owner,)).fetchall()

    @staticmethod
    def pending(row):
        if row['media_state']=='restoring':return True
        if row['state'] in ('publishing','pending_verification','claimed','queued'):return True
        if row['deleted'] or row['status']=='duplicate':return False
        if row['status'] in ('error','source_failed','cancelled'):return False
        if row['state'] in ('success','failed','cancelled'):return False
        return True

    def cancel(self, reason='已取消自动关机', c=None):
        was_enabled = self.enabled
        self.enabled = False
        self.deadline = None
        self.waiting = 0
        self.reason = reason
        if was_enabled:
            if c is not None:self.s._log(c,reason,data={'owner':self.owner})
            else:
                with self.s._connection() as connection:
                    self.s._log(connection,reason,data={'owner':self.owner});connection.commit()

    def set(self, enabled):
        if type(enabled) is not bool:raise self.s.transfer.Error(400,'请选择是否在本次完成后关机')
        with self.s._lock, self.s._connection() as c:
            owner = self.s.transfer.owner()
            if self.s.stop_event.is_set() or self.requested:raise self.s.transfer.Error(409,'正在退出或关机，请稍后操作')
            if not enabled:
                self.cancel(c=c)
            elif not self.enabled or owner!=self.owner:
                self.owner=owner;self.seen={};self.members={};self.deadline=None
                for row in self.rows(c):
                    signature=(row['generation'],row['product_id'],row['run_id'])
                    self.seen[row['id']]=signature
                    if self.pending(row):self.members[row['id']]=signature
                self.enabled=True;self.reason='任务完成后将自动关机'
                self.s._log(c,'已开启本次完成后关机',data={'owner':owner,'tasks':list(self.members)})
                self.observe(c)
            c.commit()
            return self.public()

    def observe(self, c, check_workers=False):
        # Called after every committed mutation, so even work completed between ticks is tracked.
        if not self.enabled:return
        if self.s.cloud_imports.account_id()!=self.owner:
            self.cancel('账号已变化，已取消自动关机',c);return
        rows=self.rows(c);waiting=0;new_work=False
        for row in rows:
            signature=(row['generation'],row['product_id'],row['run_id'])
            pending=self.pending(row)
            if pending or (not row['deleted'] and row['status']!='duplicate' and self.seen.get(row['id'])!=signature):
                if self.members.get(row['id'])!=signature:new_work=True
                self.members[row['id']]=signature
            self.seen[row['id']]=signature
            if row['id'] in self.members and pending:waiting+=1
        active=bool(c.execute("SELECT 1 FROM runs WHERE status IN ('waiting_claim','running','timeout_waiting_exit')").fetchone())
        queued=bool(c.execute("SELECT 1 FROM night_queue WHERE status IN ('queued','running')").fetchone())
        media=bool(c.execute("SELECT 1 FROM media_jobs WHERE status IN ('queued','running')").fetchone())
        # Idle poll workers run every tick; only the final gate checks their locks.
        workers=check_workers and (self.s.media.worker.locked() or self.s.cloud_imports.worker_lock.locked())
        self.waiting=waiting
        self.reason=('等待添加搬货任务' if not self.members else
                     '等待剩余任务处理完成' if waiting else
                     '等待上架队列结束' if active or queued else
                     '等待图片处理完成' if media else
                     '等待后台处理完成' if workers else '')
        if (self.reason or new_work) and self.deadline is not None:
            self.deadline=None
            self.s._log(c,'任务尚未结束，已撤销关机倒计时',data={'reason':self.reason})

    def public(self):
        with self.s._lock:
            seconds=max(0,math.ceil(self.deadline-self.clock())) if self.deadline is not None else None
            return {'enabled':self.enabled,'waitingCount':self.waiting,'trackedCount':len(self.members),
                    'reason':self.reason,'remainingSeconds':seconds,
                    'deadline':time.time()+seconds if seconds is not None else None,'requested':self.requested}

    def tick(self):
        message=None
        with self.s._lock, self.s._connection() as c:
            if not self.enabled or self.s.stop_event.is_set():return
            self.observe(c, check_workers=True)
            if not self.enabled or self.reason:
                c.commit();return
            now=self.clock()
            if self.deadline is None:
                self.deadline=now+60
                message='任务已处理完成，60 秒后关机，可在搬货软件中取消'
                self.s._log(c,'任务已处理完成，60 秒后关机',data={'owner':self.owner,'tasks':self.members})
                c.commit()
            elif now>=self.deadline:
                # Final recheck and OS request share the same lock with all submissions/dispatch.
                self.enabled=False;self.deadline=None;self.requested=True;self.reason='已请求关机'
                self.s._log(c,'正在请求电脑关机',data={'owner':self.owner,'tasks':self.members});c.commit()
                try:
                    self.execute()
                    self.s._log(c,'电脑关机请求已发送')
                except Exception as exc:
                    self.requested=False;self.reason='关机未成功，请手动关机';message=self.reason
                    self.s._log(c,self.reason,level='error',data={'error':str(exc)})
                c.commit()
        if message:
            try:self.notify(message)
            except Exception:pass  # Windows may disable tray notifications; the page still shows the state.
