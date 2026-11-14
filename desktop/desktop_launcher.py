"""Windows portable entry point; never terminate another process to stop a service."""
from __future__ import annotations

import argparse
import ctypes
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from main import APIError, Scheduler, Server, default_data_dir, scheduler_loop
from service_version import SERVICE_ID, VERSION

TITLE = "手机壳搬货"


def dialog(text: str, *, question: bool = False, error: bool = False) -> bool:
    flags = 0x10000 | (0x124 if question else (0x10 if error else 0x40))
    return ctypes.windll.user32.MessageBoxW(None, text, TITLE, flags) == 6


def private_control_dir(data_dir: Path) -> Path:
    control = data_dir / "service-control"
    control.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                            check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    sid = re.search(rb"S-1-[0-9-]+", result.stdout)
    if not sid:
        raise RuntimeError("无法确定当前 Windows 用户，请检查用户账户环境")
    subprocess.run(["icacls", str(control), "/inheritance:r", "/grant:r",
                    "*" + sid.group().decode("ascii") + ":(OI)(CI)F"], capture_output=True,
                   check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    return control


class InstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self.file = None

    def acquire(self) -> bool:
        self.file = self.path.open("a+b")
        self.file.seek(0, os.SEEK_END)
        if self.file.tell() == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            self.file.close()
            self.file = None
            return False

    def release(self) -> None:
        if self.file:
            self.file.seek(0)
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            self.file.close()
            self.file = None


def http_json(url: str, payload=None, timeout: float = 3):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(url, data=body, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def read_instance(data_dir: Path) -> dict:
    path = data_dir / "service-control" / "instance.json"
    if not path.exists():
        return {}
    info = json.loads(path.read_text(encoding="utf-8"))
    parsed = urlsplit(info.get("url", ""))
    if (info.get("serviceId") != SERVICE_ID or parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1" or not parsed.port
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise RuntimeError("服务实例信息无效，请重新启动服务")
    return info


def same_instance(info: dict, health: dict) -> bool:
    return health.get("serviceId") == SERVICE_ID and health.get("instanceId") == info.get("instanceId")


def stop_service(data_dir: Path, confirm=dialog, notify=dialog) -> int:
    info = read_instance(data_dir)
    if not info:
        notify("服务未运行。若刚刚双击启动，请等待启动完成后再试。")
        return 0
    try:
        health = http_json(info["url"] + "/api/v1/health")
    except (URLError, TimeoutError, OSError):
        lock = InstanceLock(data_dir / "service-control" / "service.lock")
        if lock.acquire():
            lock.release()
            notify("服务未运行。")
            return 0
        raise RuntimeError("服务实例仍在运行但没有响应，请查看服务日志；未结束任何进程")
    if not same_instance(info, health):
        raise RuntimeError("该端口的服务与记录的实例不一致，未发送停止请求")
    state = {}
    status_unavailable = False
    if health["ready"]:
        try:
            state = http_json(info["url"] + "/api/v1/status", timeout=1)
        except (URLError, TimeoutError, OSError):
            status_unavailable = True
    active = state.get("assistant", {})
    active = active if active.get("runId") else None
    message = "确认退出搬货软件？\n退出后暂停采集和上架排队；影刀中正在执行的操作需要单独停止。"
    if active:
        message += f"\n\n当前上架助手状态：{active['status']}。\n影刀可能继续运行，期间心跳和结果回报会中断。"
    elif status_unavailable:
        message += "\n\n当前任务状态读取超时或失败。影刀可能继续运行，期间心跳和结果回报会中断。"
    message += "\n商品资料和进度已保留，下次打开后继续处理。"
    if not confirm(message, question=True):
        return 0
    http_json(info["url"] + "/api/v1/service/shutdown",
              {"instanceId": info["instanceId"], "token": info["token"]})
    # Wait for this instance's lock to be released, not merely its listener.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        lock = InstanceLock(data_dir / "service-control" / "service.lock")
        if lock.acquire():
            lock.release()
            notify("搬货软件已退出。下次双击“手机壳搬货.exe”即可继续。")
            return 0
        time.sleep(0.2)
    raise RuntimeError("关闭请求已发送，服务仍在结束文件或数据库操作。请查看日志后再启动。")


class LogStream:
    def __init__(self, logger, level):
        self.logger, self.level = logger, level

    def write(self, value):
        if value.strip():
            self.logger.log(self.level, value.rstrip())
        return len(value)

    def flush(self):
        pass


def configure_logging(data_dir: Path):
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("jinan.desktop")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(logs / "service.log", maxBytes=2*1024*1024, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    sys.stdout = LogStream(logger, logging.INFO)
    sys.stderr = LogStream(logger, logging.ERROR)
    return logger


class DesktopService:
    def __init__(self, data_dir: Path, port: int = 8788, shutdown_executor=None):
        self.data_dir = data_dir.resolve()
        self.shutdown_executor = shutdown_executor
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.ready = False
        self.stopping = threading.Event()
        self.token = secrets.token_urlsafe(32)
        self.server = None
        self.scheduler = None
        self.http_thread = None
        self.scheduler_thread = None
        self.lock = None
        self.control = None
        self._close_lock = threading.Lock()
        self._closed = False

    def start(self) -> bool:
        self.control = private_control_dir(self.data_dir)
        self.lock = InstanceLock(self.control / "service.lock")
        if not self.lock.acquire():
            # Do not initialize SQLite or recover tasks on a second launch.
            for _ in range(100):
                try:
                    info = read_instance(self.data_dir)
                    health = http_json(info["url"] + "/api/v1/health", timeout=0.5) if info else {}
                    if same_instance(info, health) and health.get("ready"):
                        open_desktop(info["url"])
                        return False
                    if health.get("stopping"):
                        raise RuntimeError("服务正在关闭，请稍后重新启动")
                except (URLError, OSError, ValueError):
                    pass
                time.sleep(0.2)
            raise RuntimeError("服务已启动但尚未就绪，请稍后重试或查看日志")
        try:
            try:
                # Reserve the port before any database or recovery side effect.
                self.server = Server(("127.0.0.1", self.port), None, lifecycle=self)
                self.port = self.server.server_port
                self.url = f"http://127.0.0.1:{self.port}"
            except OSError as error:
                try:
                    health = http_json(self.url + "/api/v1/health")
                except (URLError, OSError, ValueError):
                    health = {}
                if health.get("serviceId") == SERVICE_ID and health.get("ready"):
                    open_desktop(self.url)
                    self.lock.release()
                    return False
                raise RuntimeError(f"端口 {self.port} 已被其他程序或旧版服务占用。请先关闭它，再重新启动；程序没有切换端口。") from error
            self.scheduler = Scheduler(self.data_dir)
            if self.shutdown_executor is not None:
                self.scheduler.auto_shutdown.execute = self.shutdown_executor
            self.server.scheduler = self.scheduler
            self.scheduler.recover()
            info = {"serviceId": SERVICE_ID, "version": VERSION, "instanceId": self.server.instance_id,
                    "pid": os.getpid(), "url": self.url, "token": self.token}
            temporary = self.control / "instance.tmp"
            temporary.write_text(json.dumps(info), encoding="utf-8")
            os.replace(temporary, self.control / "instance.json")
            self.http_thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, name="http")
            self.http_thread.start()
            self.scheduler_thread = threading.Thread(target=scheduler_loop, args=(self.scheduler, self.scheduler.stop_event), name="scheduler")
            self.scheduler_thread.start()
            self.ready = True
            return True
        except Exception:
            self.close()
            raise

    def authorize_shutdown(self, payload: dict) -> None:
        if (payload.get("instanceId") != self.server.instance_id
                or not isinstance(payload.get("token"), str)
                or not hmac.compare_digest(payload["token"], self.token)):
            raise APIError(403, "关闭令牌或服务实例无效")

    def begin_shutdown(self) -> None:
        self.ready = False
        if self.scheduler:
            self.scheduler.stop_dispatch()
        self.stopping.set()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            try:
                self._close()
            finally:
                if self.lock:
                    self.lock.release()
                self._closed = True

    def _close(self) -> None:
        self.begin_shutdown()
        if self.http_thread and self.http_thread.is_alive():
            self.server.shutdown()
            self.http_thread.join()
        if self.scheduler_thread:
            self.scheduler_thread.join()
        if self.server:
            self.server.server_close()
        if self.control and self.server:
            info = read_instance(self.data_dir)
            if info.get("instanceId") == self.server.instance_id:
                (self.control / "instance.json").unlink(missing_ok=True)


def tray_icon_image():
    from PIL import Image, ImageDraw
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, 62, 62), radius=14, fill="#2463eb")
    for y in (17, 29, 41):
        draw.ellipse((13, y, 20, y+7), fill="white")
        draw.rounded_rectangle((27, y, 51, y+7), radius=2, fill="white")
    return image


def require_webview_runtime():
    import webview
    loader = Path(webview.__file__).parent / 'lib/runtimes/win-x64/native/WebView2Loader.dll'
    library = ctypes.WinDLL(str(loader))
    available = library.GetAvailableCoreWebView2BrowserVersionString
    available.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)]
    available.restype = ctypes.c_long
    version = ctypes.c_void_p()
    result = available(None, ctypes.byref(version))
    installed = result == 0 and bool(version.value)
    if version.value:
        free = ctypes.windll.ole32.CoTaskMemFree
        free.argtypes = [ctypes.c_void_p]
        free(version)
    if not installed:
        raise RuntimeError('缺少 Microsoft Edge WebView2 运行时，请联系维护人员安装微软官方 WebView2 Evergreen Runtime 后重新打开软件。')


