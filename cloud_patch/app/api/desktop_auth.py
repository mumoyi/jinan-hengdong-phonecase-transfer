"""First-party desktop login; credentials never require an OAuth client secret."""
import hashlib
import secrets
from datetime import timedelta
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, text, update
from app.db import SessionLocal
from app.models import ApiToken, User, utcnow
from app.api.auth import (verify_password, account_problem, as_utc,
                          _client_ip, _check_lock, _record_fail, _fails, _fails_lock)

router = APIRouter(prefix="/desktop", tags=["桌面账号"])
PREFIX = "jinan-desktop:"


def hashed(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class Refresh(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=256)


def issue(session, user, family):
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = utcnow()
    session.add_all([
        ApiToken(token_hash=hashed(access),kind="access",user_id=user.id,client_id=family,scope="desktop",expires_at=now+timedelta(hours=1)),
        ApiToken(token_hash=hashed(refresh),kind="refresh",user_id=user.id,client_id=family,scope="desktop",expires_at=now+timedelta(days=60)),
    ])
    return {"access_token":access,"refresh_token":refresh,"token_type":"Bearer","expires_in":3600,
            "user":{"id":user.id,"username":user.username,"expires_at":as_utc(user.expires_at)}}


@router.post("/login")
def login(body: Login, request: Request):
    name = body.username.strip()
    key = f"{_client_ip(request)}|{name.lower()}"
    _check_lock(key)
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.username==name))
        if not user or not verify_password(body.password,user.password_hash):
            _record_fail(key)
            raise HTTPException(401,"账号或密码错误")
        problem = account_problem(user)
        if problem:
            raise HTTPException(403,problem)
        with _fails_lock:
            _fails.pop(key,None)
        user.last_login_at=utcnow()
        result=issue(session,user,PREFIX+secrets.token_hex(16))
        session.commit()
        return result


@router.post("/refresh")
def refresh(body: Refresh):
    with SessionLocal() as session:
        # Serialize token consumption across workers on the existing SQLite DB.
        session.execute(text("BEGIN IMMEDIATE"))
        row=session.scalar(select(ApiToken).where(ApiToken.token_hash==hashed(body.refresh_token),ApiToken.kind=="refresh"))
        if not row or not row.client_id.startswith(PREFIX) or row.revoked_at or as_utc(row.expires_at)<=utcnow():
            raise HTTPException(401,"登录已失效，请重新登录")
        user=session.get(User,row.user_id)
        problem=account_problem(user) if user else "账号不存在"
        if problem:
            raise HTTPException(403,problem)
        row.revoked_at=utcnow()
        result=issue(session,user,row.client_id)
        session.commit()
        return result


@router.post("/logout")
def logout(body: Refresh):
    with SessionLocal() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        row=session.scalar(select(ApiToken).where(ApiToken.token_hash==hashed(body.refresh_token),ApiToken.kind=="refresh"))
        if row and row.client_id.startswith(PREFIX):
            session.execute(update(ApiToken).where(ApiToken.client_id==row.client_id).values(revoked_at=utcnow()))
            session.commit()
    return {"ok":True}
