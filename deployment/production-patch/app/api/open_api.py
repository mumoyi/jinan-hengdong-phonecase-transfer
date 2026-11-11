"""对外开放接口：OAuth2 授权码换 token，然后提交任务、取素材、查额度。

挂在 /open 下，和内部的 /api 完全分开。内部接口依旧不暴露 schema。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import tempfile
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import selectinload

from app.api.auth import (
    BEIJING,
    COOKIE,
    account_problem,
    beijing_day_start,
    today_count,
)
from app.api.cloud import default_max_attempts
from app.api.media import KIND_LABEL, _entries, _file, _folder, _stream_zip
from app.api.tasks import create_task_core, load_prices, normalize_url
from app.config import ALLOWED_ORIGINS, MEDIA_DIR, PUBLIC_BASE_URL, PUBLIC_PREFIX
from app.db import SessionLocal
from app.models import DesktopTaskRequest, ApiToken, OAuthClient, OAuthCode, PageImage, Sku, Task, User, UserSession, utcnow

ACCESS_TTL = timedelta(days=30)
REFRESH_TTL = timedelta(days=60)
CODE_TTL = timedelta(minutes=10)

open_app = FastAPI(
    title="抖音 SKU 采集开放接口",
    version="1.0",
    description="用 OAuth2 授权码流程拿到 access_token 后，可以提交采集任务、取回素材、查询额度。",
    docs_url="/docs",
    redoc_url=None,
    openapi_url="/openapi.json",
)

if ALLOWED_ORIGINS:
    from fastapi.middleware.cors import CORSMiddleware

    open_app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )

router = APIRouter()


def _now():
    return utcnow()


def _naive(value):
    return value.replace(tzinfo=None) if value and value.tzinfo else value


def _as_utc(value):
    from datetime import timezone

    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _redirect_uris(client: OAuthClient) -> list[str]:
    return [line.strip() for line in (client.redirect_uris or "").splitlines() if line.strip()]


def _oauth_error(code: str, message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": code, "error_description": message}, status_code=status)


# ---- 授权 ----

def _session_user(request: Request) -> User | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    with SessionLocal() as session:
        row = session.get(UserSession, token)
        if not row or _as_utc(row.expires_at) <= utcnow():
            return None
        user = session.get(User, row.user_id)
        if not user or account_problem(user):
            return None
        session.expunge(user)
        return user


@router.get("/oauth/authorize", summary="1. 发起授权（浏览器打开）", tags=["授权"])
def authorize(
    request: Request,
    response_type: str = Query(""),
    client_id: str = Query(""),
    redirect_uri: str = Query(""),
    state: str = Query(""),
    scope: str = Query(""),
    code_challenge: str = Query(""),
    code_challenge_method: str = Query(""),
):
    if response_type != "code":
        return _oauth_error("unsupported_response_type", "只支持 response_type=code")
    with SessionLocal() as session:
        client = session.get(OAuthClient, client_id)
        if not client or not client.enabled:
            return _oauth_error("invalid_client", "应用不存在或已停用", 401)
        if redirect_uri not in _redirect_uris(client):
            return _oauth_error("invalid_request", "redirect_uri 未登记")
        client_name = client.name or client_id

    target = request.url.path + ("?" + request.url.query if request.url.query else "")
    user = _session_user(request)
    if not user:
        # 前端登录页支持 ?redirect=，登录完回到这里继续授权
        login = f"{PUBLIC_PREFIX}/login?" + urlencode({"redirect": target})
        return RedirectResponse(login, status_code=302)

    fields = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": scope,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
    }
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">' for k, v in fields.items()
    )
    client_label = html.escape(client_name)
    body = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权 - 抖音 SKU 采集</title>
<style>
:root{{color-scheme:light dark}}
body{{font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;
margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh;background:#f6f7f9;color:#1f2329}}
.card{{background:#fff;border-radius:14px;padding:28px;max-width:420px;width:calc(100% - 48px);
box-shadow:0 8px 28px rgba(0,0,0,.08)}}
h1{{font-size:18px;margin:0 0 6px}}
p{{margin:0 0 18px;color:#606266;font-size:14px}}
.badge{{display:inline-block;background:#eef4ff;color:#2f5bea;border-radius:6px;padding:2px 8px;font-size:13px}}
.actions{{display:flex;gap:10px;margin-top:22px}}
button{{flex:1;height:40px;border-radius:8px;border:1px solid #dcdfe6;background:#fff;font-size:15px;cursor:pointer}}
button.primary{{background:#2f5bea;border-color:#2f5bea;color:#fff}}
@media (prefers-color-scheme:dark){{
body{{background:#161719;color:#e5e6eb}}.card{{background:#212225;box-shadow:none}}
p{{color:#a3a6ad}}button{{background:#2b2c30;border-color:#3a3b40;color:#e5e6eb}}
.badge{{background:#1e2a44;color:#8fb0ff}}}}
</style></head>
<body><div class="card">
<h1>授权登录</h1>
<p>应用 <span class="badge">{client_label}</span> 申请使用你的账号
<b>{html.escape(user.username)}</b>。授权后它可以提交采集任务、读取采集结果和额度。</p>
<form method="post" action="{PUBLIC_PREFIX}/open/oauth/approve">
{hidden}
<div class="actions">
<button type="submit" name="decision" value="deny">拒绝</button>
<button type="submit" name="decision" value="allow" class="primary">同意授权</button>
</div></form></div></body></html>"""
    return HTMLResponse(body)


