"""图片访问（校验归属）和 zip 导出。"""

from __future__ import annotations

import csv
import io
import json
import re
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.auth import current_user
from app.api.tasks import load_prices, owned_task, scoped
from app.config import MEDIA_DIR
from app.db import SessionLocal
from app.models import PageImage, Sku, Task, User

router = APIRouter(tags=["media"])

_MEDIA_RE = re.compile(r"^(?:skus/(\d+)/[^/]+|tasks/(\d+)/(?:main|detail)/[^/]+|debug/(\d+)\.png)$")
_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
KIND_LABEL = {"main": "主图", "detail": "详情页", "sku": "SKU"}
KIND_DIR = {"main": "1-主图", "detail": "2-详情页", "sku": "3-SKU"}
MAX_TASKS = 50
MAX_IMAGES = 500


def safe_name(text: str, limit: int = 60) -> str:
    cleaned = _BAD.sub("_", (text or "").strip()).strip(" ._")
    return cleaned[:limit] or "未命名"


def _file(rel: str) -> Path:
    root = MEDIA_DIR.resolve()
    path = (MEDIA_DIR / rel).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(404, "文件不存在")
    return path


def _download_name(session, rel: str, task_id: int) -> str:
    ext = Path(rel).suffix
    sku = session.scalar(select(Sku).where(Sku.task_id == task_id, Sku.image_path == rel))
    if sku:
        return f"SKU-{sku.sort_order + 1:02d}-{safe_name(sku.name, 40)}{ext}"
    image = session.scalar(select(PageImage).where(PageImage.task_id == task_id, PageImage.image_path == rel))
    if image:
        return f"{KIND_LABEL.get(image.kind, image.kind)}-{image.sort_order + 1:02d}{ext}"
    return Path(rel).name


@router.get("/media/{rel:path}")
def media(rel: str, download: bool = False, user: User = Depends(current_user)) -> FileResponse:
    match = _MEDIA_RE.match(rel)
    if not match:
        raise HTTPException(404, "文件不存在")
    task_id = int(next(g for g in match.groups() if g))
    with SessionLocal() as session:
        owned_task(session, task_id, user)
        path = _file(rel)
        headers = {"Cache-Control": "private, max-age=86400"}
        if download:
            name = _download_name(session, rel, task_id)
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
    return FileResponse(path, headers=headers)


def _task_text(task: Task) -> str:
    lines = [f"标题：{task.title or ''}", f"链接：{task.source_url}", ""]
    try:
        params = json.loads(task.params_json or "[]")
    except ValueError:
        params = []
    if params:
        lines.append("规格参数：")
        lines += [f"  {row[0]}：{row[1]}" for row in params if len(row) == 2]
    if task.skus:
        lines += ["", "SKU："]
        lines += [f"  {s.sort_order + 1:02d}. {s.name}" for s in task.skus]
    prices = load_prices(task)
    if prices:
        lines += ["", "价格（" + " / ".join(prices["dims"]) + "）："]
        for row in prices["rows"]:
            price = f"¥{row['price']}" if row["price"] else "未读到"
            lines.append(f"  {' / '.join(row['specs'])}：{price}{'（缺货）' if row['stock'] else ''}")
    return "\n".join(lines) + "\n"


def _prices_csv(task: Task) -> bytes | None:
    prices = load_prices(task)
    if not prices:
        return None
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([*prices["dims"], "价格", "库存"])
    for row in prices["rows"]:
        writer.writerow([*row["specs"], row["price"], row["stock"]])
    # 带 BOM，Excel 直接双击打开不乱码
    return buf.getvalue().encode("utf-8-sig")


def _entries(task: Task, picks: set[tuple[str, int]] | None = None) -> list[tuple[str, str]]:
    """(压缩包内路径, 媒体相对路径)，按 主图 → 详情页 → SKU 排。"""
    rows: list[tuple[str, str]] = []
    for kind in ("main", "detail"):
        images = [i for i in task.page_images if i.kind == kind]
        for n, image in enumerate(images, 1):
            if picks is None or (kind, image.id) in picks:
                rows.append((f"{KIND_DIR[kind]}/{n:02d}{Path(image.image_path).suffix}", image.image_path))
    for n, sku in enumerate(task.skus, 1):
        if picks is None or ("sku", sku.id) in picks:
            rows.append((f"{KIND_DIR['sku']}/{n:02d}-{safe_name(sku.name, 40)}{Path(sku.image_path).suffix}", sku.image_path))
    return rows


