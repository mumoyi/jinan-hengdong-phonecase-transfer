"""云端：MiMo 配置、抓取机注册/心跳、抢任务（带租约）和回传。"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import secrets
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from app.api.auth import current_user, require_admin
from app.config import AGENT_TOKEN, MIMO_API_KEY, MIMO_BASE_URL, MIMO_MODEL
from app.db import SessionLocal
from app.models import Account, AgentStatus, Setting, Task, User, Worker, utcnow

router = APIRouter(tags=["cloud"])

# 一条任务的租约：抓取机每 15 秒心跳续一次，断了这么久就当它失联
TASK_LEASE = timedelta(minutes=3)
TASK_LEASE_SECONDS = int(TASK_LEASE.total_seconds())
# 超过这么久没心跳就当机器掉线（借机只看这个阈值）
WORKER_DEAD = timedelta(minutes=2)
# 前台显示的「在线」阈值
WORKER_ONLINE = timedelta(seconds=30)
# 一次尝试里最多试几条候选
CLAIM_TRIES = 5
# 失败后多快能被别的机器接手；这段时间内原来那台不再抢同一条
FAILOVER_GRACE = timedelta(seconds=30)

LEGACY_WORKER_UID = "legacy"
DEFAULT_MAX_ATTEMPTS = 3


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _naive(value: datetime) -> datetime:
    """SQLite 里存的是不带时区的 UTC，比较前统一一下。"""
    return value.replace(tzinfo=None) if value.tzinfo else value


def _now() -> datetime:
    return _naive(utcnow())


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token_ok(header: str | None) -> None:
    expected = _setting("agent_token", AGENT_TOKEN)
    if not expected or not header or not hmac.compare_digest(header, expected):
        raise HTTPException(401, "抓取机密钥不正确")


def _setting(key: str, default: str = "") -> str:
    with SessionLocal() as session:
        row = session.get(Setting, key)
        if row and row.value:
            return row.value
    return default


def _put_setting(key: str, value: str) -> None:
    with SessionLocal() as session:
        row = session.get(Setting, key)
        if row:
            row.value = value
        else:
            session.add(Setting(key=key, value=value))
        session.commit()


def failover_enabled() -> bool:
    return _setting("failover_enabled", "1") != "0"


def default_max_attempts() -> int:
    try:
        return max(1, int(_setting("max_attempts", str(DEFAULT_MAX_ATTEMPTS))))
    except ValueError:
        return DEFAULT_MAX_ATTEMPTS


def ensure_cloud_defaults() -> None:
    if not _setting("agent_token"):
        _put_setting("agent_token", AGENT_TOKEN or secrets.token_urlsafe(24))
    if not _setting("mimo_base_url"):
        _put_setting("mimo_base_url", MIMO_BASE_URL)
    if not _setting("mimo_model"):
        _put_setting("mimo_model", MIMO_MODEL)
    if not _setting("mimo_api_key") and MIMO_API_KEY:
        _put_setting("mimo_api_key", MIMO_API_KEY)
    _migrate_legacy_agent()


def _migrate_legacy_agent() -> None:
    """把旧版单机状态迁成 workers 里的一条记录，老抓取机不用改配置就能继续连。"""
    with SessionLocal() as session:
        if session.scalar(select(Worker.id).where(Worker.uid == LEGACY_WORKER_UID).limit(1)):
            return
        agent = session.get(AgentStatus, 1)
        session.add(
            Worker(
                uid=LEGACY_WORKER_UID,
                name=(agent.name if agent and agent.name else "抓取机"),
                last_seen=agent.last_seen if agent else None,
                message=agent.message if agent else "",
            )
        )
        session.commit()


def _worker_from_headers(
    session,
    x_agent_token: str | None,
    x_worker_uid: str | None,
    x_worker_name: str | None,
    x_code_version: str | None,
) -> Worker:
    """校验密钥并 upsert 机器。旧版抓取机不带 uid，统一归到 legacy 那条。"""
    if not x_agent_token:
        raise HTTPException(401, "抓取机密钥不正确")

    uid = (x_worker_uid or LEGACY_WORKER_UID).strip()[:64] or LEGACY_WORKER_UID
    worker = session.scalar(select(Worker).where(Worker.uid == uid))
    if worker and worker.token_hash:
        if not hmac.compare_digest(worker.token_hash, _hash_token(x_agent_token)):
            raise HTTPException(401, "抓取机密钥不正确")
    else:
        _token_ok(x_agent_token)

    if not worker:
        name = (x_worker_name or "").strip()[:64] or "抓取机"
        worker = Worker(uid=uid, name=name)
        session.add(worker)
        session.flush()
    else:
        if x_worker_name and x_worker_name.strip():
            worker.name = x_worker_name.strip()[:64]
    if x_code_version:
        worker.code_version = x_code_version.strip()[:64]
    if not worker.enabled:
        raise HTTPException(403, "这台抓取机已被停用")
    return worker


def _worker_out(worker: Worker) -> dict:
    last_seen = _as_utc(worker.last_seen)
    online = bool(last_seen) and (utcnow() - last_seen).total_seconds() < WORKER_ONLINE.total_seconds()
    return {
        "id": worker.id,
        "uid": worker.uid,
        "name": worker.name,
        "enabled": worker.enabled,
        "online": online,
        "last_seen": last_seen,
        "current_task_id": worker.current_task_id,
        "message": worker.message,
        "code_version": worker.code_version,
        "has_own_token": bool(worker.token_hash),
    }


def _reap_expired(session) -> None:
    """租约过期的 running 任务：还有重试机会的重新排队，用尽的判失败。"""
    now = _now()
    expired = session.scalars(
        select(Task).where(Task.status == "running", Task.lease_expires_at.is_not(None), Task.lease_expires_at < now)
    ).all()
    if not expired:
        # 老数据没有租约字段，按 started_at 兜底一次
        expired = session.scalars(
            select(Task).where(Task.status == "running", Task.lease_expires_at.is_(None),
                               Task.started_at.is_not(None), Task.started_at < now - TASK_LEASE * 4)
        ).all()
    for task in expired:
        if task.attempts < task.max_attempts:
            task.status = "queued"
            task.worker_id = None
            task.claimed_at = None
            task.lease_expires_at = None
            task.borrowed = False
            task.error_message = "执行超时，已重新排队"
            task.log_text = (task.log_text or "") + f"{utcnow().strftime('%H:%M:%S')}  执行超时，已重新排队\n"
        else:
            task.status = "failed"
            task.worker_id = None
            task.lease_expires_at = None
            task.finished_at = utcnow()
            task.error_message = task.error_message or "执行超时且重试次数已用完"
    if expired:
        session.commit()


def _worker_online_map(session) -> dict[int, bool]:
    now = _now()
    rows = session.execute(select(Worker.id, Worker.last_seen)).all()
    return {
        wid: bool(seen) and (now - _naive(_as_utc(seen))).total_seconds() < WORKER_DEAD.total_seconds()
        for wid, seen in rows
    }


def _eligible_tasks(session, worker: Worker) -> list[tuple[Task, int]]:
    """给这台机器挑候选任务，附带优先级（小的先跑）。"""
    rows = session.scalars(select(Task).where(Task.status == "queued").order_by(Task.id.asc()).limit(20)).all()
    if not rows:
        return []
    online = _worker_online_map(session)
    accounts = {a.id: a for a in session.scalars(select(Account)).all()}
    allow_failover = failover_enabled()
    now = _now()

    scored: list[tuple[Task, int]] = []
    deferred: list[tuple[Task, int]] = []
    for task in rows:
        account = accounts.get(task.account_id) if task.account_id else None
        if account and not account.enabled:
            continue
        if account and account.worker_id == worker.id:
            priority = 1
        elif account is None or account.worker_id is None:
            priority = 2
        else:
            # 账号绑在别的机器上：只有那台机器掉线、且允许失败转移时才借
            bound_alive = online.get(account.worker_id, False)
            if bound_alive or not allow_failover:
                continue
            priority = 3
        # 刚在这台机器上失败过的，先让别的机器试
        if task.last_worker_id == worker.id:
            created = _naive(_as_utc(task.created_at) or utcnow())
            if now - created > FAILOVER_GRACE:
                deferred.append((task, priority))
            continue
        scored.append((task, priority))
    scored.sort(key=lambda pair: (pair[1], pair[0].id))
    return scored if scored else deferred


def _claim_payload(session, task: Task, lease_seconds: int) -> dict:
    account = session.get(Account, task.account_id) if task.account_id else None
    return {
        "task": {
            "id": task.id,
            "source_url": task.source_url,
            "account_id": task.account_id,
            "account_name": account.name if account else None,
            "attempt": task.attempts,
            "lease_seconds": lease_seconds,
        },
        "mimo": {
            "base_url": _setting("mimo_base_url", MIMO_BASE_URL),
            "model": _setting("mimo_model", MIMO_MODEL),
            "api_key": _setting("mimo_api_key"),
        },
    }


def _agent_state() -> dict:
    with SessionLocal() as session:
        _reap_expired(session)
        workers = session.scalars(select(Worker).order_by(Worker.id.asc())).all()
        items = [_worker_out(w) for w in workers]
        online = any(item["online"] for item in items)
        message = "还没有抓取机连上来"
        if items:
            message = next((i["message"] or i["name"] for i in items if i["online"]), "抓取机都不在线")
        current = next((i["current_task_id"] for i in items if i["online"] and i["current_task_id"]), None)
        queued = session.scalar(select(func.count(Task.id)).where(Task.status == "queued")) or 0
        running = session.scalar(select(func.count(Task.id)).where(Task.status == "running")) or 0
    return {
        "agent_online": online,
        "agent_message": message,
        "agent_last_seen": max((i["last_seen"] for i in items if i["last_seen"]), default=None),
        "current_task_id": current,
        "queued": queued,
        "running": running,
        "workers": items,
    }


@router.get("/api/status")
def status(_user: User = Depends(current_user)) -> dict:
    state = _agent_state()
    return {k: state[k] for k in ("agent_online", "queued", "running", "workers")}


@router.get("/api/settings", dependencies=[Depends(require_admin)])
def get_settings() -> dict:
    key = _setting("mimo_api_key")
    masked = ""
    if key:
        masked = key[:4] + "…" + key[-4:] if len(key) > 10 else "已保存"
    return {
        "mimo_base_url": _setting("mimo_base_url", MIMO_BASE_URL),
        "mimo_model": _setting("mimo_model", MIMO_MODEL),
        "mimo_api_key_masked": masked,
        "agent_token": _setting("agent_token"),
        "failover_enabled": failover_enabled(),
        "max_attempts": default_max_attempts(),
        **_agent_state(),
    }


@router.put("/api/settings/mimo", dependencies=[Depends(require_admin)])
def save_mimo(body: MimoIn) -> dict:
    base_url = body.base_url.strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise HTTPException(400, "MiMo 地址要以 http:// 或 https:// 开头")
    _put_setting("mimo_base_url", base_url)
    _put_setting("mimo_model", body.model.strip() or "mimo-v2.6-pro")
    if body.api_key.strip():
        _put_setting("mimo_api_key", body.api_key.strip())
    return get_settings()


@router.post("/api/settings/mimo/test", dependencies=[Depends(require_admin)])
def test_mimo(body: MimoIn) -> dict:
    """用表单里的值试一次；密钥留空就用已保存的。"""
    base_url = body.base_url.strip().rstrip("/")
    model = body.model.strip()
    key = body.api_key.strip() or _setting("mimo_api_key")
    if not base_url.startswith(("http://", "https://")) or not model or not key:
        raise HTTPException(400, "地址、模型、密钥都要填")
    payload = {
        "model": model,
        "max_tokens": 8,
        "temperature": 0,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": "回复 ok"}],
    }
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "message": f"接口返回 {exc.code}：{detail}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"连不上：{exc}"}
    ms = int((time.monotonic() - started) * 1000)
    reply = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    return {"ok": True, "message": f"连通，耗时 {ms} ms，模型回复：{reply.strip()[:40]}"}


@router.post("/api/settings/agent-token/rotate", dependencies=[Depends(require_admin)])
def rotate_agent_token() -> dict:
    """换共享密钥：只影响没有单独签发密钥的机器。"""
    _put_setting("agent_token", secrets.token_urlsafe(24))
    return get_settings()


class SchedulerIn(BaseModel):
    failover_enabled: bool
    max_attempts: int = Field(ge=1, le=10)


@router.put("/api/settings/scheduler", dependencies=[Depends(require_admin)])
def save_scheduler(body: SchedulerIn) -> dict:
    _put_setting("failover_enabled", "1" if body.failover_enabled else "0")
    _put_setting("max_attempts", str(body.max_attempts))
    return get_settings()


# ---- 机器管理 ----

@router.get("/api/workers", dependencies=[Depends(require_admin)])
def list_workers() -> dict:
    return _agent_state()


@router.patch("/api/workers/{worker_id}", dependencies=[Depends(require_admin)])
def update_worker(worker_id: int, body: dict) -> dict:
    with SessionLocal() as session:
        worker = session.get(Worker, worker_id)
        if not worker:
            raise HTTPException(404, "抓取机不存在")
        if "name" in body:
            worker.name = str(body["name"]).strip()[:64] or worker.name
        if "enabled" in body:
            worker.enabled = bool(body["enabled"])
        session.commit()
        return _worker_out(worker)


@router.delete("/api/workers/{worker_id}", dependencies=[Depends(require_admin)])
def delete_worker(worker_id: int) -> dict:
    with SessionLocal() as session:
        worker = session.get(Worker, worker_id)
        if not worker:
            raise HTTPException(404, "抓取机不存在")
        if worker.uid == LEGACY_WORKER_UID:
            raise HTTPException(400, "默认机器不能删除，可以停用")
        session.execute(update(Account).where(Account.worker_id == worker_id).values(worker_id=None))
        session.delete(worker)
        session.commit()
    return {"ok": True}


@router.post("/api/workers/{worker_id}/token", dependencies=[Depends(require_admin)])
def issue_worker_token(worker_id: int) -> dict:
    """给单台机器签一把独立密钥，明文只返回这一次。"""
    with SessionLocal() as session:
        worker = session.get(Worker, worker_id)
        if not worker:
            raise HTTPException(404, "抓取机不存在")
        token = secrets.token_urlsafe(24)
        worker.token_hash = _hash_token(token)
        session.commit()
    return {"ok": True, "token": token}


# ---- 账号管理 ----

class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    worker_id: int | None = None
    enabled: bool = True
    note: str = Field("", max_length=256)


def _account_out(account: Account, names: dict[int, str]) -> dict:
    return {
        "id": account.id,
        "name": account.name,
        "worker_id": account.worker_id,
        "worker_name": names.get(account.worker_id) if account.worker_id else None,
        "enabled": account.enabled,
        "note": account.note,
    }


@router.get("/api/accounts")
def list_accounts(_user: User = Depends(current_user)) -> dict:
    with SessionLocal() as session:
        names = dict(session.execute(select(Worker.id, Worker.name)).all())
        rows = session.scalars(select(Account).order_by(Account.id.asc())).all()
        return {"items": [_account_out(a, names) for a in rows]}


@router.post("/api/accounts", dependencies=[Depends(require_admin)])
def create_account(body: AccountIn) -> dict:
    with SessionLocal() as session:
        if session.scalar(select(Account.id).where(Account.name == body.name.strip()).limit(1)):
            raise HTTPException(409, "账号名已存在")
        account = Account(
            name=body.name.strip(),
            worker_id=body.worker_id,
            enabled=body.enabled,
            note=body.note,
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        names = dict(session.execute(select(Worker.id, Worker.name)).all())
        return _account_out(account, names)


@router.patch("/api/accounts/{account_id}", dependencies=[Depends(require_admin)])
def update_account(account_id: int, body: AccountIn) -> dict:
    with SessionLocal() as session:
        account = session.get(Account, account_id)
        if not account:
            raise HTTPException(404, "账号不存在")
        account.name = body.name.strip()
        account.worker_id = body.worker_id
        account.enabled = body.enabled
        account.note = body.note
        session.commit()
        names = dict(session.execute(select(Worker.id, Worker.name)).all())
        return _account_out(account, names)


@router.delete("/api/accounts/{account_id}", dependencies=[Depends(require_admin)])
def delete_account(account_id: int) -> dict:
    with SessionLocal() as session:
        account = session.get(Account, account_id)
        if not account:
            raise HTTPException(404, "账号不存在")
        session.execute(update(Task).where(Task.account_id == account_id).values(account_id=None))
        session.delete(account)
        session.commit()
    return {"ok": True}


# ---- 抓取机协议 ----

@router.post("/api/agent/heartbeat")
def heartbeat(
    message: str = Form("在线"),
    current_task_id: int | None = Form(None),
    x_agent_token: str | None = Header(None),
    x_worker_uid: str | None = Header(None),
    x_worker_name: str | None = Header(None),
    x_code_version: str | None = Header(None),
) -> dict:
    with SessionLocal() as session:
        worker = _worker_from_headers(session, x_agent_token, x_worker_uid, x_worker_name, x_code_version)
        now = _now()
        worker.last_seen = now
        worker.message = message[:256]
        worker.current_task_id = current_task_id
        # 手里还有活就续租，别让别的机器把正在跑的任务收走
        if current_task_id:
            session.execute(
                update(Task)
                .where(
                    Task.id == current_task_id,
                    Task.status == "running",
                    Task.worker_id == worker.id,
                )
                .values(lease_expires_at=now + TASK_LEASE)
            )
        session.commit()
        return {"ok": True, "worker_id": worker.id, "lease_seconds": TASK_LEASE_SECONDS}


# 手机采集停用、换成抖悟空期间先不派任务，新任务留在队列里等
CLAIM_PAUSED = False


@router.post("/api/agent/claim")
def claim(
    x_agent_token: str | None = Header(None),
    x_worker_uid: str | None = Header(None),
    x_worker_name: str | None = Header(None),
    x_code_version: str | None = Header(None),
) -> dict:
    with SessionLocal() as session:
        worker = _worker_from_headers(session, x_agent_token, x_worker_uid, x_worker_name, x_code_version)
        worker.last_seen = _now()
        if CLAIM_PAUSED:
            session.commit()
            return {"task": None}
        _reap_expired(session)
        candidates = _eligible_tasks(session, worker)
        for task, priority in candidates[:CLAIM_TRIES]:
            now = _now()
            # 条件更新抢单：两台机器同时来只有一台能改成功
            took = session.execute(
                update(Task)
                .where(Task.id == task.id, Task.status == "queued")
                .values(
                    status="running",
                    worker_id=worker.id,
                    borrowed=(priority == 3),
                    attempts=Task.attempts + 1,
                    max_attempts=task.max_attempts or default_max_attempts(),
                    claimed_at=now,
                    lease_expires_at=now + TASK_LEASE,
                    started_at=now,
                    error_message=None,
                )
            ).rowcount
            session.commit()
            if not took:
                continue
            session.refresh(task)
            return _claim_payload(session, task, TASK_LEASE_SECONDS)
        session.commit()
        return {"task": None}


def _claim_owner(session, task_id: int, worker: Worker) -> Task:
    """只有正在执行这条任务的机器才能回传，租约过期被接管的会收到 409。"""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.worker_id != worker.id or task.status != "running":
        raise HTTPException(409, "任务已被其他机器接管")
    return task


@router.post("/api/agent/tasks/{task_id}/log")
def agent_log(
    task_id: int,
    message: str = Form(...),
    x_agent_token: str | None = Header(None),
    x_worker_uid: str | None = Header(None),
    x_worker_name: str | None = Header(None),
    x_code_version: str | None = Header(None),
) -> dict:
    with SessionLocal() as session:
        worker = _worker_from_headers(session, x_agent_token, x_worker_uid, x_worker_name, x_code_version)
        task = _claim_owner(session, task_id, worker)
        line = f"{utcnow().strftime('%H:%M:%S')}  {message}\n"
        task.log_text = ((task.log_text or "") + line)[-20000:]
        session.commit()
    return {"ok": True}


@router.post("/api/agent/tasks/{task_id}/meta")
def agent_meta(
    task_id: int,
    title: str = Form(""),
    params_json: str = Form(""),
    # 老抓取机不传这个字段，不传就不动
    prices_json: str | None = Form(None),
    x_agent_token: str | None = Header(None),
    x_worker_uid: str | None = Header(None),
    x_worker_name: str | None = Header(None),
    x_code_version: str | None = Header(None),
) -> dict:
    with SessionLocal() as session:
        worker = _worker_from_headers(session, x_agent_token, x_worker_uid, x_worker_name, x_code_version)
        task = _claim_owner(session, task_id, worker)
        task.title = title[:512] or None
        task.params_json = params_json or None
        if prices_json is not None:
            task.prices_json = prices_json or None
        session.commit()
    return {"ok": True}


@router.post("/api/agent/tasks/{task_id}/finish")
def finish(
    task_id: int,
    status: str = Form(...),
    error_message: str = Form(""),
    sku_count: int = Form(0),
    x_agent_token: str | None = Header(None),
    x_worker_uid: str | None = Header(None),
    x_worker_name: str | None = Header(None),
    x_code_version: str | None = Header(None),
) -> dict:
    if status not in ("success", "failed"):
        raise HTTPException(400, "状态只能是 success 或 failed")
    from app.api.tasks import _clear_task_files

    with SessionLocal() as session:
        worker = _worker_from_headers(session, x_agent_token, x_worker_uid, x_worker_name, x_code_version)
        task = _claim_owner(session, task_id, worker)
        task.sku_count = sku_count
        if status == "success":
            task.status = "success"
            task.error_message = None
            task.finished_at = utcnow()
            task.lease_expires_at = None
            session.commit()
            return {"ok": True, "requeued": False}

        # 失败：还有重试机会就换一台机器接着跑
        if failover_enabled() and task.attempts < (task.max_attempts or default_max_attempts()):
            _clear_task_files(task)
            for sku in list(task.skus):
                session.delete(sku)
            for image in list(task.page_images):
                session.delete(image)
            task.status = "queued"
            task.last_worker_id = worker.id
            task.worker_id = None
            task.borrowed = False
            task.claimed_at = None
            task.lease_expires_at = None
            task.started_at = None
            task.sku_count = 0
            task.debug_image_path = None
            task.title = None
            task.params_json = None
            task.prices_json = None
            task.error_message = error_message or "采集失败，等待其他机器重试"
            session.commit()
            return {"ok": True, "requeued": True}

        task.status = "failed"
        task.error_message = error_message or None
        task.finished_at = utcnow()
        task.lease_expires_at = None
        session.commit()
    return {"ok": True, "requeued": False}


def _pyc_bytes(source: bytes, filename: str, mtime: int) -> bytes:
    """把源码编译成独立的 .pyc：不带源码、不带 docstring、不带 assert。"""
    import importlib.util
    import marshal
    import struct

    code = compile(source, filename, "exec", optimize=2, dont_inherit=True)
    header = importlib.util.MAGIC_NUMBER + struct.pack("<III", 0, mtime & 0xFFFFFFFF, len(source))
    return header + marshal.dumps(code)


_OLD_LAUNCHER_SHIM = (
    "import runpy\n"
    "from pathlib import Path\n"
    "\n"
    'runpy.run_path(str(Path(__file__).with_suffix(".pyc")), run_name="__main__")\n'
)


def _bundle_zip() -> tuple[str, bytes]:
    """下发给抓取机的是编译后的字节码，安装目录里落不下明文源码。"""
    app_dir = Path(__file__).resolve().parents[1]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(app_dir.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(app_dir).as_posix()
            try:
                blob = _pyc_bytes(path.read_bytes(), rel, int(path.stat().st_mtime))
            except SyntaxError:
                continue
            # 固定时间戳：不然 zip 里记的是打包那一秒，哈希每次都变，抓取机每分钟都会重下一遍
            info = zipfile.ZipInfo(f"app/{rel}c", date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, blob)
        # 10-30 版的启动器只认 agent_entry.py，找不到就退回去跑安装目录里的初始程序。
        # 放一个转跳用的 .py，让旧启动器也能跑上字节码；新启动器和 refresh_code 会优先用 .pyc
        info = zipfile.ZipInfo("app/agent_entry.py", date_time=(2020, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, _OLD_LAUNCHER_SHIM)
    data = buf.getvalue()
    return hashlib.sha256(data).hexdigest(), data


@router.api_route("/api/agent/bundle", methods=["GET", "HEAD"])
def agent_bundle(x_agent_token: str | None = Header(None)) -> Response:
    _token_ok(x_agent_token)
    digest, data = _bundle_zip()
    return Response(content=data, media_type="application/zip", headers={"X-Bundle-Hash": digest})


@router.post("/api/agent/tasks/{task_id}/upload")
async def upload(
    task_id: int,
    kind: str = Form(...),
    name: str = Form(""),
    sort_order: int = Form(0),
    file: UploadFile = File(...),
    x_agent_token: str | None = Header(None),
    x_worker_uid: str | None = Header(None),
    x_worker_name: str | None = Header(None),
    x_code_version: str | None = Header(None),
) -> dict:
    if kind not in ("sku", "main", "detail", "debug"):
        raise HTTPException(400, "kind 不正确")
    from app.config import MEDIA_DIR
    from app.models import PageImage, Sku

    data = await file.read()
    with SessionLocal() as session:
        worker = _worker_from_headers(session, x_agent_token, x_worker_uid, x_worker_name, x_code_version)
        task = _claim_owner(session, task_id, worker)
        if kind == "sku":
            rel = f"skus/{task_id}/{sort_order:02d}.png"
            path = MEDIA_DIR / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            # 幂等：同一格重传只更新，不新增
            row = session.scalar(select(Sku).where(Sku.task_id == task_id, Sku.sort_order == sort_order))
            if row:
                row.name = name[:120]
                row.image_path = rel
            else:
                session.add(Sku(task_id=task_id, name=name[:120], image_path=rel, sort_order=sort_order))
            task.sku_count = max(task.sku_count or 0, sort_order + 1)
        elif kind == "debug":
            rel = f"debug/{task_id}.png"
            path = MEDIA_DIR / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            task.debug_image_path = rel
        else:
            rel = f"tasks/{task_id}/{kind}/{sort_order:02d}.jpg"
            path = MEDIA_DIR / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            row = session.scalar(
                select(PageImage).where(
                    PageImage.task_id == task_id, PageImage.kind == kind, PageImage.sort_order == sort_order
                )
            )
            if row:
                row.image_path = rel
            else:
                session.add(PageImage(task_id=task_id, kind=kind, image_path=rel, sort_order=sort_order))
        session.commit()
    return {"ok": True, "path": rel}


def reaper_loop(stop) -> None:
    """后台每分钟回收一次过期租约，机器全掉线时也能把任务放回队列。"""
    while not stop.wait(60):
        try:
            with SessionLocal() as session:
                _reap_expired(session)
        except Exception:  # noqa: BLE001
            continue