@router.post("/oauth/approve", summary="2. 提交授权确认", tags=["授权"])
def approve(
    request: Request,
    client_id: str = Form(""),
    redirect_uri: str = Form(""),
    state: str = Form(""),
    scope: str = Form(""),
    code_challenge: str = Form(""),
    code_challenge_method: str = Form(""),
    decision: str = Form("allow"),
):
    user = _session_user(request)
    if not user:
        login = f"{PUBLIC_PREFIX}/login"
        return RedirectResponse(login, status_code=302)
    with SessionLocal() as session:
        client = session.get(OAuthClient, client_id)
        if not client or not client.enabled or redirect_uri not in _redirect_uris(client):
            return _oauth_error("invalid_request", "应用或回调地址不正确")
        if decision != "allow":
            params = {"error": "access_denied", "state": state}
            return RedirectResponse(f"{redirect_uri}?{urlencode(params)}", status_code=302)
        code = secrets.token_urlsafe(32)
        session.add(
            OAuthCode(
                code=code,
                client_id=client_id,
                user_id=user.id,
                redirect_uri=redirect_uri,
                scope=scope[:256],
                code_challenge=code_challenge[:128],
                code_challenge_method=code_challenge_method[:16],
                expires_at=_now() + CODE_TTL,
            )
        )
        session.commit()
    params = {"code": code}
    if state:
        params["state"] = state
    return RedirectResponse(f"{redirect_uri}?{urlencode(params)}", status_code=302)


def _verify_client(session, client_id: str, client_secret: str) -> OAuthClient:
    client = session.get(OAuthClient, client_id)
    if not client or not client.enabled:
        raise _ClientError("invalid_client", "应用不存在或已停用")
    if not hmac.compare_digest(client.client_secret_hash, _hash(client_secret or "")):
        raise _ClientError("invalid_client", "client_secret 不正确")
    return client


class _ClientError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message


def _issue(session, user_id: int, client_id: str, scope: str, parent_id: int | None) -> dict:
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    now = _now()
    session.add(
        ApiToken(
            token_hash=_hash(access),
            kind="access",
            parent_id=parent_id,
            user_id=user_id,
            client_id=client_id,
            scope=scope,
            expires_at=now + ACCESS_TTL,
        )
    )
    session.add(
        ApiToken(
            token_hash=_hash(refresh),
            kind="refresh",
            user_id=user_id,
            client_id=client_id,
            scope=scope,
            expires_at=now + REFRESH_TTL,
        )
    )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh,
        "scope": scope,
    }