def _folder(task: Task) -> str:
    return f"{task.id}-{safe_name(task.title or '未取到标题', 40)}"


def _stream_zip(groups: list[tuple[str, Task, set[tuple[str, int]] | None]], filename: str) -> StreamingResponse:
    spool = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    count = 0
    with zipfile.ZipFile(spool, "w", compression=zipfile.ZIP_STORED) as archive:
        for prefix, task, picks in groups:
            if picks is None:
                archive.writestr(f"{prefix}标题与规格.txt", _task_text(task).encode("utf-8"))
                if (csv_bytes := _prices_csv(task)) is not None:
                    archive.writestr(f"{prefix}价格.csv", csv_bytes)
            for inner, rel in _entries(task, picks):
                try:
                    archive.write(_file(rel), prefix + inner)
                    count += 1
                except HTTPException:
                    continue
    if not count and all(p is not None for _, _, p in groups):
        spool.close()
        raise HTTPException(404, "没有可导出的图片")
    spool.seek(0)

    def chunks():
        try:
            while block := spool.read(1024 * 1024):
                yield block
        finally:
            spool.close()

    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    return StreamingResponse(chunks(), media_type="application/zip", headers=headers)


def _load(session, ids: list[int], user: User) -> list[Task]:
    rows = session.scalars(
        scoped(select(Task), user)
        .where(Task.id.in_(ids))
        .options(selectinload(Task.skus), selectinload(Task.page_images))
    ).all()
    found = {t.id: t for t in rows}
    missing = [i for i in ids if i not in found]
    if missing:
        raise HTTPException(404, f"任务不存在：{missing[0]}")
    return [found[i] for i in ids]


@router.get("/api/tasks/{task_id}/export.zip")
def export_task(
    task_id: int,
    kind: str = Query("", pattern="^(|main|detail|sku)$"),
    user: User = Depends(current_user),
) -> StreamingResponse:
    """整组导出；带 kind 时只导出那一区。"""
    with SessionLocal() as session:
        task = owned_task(session, task_id, user, full=True)
        picks = None
        if kind:
            source = task.skus if kind == "sku" else [i for i in task.page_images if i.kind == kind]
            picks = {(kind, row.id) for row in source}
        name = _folder(task) + (f"-{KIND_LABEL[kind]}" if kind else "")
        return _stream_zip([(f"{name}/", task, picks)], f"{name}.zip")


class ImagePick(BaseModel):
    task_id: int
    kind: str = Field(pattern="^(main|detail|sku)$")
    id: int


class ExportIn(BaseModel):
    task_ids: list[int] = Field(default_factory=list, max_length=MAX_TASKS)
    images: list[ImagePick] = Field(default_factory=list, max_length=MAX_IMAGES)


@router.post("/api/export")
def export_batch(body: ExportIn, user: User = Depends(current_user)) -> StreamingResponse:
    """勾选的整组 + 勾选的单张，一起打一个包。"""
    whole = list(dict.fromkeys(body.task_ids))
    picks: dict[int, set[tuple[str, int]]] = {}
    for item in body.images:
        if item.task_id not in whole:
            picks.setdefault(item.task_id, set()).add((item.kind, item.id))
    if not whole and not picks:
        raise HTTPException(400, "先勾选要下载的任务或图片")
    with SessionLocal() as session:
        tasks = _load(session, whole + list(picks), user)
        groups = [(f"{_folder(t)}/", t, None if t.id in whole else picks[t.id]) for t in tasks]
        if len(groups) == 1:
            filename = groups[0][0].rstrip("/") + ".zip"
        else:
            filename = f"SKU采集-{len(groups)}组.zip"
        return _stream_zip(groups, filename)
