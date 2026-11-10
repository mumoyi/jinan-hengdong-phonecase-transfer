"""后台串行消费 queued 任务。"""

from __future__ import annotations

import threading
import time
import traceback

from sqlalchemy import select, update

from app.db import SessionLocal
from app.models import Task, utcnow
from app.phone.douyin import run_task


def reset_stale_running() -> None:
    with SessionLocal() as session:
        session.execute(
            update(Task)
            .where(Task.status == "running")
            .values(
                status="failed",
                error_message="服务重启，任务中断",
                finished_at=utcnow(),
            )
        )
        session.commit()


def worker_loop(stop: threading.Event) -> None:
    reset_stale_running()
    while not stop.is_set():
        task_id: int | None = None
        with SessionLocal() as session:
            task = session.scalar(
                select(Task).where(Task.status == "queued").order_by(Task.id.asc()).limit(1)
            )
            if task:
                task_id = task.id
        if task_id is None:
            stop.wait(1.0)
            continue
        try:
            run_task(task_id)
        except Exception:
            traceback.print_exc()
            with SessionLocal() as session:
                task = session.get(Task, task_id)
                if task and task.status == "running":
                    task.status = "failed"
                    task.error_message = "采集线程异常，请查看终端日志"
                    task.finished_at = utcnow()
                    session.commit()
        time.sleep(0.4)