@router.post("/oauth/token", summary="3. 用 code 换 access_token / 刷新令牌", tags=["授权"])
def token(
    grant_type: str = Form(""),
    code: str = Form(""),
    redirect_uri: str = Form(""),
    client_id: str = Form(""),
    client_secret: str = Form(""),
    code_verifier: str = Form(""),
    refresh_token: str = Form(""),
):
    try:
        with SessionLocal() as session:
            client = _verify_client(session, client_id, client_secret)
            if grant_type == "authorization_code":
                row = session.get(OAuthCode, code)
                if not row or row.used_at or _as_utc(row.expires_at) <= utcnow():
                    raise _ClientError("invalid_grant", "授权码无效或已过期")
                if row.client_id != client.client_id or row.redirect_uri != redirect_uri:
                    raise _ClientError("invalid_grant", "授权码与请求不匹配")
                if row.code_challenge:
                    expected = _b64url(hashlib.sha256(code_verifier.encode()).digest())
                    if not hmac.compare_digest(expected, row.code_challenge):
                        raise _ClientError("invalid_grant", "PKCE 校验失败")
                row.used_at = utcnow()
                user = session.get(User, row.user_id)
                if not user or account_problem(user):
                    raise _ClientError("invalid_grant", "账号不可用")
                payload = _issue(session, row.user_id, client.client_id, row.scope, None)
                session.commit()
                return payload
            if grant_type == "refresh_token":
                row = session.scalar(
                    select(ApiToken).where(ApiToken.token_hash == _hash(refresh_token or ""), ApiToken.kind == "refresh")
                )
                if not row or row.revoked_at or _as_utc(row.expires_at) <= utcnow():
                    raise _ClientError("invalid_grant", "刷新令牌无效或已过期")
                if row.client_id != client.client_id:
                    raise _ClientError("invalid_grant", "刷新令牌不属于该应用")
                user = session.get(User, row.user_id)
                if not user or account_problem(user):
                    raise _ClientError("invalid_grant", "账号不可用")
                row.revoked_at = utcnow()
                payload = _issue(session, row.user_id, client.client_id, row.scope, None)
                session.commit()
                return payload
            raise _ClientError("unsupported_grant_type", "只支持 authorization_code 和 refresh_token")
    except _ClientError as exc:
        status = 401 if exc.code == "invalid_client" else 400
        return _oauth_error(exc.code, exc.message, status)


# ---- Bearer 鉴权 ----

class ApiUser:
    """脱离 session 之后还要用的用户快照，避免 DetachedInstanceError。"""

    def __init__(self, user_id: int, username: str) -> None:
        self.id = user_id
        self.username = username


def require_api_user(authorization: str | None = Header(None)) -> ApiUser:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "缺少 Authorization: Bearer <token>")
    token = authorization.split(" ", 1)[1].strip()
    with SessionLocal() as session:
        row = session.scalar(
            select(ApiToken).where(ApiToken.token_hash == _hash(token), ApiToken.kind == "access")
        )
        if not row or row.revoked_at or _as_utc(row.expires_at) <= utcnow():
            raise HTTPException(401, "token 无效或已过期")
        user = session.get(User, row.user_id)
        problem = account_problem(user) if user else "账号不存在"
        if problem:
            raise HTTPException(403, problem)
        row.last_used_at = utcnow()
        snapshot = ApiUser(user.id, user.username)
        session.commit()
        return snapshot


# ---- 业务接口 ----

def _own(session, task_id: int, user: ApiUser) -> Task:
    task = session.scalar(
        select(Task)
        .where(Task.id == task_id, Task.user_id == user.id)
        .options(selectinload(Task.skus), selectinload(Task.page_images))
    )
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


def _params(task: Task) -> list[dict]:
    try:
        rows = json.loads(task.params_json or "[]")
    except ValueError:
        return []
    return [{"name": str(r[0]), "value": str(r[1])} for r in rows if len(r) == 2]


def _image_url(task_id: int, kind: str, index: int) -> str:
    return f"{PUBLIC_PREFIX}/open/v1/tasks/{task_id}/images/{kind}/{index}"


