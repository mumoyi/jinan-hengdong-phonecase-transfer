import json
import threading
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from app.api.auth import as_utc, current_user, today_count
from app.config import DOUYIN_HOSTS, MEDIA_DIR, PUBLIC_PREFIX
from app.db import SessionLocal
from app.models import Account, Task, User, Worker
from app.schemas import PageImageOut, ParamOut, PriceTableOut, SkuOut, TaskCreate, TaskOut, TaskPage

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

# 单进程部署下串行化「查当日用量 + 建任务」，挡住并发超日限额
_create_lock = threading.RLock()


def _media_url(rel: str | None) -> str | None:
    if not rel:
        return None
    return f"{PUBLIC_PREFIX}/media/" + rel.lstrip("/")


def _params(task: Task) -> list[ParamOut]:
    try:
        rows = json.loads(task.params_json or "[]")
    except ValueError:
        return []
    return [ParamOut(name=str(row[0]), value=str(row[1])) for row in rows if len(row) == 2]


def load_prices(task: Task) -> dict | None:
    """每个规格组合的价格：{"dims": [...], "rows": [{"specs", "price", "stock"}]}，没有时返回 None。"""
    try:
        data = json.loads(task.prices_json or "null")
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("rows"):
        return None
    rows = [
        {
            "specs": [str(v) for v in row.get("specs") or []],
            "price": str(row.get("price") or ""),
            "stock": str(row.get("stock") or ""),
        }
        for row in data["rows"]
        if isinstance(row, dict)
    ]
    return {"dims": [str(d) for d in data.get("dims") or []], "rows": rows}


def _to_out(
    task: Task,
    owners: dict[int, str] | None = None,
    names: tuple[dict[int, str], dict[int, str]] | None = None,
) -> TaskOut:
    accounts, workers = names or ({}, {})
    skus = [
        SkuOut(id=s.id, name=s.name, image_url=_media_url(s.image_path) or "", sort_order=s.sort_order)
        for s in task.skus
    ]
    page_images = [
        PageImageOut(id=i.id, kind=i.kind, image_url=_media_url(i.image_path) or "", sort_order=i.sort_order)
        for i in task.page_images
    ]
    return TaskOut(
        id=task.id,
        source_url=task.source_url,
        status=task.status,
        error_message=task.error_message,
        title=task.title,
        params=_params(task),
        prices=PriceTableOut(**prices) if (prices := load_prices(task)) else None,
        sku_count=task.sku_count,
        log_text=task.log_text,
        debug_image_url=_media_url(task.debug_image_path),
        created_at=as_utc(task.created_at),
        started_at=as_utc(task.started_at),
        finished_at=as_utc(task.finished_at),
        skus=skus,
        page_images=page_images,
        owner=(owners or {}).get(task.user_id) if owners is not None else None,
        account_id=task.account_id,
        account_name=accounts.get(task.account_id) if task.account_id else None,
        worker_name=workers.get(task.worker_id) if task.worker_id else None,
        borrowed=bool(task.borrowed),
        attempts=task.attempts or 0,
        max_attempts=task.max_attempts or 3,
    )


def _names(session: Session) -> tuple[dict[int, str], dict[int, str]]:
    accounts = dict(session.execute(select(Account.id, Account.name)).all())
    workers = dict(session.execute(select(Worker.id, Worker.name)).all())
    return accounts, workers


def _session() -> Session:
    return SessionLocal()


def scoped(stmt, user: User):
    """客户只能看到自己的任务，管理员看全部。"""
    if user.role == "admin":
        return stmt
    return stmt.where(Task.user_id == user.id)


def owned_task(session: Session, task_id: int, user: User, *, full: bool = False) -> Task:
    stmt = select(Task).where(Task.id == task_id)
    if full:
        stmt = stmt.options(selectinload(Task.skus), selectinload(Task.page_images))
    task = session.scalar(scoped(stmt, user))
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


def _owners(session: Session, user: User) -> dict[int, str] | None:
    if user.role != "admin":
        return None
    return dict(session.execute(select(User.id, User.username)).all())


def _with_queue(session: Session, out: TaskOut) -> TaskOut:
    if out.status == "queued":
        ahead = session.scalar(select(func.count(Task.id)).where(Task.status == "queued", Task.id < out.id)) or 0
        out.queue_position = ahead + 1
    return out


