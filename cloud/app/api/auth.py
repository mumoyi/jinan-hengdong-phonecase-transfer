"""后台账号登录。抓取机接口不走这里，用 X-Agent-Token。"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

from app.config import ADMIN_PASSWORD, ADMIN_USERNAME, COOKIE_SECURE
from app.db import SessionLocal
from app.models import Task, User, UserSession, utcnow

router = APIRouter(tags=["auth"])

COOKIE = "sku_session"
SESSION_TTL = timedelta(days=7)
BEIJING = timezone(timedelta(hours=8))

# 同一 IP + 账号连续失败 5 次，锁 5 分钟
_MAX_FAILS = 5
_LOCK_SECONDS = 300
_fails: dict[str, tuple[int, float]] = {}
_fails_lock = threading.Lock()


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(digest.hex(), digest_hex)


def account_problem(user: User) -> str | None:
    """账号不能用时返回原因。"""
    if not user.enabled:
        return "账号已停用，请联系管理员"
    expires = as_utc(user.expires_at)
    if expires and expires <= utcnow():
        return f"账号已于 {expires.astimezone(BEIJING):%Y-%m-%d %H:%M} 到期，请联系管理员"
    return None


def beijing_day_start() -> datetime:
    now = datetime.now(BEIJING)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def today_count(session, user_id: int) -> int:
    return session.scalar(
        select(func.count(Task.id)).where(Task.user_id == user_id, Task.created_at >= beijing_day_start())
    ) or 0


def drop_sessions(session, user_id: int) -> None:
    session.execute(delete(UserSession).where(UserSession.user_id == user_id))


def ensure_admin() -> None:
    with SessionLocal() as session:
        if session.scalar(select(User.id).where(User.role == "admin").limit(1)):
            return
        password = ADMIN_PASSWORD or secrets.token_urlsafe(12)
        session.add(User(username=ADMIN_USERNAME, password_hash=hash_password(password), role="admin"))
        session.commit()
    if not ADMIN_PASSWORD:
        print(f"[sku] 已创建管理员 {ADMIN_USERNAME}，初始密码：{password}（登录后请修改）", flush=True)


def current_user(request: Request) -> User:
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "未登录")
    with SessionLocal() as session:
        row = session.get(UserSession, token)
        if not row or as_utc(row.expires_at) <= utcnow():
            raise HTTPException(401, "登录已过期，请重新登录")
        user = session.get(User, row.user_id)
        problem = account_problem(user) if user else "账号不存在"
        if problem:
            session.delete(row)
            session.commit()
            raise HTTPException(401, problem)
        session.expunge(user)
        return user


def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "需要管理员权限")
    return user


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "-"


def _check_lock(key: str) -> None:
    with _fails_lock:
        count, until = _fails.get(key, (0, 0.0))
        if count >= _MAX_FAILS and until > time.time():
            wait = int(until - time.time()) + 1
            raise HTTPException(429, f"密码错误次数过多，请 {wait} 秒后再试")


def _record_fail(key: str) -> None:
    with _fails_lock:
        count, until = _fails.get(key, (0, 0.0))
        if until and until <= time.time():
            count = 0
        count += 1
        _fails[key] = (count, time.time() + _LOCK_SECONDS)


class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)


@router.post("/api/login")
def login(body: LoginIn, request: Request, response: Response) -> dict:
    username = body.username.strip()
    key = f"{_client_ip(request)}|{username.lower()}"
    _check_lock(key)
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.username == username))
        if not user or not verify_password(body.password, user.password_hash):
            _record_fail(key)
            raise HTTPException(401, "账号或密码错误")
        problem = account_problem(user)
        if problem:
            raise HTTPException(403, problem)
        with _fails_lock:
            _fails.pop(key, None)
        now = utcnow()
        session.execute(delete(UserSession).where(UserSession.expires_at <= now))
        token = secrets.token_urlsafe(32)
        session.add(UserSession(token=token, user_id=user.id, expires_at=now + SESSION_TTL))
        user.last_login_at = now
        session.commit()
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=int(SESSION_TTL.total_seconds()),
        path="/",
    )
    return {"ok": True}


@router.post("/api/logout")
def logout(request: Request, response: Response) -> dict:
    token = request.cookies.get(COOKIE)
    if token:
        with SessionLocal() as session:
            session.execute(delete(UserSession).where(UserSession.token == token))
            session.commit()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


def user_out(user: User, session) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "enabled": user.enabled,
        "expires_at": as_utc(user.expires_at),
        "quota_total": user.quota_total,
        "quota_used": user.quota_used,
        "daily_limit": user.daily_limit,
        "today_used": today_count(session, user.id),
        "note": user.note,
        "created_at": as_utc(user.created_at),
        "last_login_at": as_utc(user.last_login_at),
    }


@router.get("/api/me")
def me(user: User = Depends(current_user)) -> dict:
    with SessionLocal() as session:
        return user_out(user, session)


class PasswordIn(BaseModel):
    old_password: str = Field(max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


@router.put("/api/me/password")
def change_password(body: PasswordIn, request: Request, user: User = Depends(current_user)) -> dict:
    with SessionLocal() as session:
        row = session.get(User, user.id)
        if not verify_password(body.old_password, row.password_hash):
            raise HTTPException(400, "原密码不正确")
        row.password_hash = hash_password(body.new_password)
        # 其他设备上的登录全部失效，保留当前这个
        keep = request.cookies.get(COOKIE)
        session.execute(delete(UserSession).where(UserSession.user_id == user.id, UserSession.token != keep))
        session.commit()
    return {"ok": True}
