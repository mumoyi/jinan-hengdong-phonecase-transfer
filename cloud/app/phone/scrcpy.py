"""检测 / 拉起 scrcpy，仅用于投屏监看。"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def scrcpy_path() -> str | None:
    return shutil.which("scrcpy")


def is_running() -> bool:
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq scrcpy.exe", "/NH"],
                capture_output=True,
                text=True,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError:
            return False
        return "scrcpy.exe" in (proc.stdout or "").lower()
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "scrcpy"],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except FileNotFoundError:
        return False


def start(serial: str | None = None) -> tuple[bool, str]:
    from app.config import IN_DOCKER

    if IN_DOCKER:
        return False, "投屏请在 Windows 主机双击 win\\start-scrcpy.bat（容器里弹不出窗口）"
    binary = scrcpy_path()
    if not binary:
        return False, "未安装 scrcpy。Windows 请先运行 win\\download-tools.bat"
    if is_running():
        return True, "scrcpy 已在运行"
    cmd = [
        binary,
        "--no-audio",
        "--window-title",
        "抖音SKU采集",
        "--max-fps",
        "30",
    ]
    if serial:
        cmd.extend(["--serial", serial])
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"启动 scrcpy 失败：{exc}"
    for _ in range(8):
        time.sleep(0.4)
        if is_running():
            return True, "已启动 scrcpy"
    return True, "已尝试启动 scrcpy（窗口可能正在打开）"
