"""云端下发的抓取程序。安装目录里的启动器下载本文件后再运行。"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
INSTALL = Path(os.environ["AGENT_HOME"]) if os.environ.get("AGENT_HOME") else ROOT


def config_path() -> Path:
    env = os.environ.get("AGENT_CONFIG")
    if env and Path(env).is_file():
        return Path(env)
    for path in (
        INSTALL / "agent-config.json",
        INSTALL / "win" / "agent-config.json",
        ROOT / "agent-config.json",
        ROOT / "win" / "agent-config.json",
    ):
        if path.is_file():
            return path
    return INSTALL / "agent-config.json"


def _save_config(path: Path, cfg: dict) -> None:
    try:
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print("写回配置失败（不影响运行）：", exc)


def _ensure_identity(cfg: dict, path: Path) -> dict:
    """每台机器的稳定标识。老配置没有就补一个再写回去。"""
    changed = False
    if not cfg.get("worker_uid"):
        cfg["worker_uid"] = uuid.uuid4().hex
        changed = True
    if not cfg.get("worker_name"):
        cfg["worker_name"] = socket.gethostname()[:64] or "抓取机"
        changed = True
    if changed:
        _save_config(path, cfg)
    return cfg


def load_config() -> dict:
    path = config_path()
    if not path.is_file():
        raise SystemExit(f"缺少配置文件：{path}")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    return _ensure_identity(cfg, path)


def start_adb() -> None:
    adb = shutil.which("adb")
    if not adb:
        print("未找到 adb.exe。")
        return
    subprocess.run([adb, "start-server"], check=False)
    proc = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, check=False)
    print(proc.stdout or proc.stderr)
    if "\tdevice" not in (proc.stdout or ""):
        print("没有检测到手机。请用数据线连接，打开 USB 调试并点允许。")


def _open(req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        if exc.code == 409:
            raise Taken(body) from exc
        raise RuntimeError(f"云端返回 {exc.code}：{body}") from exc


class Taken(Exception):
    """任务已经被别的机器接管，本机立刻收手。"""


def code_version() -> str:
    # 启动器和 refresh_code 都把版本号写在 code/ 下，不是 code/app/ 下
    marker = ROOT / "bundle.sha256"
    try:
        return marker.read_text(encoding="utf-8").strip()[:64]
    except OSError:
        return ""


def headers_for(cfg: dict) -> dict:
    return {
        "X-Agent-Token": cfg["agent_token"],
        "X-Worker-Uid": cfg.get("worker_uid") or "",
        "X-Worker-Name": cfg.get("worker_name") or "",
        "X-Code-Version": code_version(),
    }


def request(cfg: dict, method: str, path: str, data=None, files=None) -> dict:
    url = cfg["cloud_url"].rstrip("/") + path
    headers = headers_for(cfg)
    if files:
        import uuid

        boundary = uuid.uuid4().hex
        body = bytearray()
        for key, value in (data or {}).items():
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        filename, content, mime = files
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
        )
        body.extend(f"Content-Type: {mime}\r\n\r\n".encode())
        body.extend(content)
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        payload = bytes(body)
    elif data is not None:
        payload = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    else:
        payload = None
    return _open(urllib.request.Request(url, data=payload, headers=headers, method=method))


def form(cfg: dict, path: str, fields: dict) -> dict:
    from urllib.parse import urlencode

    url = cfg["cloud_url"].rstrip("/") + path
    req = urllib.request.Request(
        url,
        data=urlencode(fields).encode(),
        headers={
            **headers_for(cfg),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    return _open(req)


def run_claimed(cfg: dict, task: dict, mimo: dict) -> None:
    os.environ["MIMO_BASE_URL"] = mimo.get("base_url") or ""
    os.environ["MIMO_MODEL"] = mimo.get("model") or "mimo-v2.6-pro"
    os.environ["MIMO_API_KEY"] = mimo.get("api_key") or ""
    from app.db import SessionLocal, init_db
    from app.models import Task
    from app.phone.douyin import run_task

    init_db()
    with SessionLocal() as session:
        local = Task(source_url=task["source_url"], status="queued")
        session.add(local)
        session.commit()
        local_id = local.id
    form(cfg, f"/api/agent/tasks/{task['id']}/log", {"message": "抓取机开始"})
    done = threading.Event()
    beat = threading.Thread(target=keep_alive, args=(cfg, task["id"], done), daemon=True)
    beat.start()
    try:
        _run_and_upload(cfg, task, local_id, run_task)
    finally:
        done.set()


def keep_alive(cfg: dict, task_id: int, done: threading.Event) -> None:
    # 采集一条要好几分钟，云端靠心跳判断抓取机有没有掉线
    while not done.wait(15):
        try:
            form(cfg, "/api/agent/heartbeat", {"message": "采集中", "current_task_id": task_id})
        except Exception:
            pass


def _run_and_upload(cfg: dict, task: dict, local_id: int, run_task) -> None:
    from app.db import SessionLocal
    from app.models import Task

    try:
        run_task(local_id)
    except Exception as exc:
        try:
            form(cfg, f"/api/agent/tasks/{task['id']}/finish", {"status": "failed", "error_message": str(exc)})
        except Taken:
            print(f"任务 {task['id']} 已被其他机器接管，放弃回传")
        return
    with SessionLocal() as session:
        local = session.get(Task, local_id)
        try:
            upload_local(cfg, task["id"], local)
            form(
                cfg,
                f"/api/agent/tasks/{task['id']}/finish",
                {
                    "status": local.status if local.status in ("success", "failed") else "failed",
                    "error_message": local.error_message or "",
                    "sku_count": local.sku_count or 0,
                },
            )
        except Taken:
            print(f"任务 {task['id']} 已被其他机器接管，丢弃本机结果")


def upload_local(cfg: dict, cloud_id: int, local) -> None:
    from app.config import MEDIA_DIR

    if not local:
        return
    if local.log_text:
        form(cfg, f"/api/agent/tasks/{cloud_id}/log", {"message": local.log_text[-4000:]})
    if local.title or local.params_json or local.prices_json:
        form(
            cfg,
            f"/api/agent/tasks/{cloud_id}/meta",
            {
                "title": local.title or "",
                "params_json": local.params_json or "",
                "prices_json": local.prices_json or "",
            },
        )
    for sku in local.skus:
        path = MEDIA_DIR / sku.image_path
        if path.exists():
            request(
                cfg,
                "POST",
                f"/api/agent/tasks/{cloud_id}/upload",
                data={"kind": "sku", "name": sku.name, "sort_order": str(sku.sort_order)},
                files=(path.name, path.read_bytes(), "image/png"),
            )
    if local.debug_image_path:
        # 失败时的手机截图，云端详情里「查看截图」用
        path = MEDIA_DIR / local.debug_image_path
        if path.exists():
            request(
                cfg,
                "POST",
                f"/api/agent/tasks/{cloud_id}/upload",
                data={"kind": "debug", "name": "", "sort_order": "0"},
                files=(path.name, path.read_bytes(), "image/png"),
            )
    for image in local.page_images:
        path = MEDIA_DIR / image.image_path
        if path.exists():
            request(
                cfg,
                "POST",
                f"/api/agent/tasks/{cloud_id}/upload",
                data={"kind": image.kind, "name": "", "sort_order": str(image.sort_order)},
                files=(path.name, path.read_bytes(), "image/jpeg"),
            )


def _safe_zip(blob: bytes, dest: Path) -> None:
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeError(f"更新包路径不安全：{name}")
        archive.extractall(dest)


def _drop_loaded_app() -> None:
    """换掉代码文件后清掉已导入的 app.*，下一个任务重新导入就是新代码。"""
    for name in [n for n in list(sys.modules) if n == "app" or n.startswith("app.")]:
        del sys.modules[name]


_last_refresh = 0.0


def refresh_code(cfg: dict, every: float = 60.0) -> bool:
    """每任务前看一次云端有没有新代码，有就就地替换，不用重启抓取机。"""
    global _last_refresh
    now = time.monotonic()
    if now - _last_refresh < every:
        return False
    _last_refresh = now
    marker = ROOT / "bundle.sha256"
    url = cfg["cloud_url"].rstrip("/") + "/api/agent/bundle"
    req = urllib.request.Request(
        url, headers={"X-Agent-Token": cfg["agent_token"]}, method="HEAD"
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            remote = (resp.headers.get("X-Bundle-Hash") or "").strip()
            local = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
            if not remote or remote == local:
                return False
    except Exception as exc:  # noqa: BLE001
        print("检查更新失败，继续用当前代码：", exc)
        return False
    print("发现新采集程序，正在更新")
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers={"X-Agent-Token": cfg["agent_token"]}),
            timeout=120,
        ) as resp:
            blob = resp.read()
        staging = ROOT.parent / "code-new"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        _safe_zip(blob, staging)
        if not (staging / "app" / "agent_entry.pyc").is_file():
            raise RuntimeError("更新包里没有采集程序")
        # 先拷到临时目录再逐个替换，替换中途出错也不会把现有代码删掉
        for src in sorted((staging / "app").rglob("*.pyc")):
            dst = ROOT / src.relative_to(staging)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            # 同名 .py 会盖过 .pyc，必须删掉，安装目录里只留字节码
            dst.with_suffix(".py").unlink(missing_ok=True)
        for cache in (ROOT / "app").rglob("__pycache__"):
            shutil.rmtree(cache, ignore_errors=True)
        shutil.rmtree(staging)
        marker.write_text(remote, encoding="utf-8")
        _drop_loaded_app()
        print("采集程序已更新到", remote[:8])
        return True
    except Exception as exc:  # noqa: BLE001
        print("更新失败，继续用当前代码：", exc)
        return False


def acquire_single_instance() -> object | None:
    """同一台机器只允许开一个，两个实例会抢同一个手机。"""
    path = INSTALL / "agent.lock"
    handle = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        print("已经有一个抓取机在运行，本实例退出。")
        return None
    return handle


def main() -> None:
    cfg = load_config()
    lock = acquire_single_instance()
    if lock is None:
        return
    print("抓取机已启动，云端", cfg["cloud_url"], "机器名", cfg.get("worker_name"), "标识", (cfg.get("worker_uid") or "")[:8])
    start_adb()
    if "--check" in sys.argv:
        form(cfg, "/api/agent/heartbeat", {"message": "打包检查，在线"})
        print("云端心跳成功")
        return
    while True:
        try:
            refresh_code(cfg)
            form(cfg, "/api/agent/heartbeat", {"message": "在线"})
            claimed = request(cfg, "POST", "/api/agent/claim")
            task = claimed.get("task")
            if not task:
                # 稍微错开，几台机器不要同一毫秒一起回来
                time.sleep(3 + random.uniform(0, 0.8))
                continue
            run_claimed(cfg, task, claimed.get("mimo") or {})
        except Taken as exc:
            print("任务已被接管：", exc)
            time.sleep(1)
        except Exception:
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    main()
