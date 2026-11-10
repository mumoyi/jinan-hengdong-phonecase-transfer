from contextlib import asynccontextmanager
from threading import Event, Thread

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.auth import ensure_admin, router as auth_router
from app.api.cloud import ensure_cloud_defaults, reaper_loop, router as cloud_router
from app.api.media import router as media_router
from app.api.oauth_admin import router as oauth_admin_router
from app.api.open_api import open_app
from app.api.tasks import router as tasks_router
from app.api.users import router as users_router
from app.config import CLOUD_MODE, FRONTEND_DIST, MEDIA_DIR, PUBLIC_PREFIX
from app.db import init_db

_stop = Event()
_thread: Thread | None = None
_reaper: Thread | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _thread, _reaper
    init_db()
    ensure_cloud_defaults()
    ensure_admin()
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    _stop.clear()
    if not CLOUD_MODE:
        from app.worker import worker_loop

        _thread = Thread(target=worker_loop, args=(_stop,), name="sku-worker", daemon=True)
        _thread.start()
    # 多机调度的租约回收，云端和本机模式都跑
    _reaper = Thread(target=reaper_loop, args=(_stop,), name="sku-reaper", daemon=True)
    _reaper.start()
    yield
    _stop.set()


app = FastAPI(title="抖音商城 SKU 采集器", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if request.url.path.startswith("/api"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


app.include_router(auth_router)
app.include_router(users_router)
app.include_router(tasks_router)
app.include_router(media_router)
app.include_router(cloud_router)
app.include_router(oauth_admin_router)
# 对外开放接口单独挂载，内部 /api 依旧不暴露 schema
app.mount(f"{PUBLIC_PREFIX}/open", open_app, name="open")
if not CLOUD_MODE:
    # 本机直连手机时才有设备接口，云端不暴露
    from app.api.device import router as device_router

    app.include_router(device_router)


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
def api_not_found(rest: str) -> JSONResponse:
    return JSONResponse({"detail": "接口不存在"}, status_code=404)


if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets"), check_dir=False), name="assets")

    @app.get("/{rest:path}", include_in_schema=False)
    def spa(rest: str) -> FileResponse:
        # 前端用 history 路由，非静态文件一律回 index.html
        target = (FRONTEND_DIST / rest).resolve()
        if rest and FRONTEND_DIST.resolve() in target.parents and target.is_file():
            return FileResponse(target)
        return FileResponse(FRONTEND_DIST / "index.html", headers={"Cache-Control": "no-cache"})
