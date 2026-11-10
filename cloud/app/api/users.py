"""管理员给客户开账号、设到期时间和额度。"""

from __future__ import annotations

import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from app.api.auth import drop_sessions, hash_password, require_admin, user_out
from app.db import SessionLocal
from app.models import Task, User

router = APIRouter(prefix="/api/users", tags=["users"], dependencies=[Depends(require_admin)])

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-.@一-鿿]{2,32}$")


class UserCreate(BaseModel):
    username: str = Field(max_length=32)
    password: str = Field(min_length=6, max_length=128)
    expires_at: datetime | None = None
    quota_total: int | None = Field(None, ge=0)
    daily_limit: int | None = Field(None, ge=0)
    note: str = Field("", max_length=256)


class UserPatch(BaseModel):
    enabled: bool | None = None
    expires_at: datetime | None = None
    quota_total: int | None = Field(None, ge=0)
    quota_used: int | None = Field(None, ge=0)
    daily_limit: int | None = Field(None, ge=0)
    note: str | None = Field(None, max_length=256)


class ResetIn(BaseModel):
    password: str = Field(min_length=6, max_length=128)


def _get(session, user_id: int) -> User:
    user = session.get(User, user_id)
    if not user:
        raise HTTPException(404, "账号不存在")
    return user


def _with_tasks(user: User, session) -> dict:
    out = user_out(user, session)
    out["task_count"] = session.scalar(select(func.count(Task.id)).where(Task.user_id == user.id)) or 0
    return out


@router.get("")
def list_users() -> list[dict]:
    with SessionLocal() as session:
        rows = session.scalars(select(User).order_by(User.role.asc(), User.id.desc())).all()
        return [_with_tasks(u, session) for u in rows]


@router.post("")
def create_user(body: UserCreate) -> dict:
    username = body.username.strip()
    if not _USERNAME_RE.match(username):
        raise HTTPException(400, "账号 2-32 位，可用中文、字母、数字和 _ - . @")
    with SessionLocal() as session:
        if session.scalar(select(User.id).where(User.username == username)):
            raise HTTPException(409, "账号已存在")
        user = User(
            username=username,
            password_hash=hash_password(body.password),
            role="customer",
            expires_at=body.expires_at,
            quota_total=body.quota_total,
            daily_limit=body.daily_limit,
            note=body.note.strip(),
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        return _with_tasks(user, session)


@router.patch("/{user_id}")
def patch_user(user_id: int, body: UserPatch, admin: User = Depends(require_admin)) -> dict:
    fields = body.model_fields_set
    with SessionLocal() as session:
        user = _get(session, user_id)
        if user.id == admin.id and body.enabled is False:
            raise HTTPException(400, "不能停用自己")
        # 显式传 null 表示改成不限，没传的字段不动
        for name in ("expires_at", "quota_total", "daily_limit"):
            if name in fields:
                setattr(user, name, getattr(body, name))
        if body.quota_used is not None:
            user.quota_used = body.quota_used
        if body.note is not None:
            user.note = body.note.strip()
        if body.enabled is not None:
            user.enabled = body.enabled
            if not body.enabled:
                drop_sessions(session, user.id)
        session.commit()
        session.refresh(user)
        return _with_tasks(user, session)


@router.post("/{user_id}/reset-password")
def reset_password(user_id: int, body: ResetIn) -> dict:
    with SessionLocal() as session:
        user = _get(session, user_id)
        user.password_hash = hash_password(body.password)
        drop_sessions(session, user.id)
        session.commit()
    return {"ok": True}


@router.delete("/{user_id}")
def delete_user(user_id: int, admin: User = Depends(require_admin)) -> dict:
    with SessionLocal() as session:
        user = _get(session, user_id)
        if user.id == admin.id:
            raise HTTPException(400, "不能删除自己")
        if user.role == "admin":
            admins = session.scalar(select(func.count(User.id)).where(User.role == "admin")) or 0
            if admins <= 1:
                raise HTTPException(400, "至少保留一个管理员")
        # 任务保留给管理员查看
        session.execute(update(Task).where(Task.user_id == user.id).values(user_id=None))
        drop_sessions(session, user.id)
        session.delete(user)
        session.commit()
    return {"ok": True}