def _task_json(task: Task) -> dict:
    from app.api.cloud import _as_utc as as_utc

    skus = [
        {"index": n, "name": s.name, "sort_order": s.sort_order, "image_url": _image_url(task.id, "sku", n)}
        for n, s in enumerate(task.skus)
    ]
    pages: dict[str, list] = {"main": [], "detail": []}
    for kind in ("main", "detail"):
        images = [i for i in task.page_images if i.kind == kind]
        pages[kind] = [
            {"index": n, "image_url": _image_url(task.id, kind, n)} for n, _ in enumerate(images)
        ]
    return {
        "task_id": task.id,
        "source_url": task.source_url,
        "status": task.status,
        "title": task.title,
        "error": task.error_message,
        "attempts": task.attempts or 0,
        "borrowed": bool(task.borrowed),
        "created_at": as_utc(task.created_at),
        "started_at": as_utc(task.started_at),
        "finished_at": as_utc(task.finished_at),
        "sku_count": task.sku_count,
        "skus": skus,
        "main": pages["main"],
        "detail": pages["detail"],
    }


class OpenTaskIn(BaseModel):
    url: str = Field(min_length=8, max_length=1024)
    account_id: int | None = None
    idempotency_key: str | None = Field(None, min_length=1, max_length=128)


class OpenExportIn(BaseModel):
    task_ids: list[int] = Field(default_factory=list, max_length=50)
    kind: str = Field("", pattern="^(|main|detail|sku)$")


@router.get("/v1/me", summary="当前账号信息", tags=["账号"])
def me(user: ApiUser = Depends(require_api_user)) -> dict:
    with SessionLocal() as session:
        row = session.get(User, user.id)
        return {
            "id": row.id,
            "username": row.username,
            "expires_at": _as_utc(row.expires_at),
            "created_at": _as_utc(row.created_at),
        }


@router.get("/v1/me/quota", summary="查询当天还能采集多少", tags=["账号"])
def quota(user: ApiUser = Depends(require_api_user)) -> dict:
    with SessionLocal() as session:
        row = session.get(User, user.id)
        today = today_count(session, row.id)
        total = row.quota_total
        limit = row.daily_limit
        total_left = None if total is None else max(0, total - (row.quota_used or 0))
        day_left = None if limit is None else max(0, limit - today)
        candidates = [v for v in (total_left, day_left) if v is not None]
        remaining = min(candidates) if candidates else None
        tomorrow = beijing_day_start() + timedelta(days=1)
        return {
            "quota_total": total,
            "quota_used": row.quota_used or 0,
            "quota_remaining": total_left,
            "daily_limit": limit,
            "today_used": today,
            "daily_remaining": day_left,
            "effective_remaining": remaining,
            "unlimited": remaining is None,
            "reset_at": tomorrow.astimezone(BEIJING),
            "can_collect": (remaining is None or remaining > 0) and not account_problem(row),
        }


@router.post("/v1/tasks", summary="提交采集任务", tags=["任务"])
def submit(body: OpenTaskIn, user: ApiUser = Depends(require_api_user)) -> dict:
    url = normalize_url(body.url)
    with SessionLocal() as session:
        if not body.idempotency_key:
            task = create_task_core(session, user.id, url, body.account_id)
            return {"task_id": task.id, "status": task.status}
        # Acquire the same lock as website creates before taking the SQLite write lock.
        from app.api.tasks import _create_lock
        with _create_lock:
            session.execute(text("BEGIN IMMEDIATE"))
            fingerprint = json.dumps([url, body.account_id], ensure_ascii=False)
            previous = session.get(DesktopTaskRequest, (user.id, body.idempotency_key))
            if previous:
                if previous.request_body != fingerprint:
                    raise HTTPException(409, "同一提交标识对应的商品链接不同")
                task = session.get(Task, previous.task_id)
                if not task:
                    raise HTTPException(409, "该采集任务已删除，请使用新的提交标识")
                return {"task_id": task.id, "status": task.status}
            task = create_task_core(session, user.id, url, body.account_id, commit=False)
            session.add(DesktopTaskRequest(user_id=user.id, request_key=body.idempotency_key,
                                          request_body=fingerprint, task_id=task.id))
            session.commit()
            return {"task_id": task.id, "status": task.status}