def normalize_url(raw: str) -> str:
    url = raw.strip()
    if not url:
        raise HTTPException(400, "请粘贴抖音商品链接")
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in DOUYIN_HOSTS):
        raise HTTPException(400, "只接受抖音域名链接（v.douyin.com / douyin.com）")
    return url


def _clear_task_files(task: Task) -> None:
    folder = MEDIA_DIR / "skus" / str(task.id)
    if folder.exists():
        for p in folder.glob("*"):
            p.unlink(missing_ok=True)
    dbg = MEDIA_DIR / "debug" / f"{task.id}.png"
    dbg.unlink(missing_ok=True)
    pages = MEDIA_DIR / "tasks" / str(task.id)
    if pages.exists():
        for path in pages.rglob("*"):
            if path.is_file():
                path.unlink(missing_ok=True)


@router.get("", response_model=TaskPage)
def list_tasks(
    page: int = Query(1, ge=1),
    size: int = Query(10, ge=1, le=50),
    q: str = Query("", max_length=200),
    status: str = Query("", max_length=16),
    user_id: int | None = None,
    user: User = Depends(current_user),
) -> TaskPage:
    with _session() as session:
        stmt = scoped(select(Task), user)
        if user.role == "admin" and user_id is not None:
            stmt = stmt.where(Task.user_id == user_id)
        if status:
            stmt = stmt.where(Task.status == status)
        if q.strip():
            like = f"%{q.strip()}%"
            stmt = stmt.where(or_(Task.title.like(like), Task.source_url.like(like)))
        total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = session.scalars(
            stmt.options(selectinload(Task.skus), selectinload(Task.page_images))
            .order_by(Task.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        ).all()
        owners = _owners(session, user)
        names = _names(session)
        items = [_with_queue(session, _to_out(t, owners, names)) for t in rows]
        return TaskPage(items=items, total=total, page=page, size=size)


@router.get("/{task_id}", response_model=TaskOut)
def get_task(task_id: int, user: User = Depends(current_user)) -> TaskOut:
    with _session() as session:
        task = owned_task(session, task_id, user, full=True)
        return _with_queue(session, _to_out(task, _owners(session, user), _names(session)))


def create_task_core(session: Session, user_id: int, url: str, account_id: int | None = None, *, commit: bool = True) -> Task:
    """扣额度并入队，网页和开放接口共用这一份逻辑。"""
    with _create_lock:
        row = session.get(User, user_id)
        if not row:
            raise HTTPException(404, "账号不存在")
        if row.quota_total is not None and row.quota_used >= row.quota_total:
            raise HTTPException(403, f"采集次数已用完（共 {row.quota_total} 次），请联系管理员")
        if row.daily_limit is not None and today_count(session, row.id) >= row.daily_limit:
            raise HTTPException(403, f"今天已采集 {row.daily_limit} 条，达到每日上限，明天再来")
        if account_id is not None:
            account = session.get(Account, account_id)
            if not account or not account.enabled:
                raise HTTPException(400, "目标账号不存在或已停用")
        # 条件更新扣额度，两个请求同时到也不会超
        taken = session.execute(
            update(User)
            .where(User.id == row.id, or_(User.quota_total.is_(None), User.quota_used < User.quota_total))
            .values(quota_used=User.quota_used + 1)
        ).rowcount
        if not taken:
            raise HTTPException(403, "采集次数已用完，请联系管理员")
        task = Task(source_url=url, status="queued", user_id=row.id, account_id=account_id)
        session.add(task)
        if commit:
            session.commit()
            session.refresh(task)
        else:
            session.flush()
        return task


@router.post("", response_model=TaskOut)
def create_task(body: TaskCreate, user: User = Depends(current_user)) -> TaskOut:
    url = normalize_url(body.url)
    with _session() as session:
        task = create_task_core(session, user.id, url, body.account_id)
        return _with_queue(session, _to_out(task, _owners(session, user), _names(session)))


@router.post("/{task_id}/retry", response_model=TaskOut)
def retry_task(task_id: int, user: User = Depends(current_user)) -> TaskOut:
    with _session() as session:
        task = owned_task(session, task_id, user, full=True)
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
        session.refresh(task)
        return _with_queue(session, _to_out(task, _owners(session, user), _names(session)))


@router.delete("/{task_id}")
def delete_task(task_id: int, user: User = Depends(current_user)) -> dict:
    with _session() as session:
        task = owned_task(session, task_id, user)
        if task.status == "running":
            raise HTTPException(409, "任务正在采集中")
        _clear_task_files(task)
        session.delete(task)
        session.commit()
        return {"ok": True}
