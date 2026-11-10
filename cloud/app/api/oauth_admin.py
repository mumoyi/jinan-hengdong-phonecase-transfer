"""后台管理：开放平台应用（OAuth client）的增删改查。"""

from __future__ import annotations

import hashlib
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.auth import require_admin
from app.db import SessionLocal
from app.models import ApiToken, OAuthClient, OAuthCode, User, utcnow

router = APIRouter(prefix="/api/oauth", tags=["oauth-admin"])


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    redirect_uris: list[str] = Field(default_factory=list, max_length=20)


def _out(client: OAuthClient) -> dict:
    return {
        "client_id": client.client_id,
        "name": client.name,
        "redirect_uris": [line for line in (client.redirect_uris or "").splitlines() if line],
        "enabled": client.enabled,
        "created_at": client.created_at,
    }


def _clean(uris: list[str]) -> str:
    seen: list[str] = []
    for raw in uris:
        uri = raw.strip()
        if not uri:
            continue
        if not uri.startswith(("https://", "http://")):
            raise HTTPException(400, f"回调地址要以 http:// 或 https:// 开头：{uri}")
        if uri not in seen:
            seen.append(uri)
    if not seen:
        raise HTTPException(400, "至少填一个回调地址")
    return "\n".join(seen)


@router.get("/clients", dependencies=[Depends(require_admin)])
def list_clients() -> dict:
    with SessionLocal() as session:
        rows = session.scalars(select(OAuthClient).order_by(OAuthClient.created_at.desc())).all()
        return {"items": [_out(c) for c in rows]}


@router.post("/clients", dependencies=[Depends(require_admin)])
def create_client(body: ClientIn, admin: User = Depends(require_admin)) -> dict:
    with SessionLocal() as session:
        client_id = "app_" + secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        client = OAuthClient(
            client_id=client_id,
            client_secret_hash=_hash(secret),
            name=body.name.strip()[:128],
            redirect_uris=_clean(body.redirect_uris),
            created_by=admin.id,
        )
        session.add(client)
        session.commit()
        # 明文 secret 只在这里出现一次
        return {**_out(client), "client_secret": secret}


@router.patch("/clients/{client_id}", dependencies=[Depends(require_admin)])
def update_client(client_id: str, body: ClientIn) -> dict:
    with SessionLocal() as session:
        client = session.get(OAuthClient, client_id)
        if not client:
            raise HTTPException(404, "应用不存在")
        client.name = body.name.strip()[:128]
        client.redirect_uris = _clean(body.redirect_uris)
        session.commit()
        return _out(client)


@router.post("/clients/{client_id}/rotate", dependencies=[Depends(require_admin)])
def rotate_secret(client_id: str) -> dict:
    with SessionLocal() as session:
        client = session.get(OAuthClient, client_id)
        if not client:
            raise HTTPException(404, "应用不存在")
        secret = secrets.token_urlsafe(32)
        client.client_secret_hash = _hash(secret)
        session.commit()
        return {"ok": True, "client_secret": secret}


@router.delete("/clients/{client_id}", dependencies=[Depends(require_admin)])
def delete_client(client_id: str) -> dict:
    with SessionLocal() as session:
        client = session.get(OAuthClient, client_id)
        if not client:
            raise HTTPException(404, "应用不存在")
        now = utcnow()
        for token in session.scalars(select(ApiToken).where(ApiToken.client_id == client_id)).all():
            token.revoked_at = token.revoked_at or now
        for code in session.scalars(select(OAuthCode).where(OAuthCode.client_id == client_id)).all():
            session.delete(code)
        session.delete(client)
        session.commit()
    return {"ok": True}


@router.post("/clients/{client_id}/toggle", dependencies=[Depends(require_admin)])
def toggle_client(client_id: str, enabled: bool = True) -> dict:
    with SessionLocal() as session:
        client = session.get(OAuthClient, client_id)
        if not client:
            raise HTTPException(404, "应用不存在")
        client.enabled = enabled
        session.commit()
        return _out(client)