@router.get("/v1/tasks", summary="任务列表", tags=["任务"])
def list_tasks(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=50),
    status: str = Query("", max_length=16),
    user: ApiUser = Depends(require_api_user),
) -> dict:
    with SessionLocal() as session:
        stmt = select(Task).where(Task.user_id == user.id)
        if status:
            stmt = stmt.where(Task.status == status)
        total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = session.scalars(
            stmt.options(selectinload(Task.skus), selectinload(Task.page_images))
            .order_by(Task.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        ).all()
        return {
            "total": total,
            "page": page,
            "size": size,
            "items": [
                {
                    "task_id": t.id,
                    "status": t.status,
                    "title": t.title,
                    "source_url": t.source_url,
                    "sku_count": t.sku_count,
                    "created_at": _as_utc(t.created_at),
                }
                for t in rows
            ],
        }


@router.get("/v1/tasks/{task_id}", summary="任务详情与图片清单", tags=["任务"])
def get_task(task_id: int, user: ApiUser = Depends(require_api_user)) -> dict:
    with SessionLocal() as session:
        return _task_json(_own(session, task_id, user))


@router.post("/v1/tasks/{task_id}/retry", summary="重试任务", tags=["任务"])
def retry(task_id: int, user: ApiUser = Depends(require_api_user)) -> dict:
    from app.api.tasks import _clear_task_files

    with SessionLocal() as session:
        task = _own(session, task_id, user)
        if task.status in ("running", "queued"):
            raise HTTPException(409, "任务还在排队或采集中")
        _clear_task_files(task)
        task.skus.clear()
        task.page_images.clear()
        task.title = None
        task.params_json = None
        task.prices_json = None
        task.status = "queued"
        task.error_message = None
        task.log_text = None
        task.debug_image_path = None
        task.sku_count = 0
        task.started_at = None
        task.finished_at = None
        task.attempts = 0
        task.worker_id = None
        task.last_worker_id = None
        task.claimed_at = None
        task.lease_expires_at = None
        task.borrowed = False
        session.commit()
        return {"task_id": task.id, "status": task.status}


@router.get("/v1/tasks/{task_id}/result", summary="批量取回结果（标题、规格、价格、全部图片地址）", tags=["素材"])
def result(task_id: int, user: ApiUser = Depends(require_api_user)) -> dict:
    """批量取回：一次拿到标题、规格、每个规格组合的价格和全部图片地址。

    prices：{"dims": 规格区名, "rows": [{"specs": 每区选中的选项, "price": 价格, "stock": "缺货" 或空}]}，
    顶部同时显示原价和券后价时取大的；没采到价格时为 null。
    """
    with SessionLocal() as session:
        task = _own(session, task_id, user)
        if task.status != "success":
            raise HTTPException(409, f"任务还没成功（当前 {task.status}）")
        data = _task_json(task)
        data["params"] = _params(task)
        # 每个规格组合一行；顶部有两个价格时取大的
        data["prices"] = load_prices(task)
        data["base_url"] = PUBLIC_BASE_URL + PUBLIC_PREFIX
        data["download"] = {
            "zip": f"{PUBLIC_PREFIX}/open/v1/tasks/{task.id}/export.zip",
            "kind": ["main", "detail", "sku"],
        }
        return data


@router.get("/v1/tasks/{task_id}/export.zip", summary="单任务打包下载", tags=["素材"])
def export_zip(
    task_id: int,
    kind: str = Query("", pattern="^(|main|detail|sku)$"),
    user: ApiUser = Depends(require_api_user),
) -> StreamingResponse:
    with SessionLocal() as session:
        task = _own(session, task_id, user)
        picks = None
        if kind:
            source = task.skus if kind == "sku" else [i for i in task.page_images if i.kind == kind]
            picks = {(kind, row.id) for row in source}
        name = _folder(task) + (f"-{KIND_LABEL[kind]}" if kind else "")
        return _stream_zip([(f"{name}/", task, picks)], f"{name}.zip")


@router.post("/v1/export", summary="多任务合并打包下载", tags=["素材"])
def export_batch(body: OpenExportIn, user: ApiUser = Depends(require_api_user)) -> StreamingResponse:
    ids = list(dict.fromkeys(body.task_ids))
    if not ids:
        raise HTTPException(400, "task_ids 不能为空")
    with SessionLocal() as session:
        rows = session.scalars(
            select(Task)
            .where(Task.id.in_(ids), Task.user_id == user.id)
            .options(selectinload(Task.skus), selectinload(Task.page_images))
        ).all()
        found = {t.id: t for t in rows}
        missing = [i for i in ids if i not in found]
        if missing:
            raise HTTPException(404, f"任务不存在：{missing[0]}")
        groups = []
        for task_id in ids:
            task = found[task_id]
            picks = None
            if body.kind:
                source = task.skus if body.kind == "sku" else [i for i in task.page_images if i.kind == body.kind]
                picks = {(body.kind, row.id) for row in source}
            groups.append((f"{_folder(task)}/", task, picks))
        filename = f"{_folder(groups[0][1])}.zip" if len(groups) == 1 else f"SKU采集-{len(groups)}组.zip"
        return _stream_zip(groups, filename)


@router.get("/v1/tasks/{task_id}/images/{kind}/{index}", summary="单张图片下载", tags=["素材"])
def image(
    task_id: int,
    kind: str,
    index: int,
    download: bool = False,
    user: ApiUser = Depends(require_api_user),
) -> FileResponse:
    """单张图片。kind = sku / main / detail，index 从 0 开始。"""
    if kind not in ("sku", "main", "detail"):
        raise HTTPException(404, "图片不存在")
    with SessionLocal() as session:
        task = _own(session, task_id, user)
        if kind == "sku":
            rows = task.skus
            rel = rows[index].image_path if 0 <= index < len(rows) else None
            name = f"SKU-{index + 1:02d}-{rows[index].name}" if rel else ""
        else:
            rows = [i for i in task.page_images if i.kind == kind]
            rel = rows[index].image_path if 0 <= index < len(rows) else None
            name = f"{KIND_LABEL[kind]}-{index + 1:02d}" if rel else ""
        if not rel:
            raise HTTPException(404, "图片不存在")
        path = _file(rel)
    headers = {"Cache-Control": "private, max-age=86400"}
    if download:
        suffix = path.suffix or ".jpg"
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''" + quote(
            re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name)[:80] + suffix
        )
    media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(path, media_type=media_type, headers=headers)


open_app.include_router(router)


def custom_openapi():
    """给 Apifox / Postman 用：补上 Bearer 鉴权声明，去掉子应用挂载带出来的相对路径。"""
    if open_app.openapi_schema:
        return open_app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=open_app.title,
        version=open_app.version,
        description=open_app.description,
        routes=open_app.routes,
        servers=[{"url": f"{PUBLIC_BASE_URL}{PUBLIC_PREFIX}/open", "description": "云端"}],
    )
    schema["components"] = schema.get("components") or {}
    schema["components"]["securitySchemes"] = {
        "bearer": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "Opaque",
            "description": "先走 /oauth/token 拿到 access_token，再填到这里",
        }
    }
    schema["security"] = [{"bearer": []}]
    # 每条接口都显式写 security，Apifox 导入后能直接挂上 Bearer
    for path, item in schema["paths"].items():
        needs_auth = not path.startswith(("/oauth/", "/desktop/"))
        for operation in item.values():
            if isinstance(operation, dict):
                operation["security"] = [{"bearer": []}] if needs_auth else []
    open_app.openapi_schema = schema
    return schema


open_app.openapi = custom_openapi

from app.api.desktop_auth import router as desktop_router
open_app.include_router(desktop_router)