class FolderPicker:
    def choose_folder(self):
        import webview
        result = webview.windows[0].create_file_dialog(webview.FileDialog.FOLDER)
        return result[0] if result else None


def open_desktop(url):
    import webview
    window = webview.create_window(TITLE, url, width=1200, height=850, min_size=(850, 600), js_api=FolderPicker())
    webview.start(gui="edgechromium")


def run_tray(service: DesktopService) -> None:
    import pystray
    import webview
    window = webview.create_window(TITLE, service.url, width=1200, height=850, min_size=(850, 600), js_api=FolderPicker())

    def show_window():
        window.show()
        window.restore()

    def exit_app():
        if dialog("确认退出搬货软件？\n退出后暂停采集和上架排队，影刀正在执行的操作需要单独停止。", question=True):
            service.begin_shutdown()

    icon = pystray.Icon("JinanHengdongPhonecaseTransfer", tray_icon_image(), TITLE, menu=pystray.Menu(
        pystray.MenuItem("打开搬货", show_window, default=True),
        pystray.MenuItem("退出搬货", lambda: threading.Thread(target=exit_app, daemon=True).start()),
    ))

    service.scheduler.auto_shutdown.notify = lambda message: icon.notify(message, TITLE)

    def closing():
        if service.stopping.is_set():
            return True
        if icon.visible:
            window.hide()
            return False

    window.events.closing += closing
    def watch():
        service.stopping.wait()
        window.destroy()
    threading.Thread(target=watch, daemon=True).start()
    try:
        icon.run_detached()
        webview.start(gui="edgechromium")
    finally:
        icon.stop()
        service.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--stop", action="store_true")
    # Retained for isolated diagnostics; normal users always use defaults.
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--test-shutdown", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    data_dir = args.data_dir.expanduser().resolve()
    service = None
    if not 1 <= args.port <= 65535:
        dialog("端口必须在 1～65535 之间", error=True)
        return 1
    try:
        if args.stop:
            return stop_service(data_dir)
        require_webview_runtime()
        shutdown_executor = None
        if args.test_shutdown:
            if '--data-dir' not in sys.argv or data_dir == default_data_dir().resolve() or args.port == 8788:
                raise RuntimeError('关机验收须使用独立数据目录和测试端口')
            def shutdown_executor():
                from auto_shutdown import shutdown_command
                with (data_dir/'shutdown-test.jsonl').open('a',encoding='utf-8') as output:
                    output.write(json.dumps({'command':shutdown_command(),'executed':False})+'\n')
        service = DesktopService(data_dir, args.port, shutdown_executor=shutdown_executor)
        if not service.start():
            return 0
        logger = configure_logging(data_dir)
        logger.info("%s v%s 已启动：%s；数据目录：%s", TITLE, VERSION, service.url, data_dir)
        run_tray(service)
        return 0
    except Exception as error:
        if service and service.ready:
            service.close()
        logging.getLogger("jinan.desktop").exception("启动或关闭服务失败")
        dialog(f"{error}\n\n数据和日志目录：{data_dir}", error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
