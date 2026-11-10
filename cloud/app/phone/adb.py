"""ADB 设备封装：截图、点击、滑动、打开链接。"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image

from app.config import ADB_HOST, ADB_PORT, ADB_SERIAL, DOUYIN_PACKAGE, IN_DOCKER


def _adb_client():
    from adbutils import AdbClient

    return AdbClient(host=ADB_HOST, port=ADB_PORT)


def adb_available() -> bool:
    try:
        _adb_client().device_list()
        return True
    except Exception:
        return shutil.which("adb") is not None


def _pick_device(devices: list) -> Any:
    """模拟器（127.0.0.1:16384、emulator-5554）连在同一个 adb 上时，不能让采集跑到模拟器上去。"""
    serials = [getattr(d, "serial", None) or str(d) for d in devices]
    if ADB_SERIAL:
        if ADB_SERIAL in serials:
            return devices[serials.index(ADB_SERIAL)]
        raise RuntimeError(f"没找到指定的设备 {ADB_SERIAL}，当前在线：{'、'.join(serials)}")
    for dev, serial in zip(devices, serials):
        if ":" not in serial and not serial.startswith("emulator-"):
            return dev
    return devices[0]


@dataclass
class DeviceInfo:
    online: bool
    serial: str | None = None
    model: str | None = None
    douyin_installed: bool | None = None
    message: str = ""


def probe_device() -> DeviceInfo:
    try:
        client = _adb_client()
        devices = client.device_list()
    except Exception as exc:  # noqa: BLE001
        hint = (
            f"连不上 ADB（{ADB_HOST}:{ADB_PORT}）：{exc}"
            + ("。请在 Windows 运行 win\\start-adb.bat，手机用 USB 插在 Windows 上。" if IN_DOCKER else "")
        )
        return DeviceInfo(online=False, message=hint)
    if not devices:
        msg = "未检测到安卓设备，请打开 USB 调试并授权本机"
        if IN_DOCKER:
            msg = "Windows 主机未检测到手机。请 USB 插入 Windows、打开调试，再运行 win\\start-adb.bat"
        return DeviceInfo(online=False, message=msg)
    try:
        dev = _pick_device(devices)
    except RuntimeError as exc:
        return DeviceInfo(online=False, message=str(exc))
    serial = getattr(dev, "serial", None) or str(dev)
    model = None
    douyin = None
    try:
        model = dev.prop.model
    except Exception:
        try:
            model = (dev.shell("getprop ro.product.model") or "").strip() or None
        except Exception:
            model = None
    try:
        out = dev.shell(f"pm path {DOUYIN_PACKAGE}") or ""
        douyin = "package:" in out
    except Exception:
        douyin = None
    return DeviceInfo(
        online=True,
        serial=serial,
        model=model,
        douyin_installed=douyin,
        message="设备在线" if douyin is not False else "设备在线，但未安装抖音",
    )


class Phone:
    def __init__(self, serial: str | None = None) -> None:
        client = _adb_client()
        if serial:
            self.d = client.device(serial)
        else:
            devices = client.device_list()
            if not devices:
                raise RuntimeError("未检测到安卓设备")
            self.d = _pick_device(devices)
        self.serial = getattr(self.d, "serial", None) or ""
        self._u2: Any = None
        self._screen: tuple[int, int] | None = None
        self.last_screenshot: Image.Image | None = None

    @classmethod
    def connect(cls) -> Phone:
        info = probe_device()
        if not info.online:
            raise RuntimeError(info.message)
        return cls(info.serial)

    def screen_size(self) -> tuple[int, int]:
        if self._screen:
            return self._screen
        raw = (self.d.shell("wm size") or "").strip()
        # Physical size: 1080x2400  or  Override size: ...
        w = h = 0
        for line in raw.splitlines():
            if ":" in line and "x" in line:
                part = line.split(":")[-1].strip()
                if "x" in part:
                    a, b = part.split("x")[:2]
                    try:
                        w, h = int(a), int(b)
                    except ValueError:
                        continue
        if w and h:
            self._screen = (w, h)
            return self._screen
        img = self.screenshot()
        self._screen = img.size
        return self._screen

    def screenshot(self) -> Image.Image:
        img = self.d.screenshot()
        if not isinstance(img, Image.Image):
            from io import BytesIO

            img = Image.open(BytesIO(img)).convert("RGB")
        else:
            img = img.convert("RGB")
        self.last_screenshot = img
        return img

    def _scale(self, x: int, y: int, img: Image.Image | None = None) -> tuple[int, int]:
        img = img or self.last_screenshot
        sw, sh = self.screen_size()
        if img is None or img.size == (sw, sh) or img.width == 0:
            return int(x), int(y)
        ax = int(x * sw / img.width)
        ay = int(y * sh / img.height)
        return ax, ay

    def click(self, x: int, y: int, img: Image.Image | None = None) -> None:
        ax, ay = self._scale(x, y, img)
        d = self.u2()
        if d:
            try:
                d.click(ax, ay)
                return
            except Exception:
                pass
        self.d.shell(f"input tap {ax} {ay}")

    def double_click(self, x: int, y: int) -> None:
        ax, ay = self._scale(x, y)
        d = self.u2()
        if d:
            try:
                d.double_click(ax, ay, 0.08)
                return
            except Exception:
                pass
        self.d.shell(f"input tap {ax} {ay} && input tap {ax} {ay}")

    def click_desc(self, desc: str) -> bool:
        d = self.u2()
        if not d:
            return False
        try:
            node = d(description=desc)
            if node.exists(timeout=1.0):
                node.click()
                return True
            node = d(descriptionContains=desc)
            if node.exists(timeout=0.6):
                node.click()
                return True
        except Exception:
            return False
        return False

    def back(self) -> None:
        self.d.shell("input keyevent 4")

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 350,
        img: Image.Image | None = None,
    ) -> None:
        a1, b1 = self._scale(x1, y1, img)
        a2, b2 = self._scale(x2, y2, img)
        self.d.shell(f"input swipe {a1} {b1} {a2} {b2} {duration_ms}")

    def wake(self) -> None:
        self.d.shell("input keyevent KEYCODE_WAKEUP")
        time.sleep(0.3)
        # 点亮后尽量保持，不改用户超时设置
        try:
            self.d.shell("svc power stayon usb")
        except Exception:
            pass

    def open_url(self, url: str) -> None:
        escaped = url.replace("'", "")
        cmd = (
            "am start -a android.intent.action.VIEW "
            f"-d '{escaped}' -p {DOUYIN_PACKAGE}"
        )
        out = self.d.shell(cmd) or ""
        if "Error" in out or "Exception" in out:
            # 不限定包名再试一次，让系统解析短链
            cmd2 = f"am start -a android.intent.action.VIEW -d '{escaped}'"
            out2 = self.d.shell(cmd2) or ""
            if "Error" in out2 or "Exception" in out2:
                raise RuntimeError(f"打开链接失败：{out2 or out}")

    def force_stop_douyin(self) -> None:
        self.d.shell(f"am force-stop {DOUYIN_PACKAGE}")

    def launch_douyin(self) -> None:
        self.d.shell(f"monkey -p {DOUYIN_PACKAGE} -c android.intent.category.LAUNCHER 1")

    def current_focus(self) -> str:
        try:
            raw = self.d.shell("dumpsys window | grep -E mCurrentFocus|mFocusedApp") or ""
            return raw
        except Exception:
            return ""

    def u2(self) -> Any | None:
        if self._u2 is not None:
            return self._u2
        try:
            import uiautomator2 as u2

            self._u2 = u2.connect(self.serial)
            return self._u2
        except Exception:
            self._u2 = False
            return None

    def click_text_u2(self, *texts: str, timeout: float = 2.0) -> bool:
        d = self.u2()
        if not d:
            return False
        for text in texts:
            try:
                node = d(textContains=text)
                if node.exists(timeout=timeout):
                    node.click()
                    return True
            except Exception:
                continue
        return False
