"""Run with the Python in .build-venv after installing requirements-build.txt."""
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

from service_version import VERSION
from desktop_launcher import tray_icon_image

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "release"
WORK = ROOT / ".packaging-build"
ARCHIVE_NAME = "朝杨网络上架调度-windows-x64.zip"
PORTABLE_NAME = "朝杨网络上架调度-windows-x64"


def publish_portable(package: Path, output_dir: Path) -> Path:
    output_dir = output_dir.resolve()
    portable = output_dir / PORTABLE_NAME
    previous = output_dir / ".previous-portable"
    old_packages = [p for p in output_dir.iterdir() if p.is_dir() and (
        p.name == PORTABLE_NAME or re.fullmatch(r"朝杨网络上架调度-v\d+(?:\.\d+)*-windows-x64", p.name))]
    for folder in old_packages:
        if folder.is_symlink() or folder.is_junction() or folder.resolve().parent != output_dir:
            raise RuntimeError(f"发布目录不是普通子目录：{folder}")
        executable = folder / "启动服务.exe"
        if os.name == "nt" and executable.exists():
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            kernel.CreateFileW.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.CreateFileW(str(executable), 0x80000000, 0, None, 3, 0, None)
            if handle == wintypes.HANDLE(-1).value:
                raise RuntimeError(f"请先退出正在使用的调度程序，再重新构建：{executable}")
            kernel.CloseHandle(handle)
    if previous.exists():
        raise RuntimeError(f"发现未处理的发布备份，请先检查：{previous}")
    if portable.exists():
        os.replace(portable, previous)
    try:
        os.replace(package, portable)
    except Exception:
        if previous.exists():
            os.replace(previous, portable)
        raise
    # Only verified direct release children are removed after the new package is in place.
    for old in [previous, *(p for p in old_packages if p != portable)]:
        if old.exists():
            if old.resolve().parent != output_dir or old.is_symlink() or old.is_junction():
                raise RuntimeError(f"清理路径超出发布目录：{old}")
            shutil.rmtree(old)
    return portable


def publish_archive(package: Path, output_dir: Path) -> tuple[Path, str]:
    archive = output_dir / ARCHIVE_NAME
    temporary = output_dir / (ARCHIVE_NAME + ".tmp")
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as z:
        for source in sorted(package.rglob("*")):
            if source.is_file():
                z.write(source, str(Path("朝杨网络上架调度") / source.relative_to(package)))
    os.replace(temporary, archive)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    (output_dir / (ARCHIVE_NAME + ".sha256")).write_text(
        checksum + "  " + ARCHIVE_NAME + "\n", encoding="utf-8")
    for old_archive in output_dir.glob("朝杨网络上架调度-v*-windows-x64.zip"):
        old_archive.unlink()
        old_archive.with_name(old_archive.name + ".sha256").unlink(missing_ok=True)
    return archive, checksum


def main():
    OUT.mkdir(exist_ok=True)
    WORK.mkdir(exist_ok=True)
    icon = WORK / "scheduler.ico"
    tray_icon_image().save(icon, sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
        "--name", "启动服务", "--icon", str(icon), "--distpath", str(WORK / "dist"),
        "--workpath", str(WORK / "work"), "--specpath", str(WORK),
        "--hidden-import", "pystray._win32", "--exclude-module", "tkinter",
        str(ROOT / "desktop_launcher.py"),
    ], cwd=ROOT, check=True)
    package = WORK / "dist" / "启动服务"
    # UTF-8 + explicit code page, so %~dp0 and the Chinese executable name work.
    (package / "停止服务.cmd").write_bytes(
        ('@echo off\r\nchcp 65001 >nul\r\nsetlocal\r\n'
         'start "" /wait "%~dp0启动服务.exe" --stop\r\n'
         'exit /b %errorlevel%\r\n').encode("utf-8"))
    shutil.copyfile(ROOT / "使用说明.txt", package / "使用说明.txt")
    shutil.copyfile(ROOT / "影刀接入说明.md", package / "影刀接入说明.md")
    shutil.copyfile(ROOT / "rpa_handshake.py", package / "rpa_handshake.py")
    shutil.copyfile(ROOT / "phonecase_rpa.py", package / "phonecase_rpa.py")
    shutil.copyfile(ROOT / "手机壳接入说明.md", package / "手机壳接入说明.md")
    licenses = package / "_internal" / "licenses"
    licenses.mkdir(exist_ok=True)
    from importlib.metadata import distribution
    for name in ("pystray", "Pillow", "six", "pyinstaller"):
        dist = distribution(name)
        for file in dist.files or []:
            if "license" in Path(file).name.lower() or "copying" in Path(file).name.lower():
                source = Path(dist.locate_file(file))
                if source.is_file():
                    shutil.copyfile(source, licenses / (name + "-" + source.name))
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.exists():
        shutil.copyfile(python_license, licenses / "Python-LICENSE.txt")
    portable = publish_portable(package, OUT)
    archive, checksum = publish_archive(portable, OUT)
    (OUT / "build-info.json").write_text(json.dumps({
        "version": VERSION, "python": sys.version, "architecture": "Windows x64",
        "packages": {name: distribution(name).version for name in ("pyinstaller", "pystray", "Pillow")},
        "sourceSha256": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                         for name in ("main.py", "image_renamer.py", "material_uploads.py", "desktop_launcher.py", "service_version.py", "phonecase.py", "cloud_imports.py", "phonecase_http.py", "phonecase_ui.py", "phonecase_rpa.py", "phonecase_attributes.py", "cloud_product.py")},
        "zipSha256": checksum,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    if WORK.resolve().parent != ROOT.resolve() or WORK.is_symlink() or WORK.is_junction():
        raise RuntimeError(f"构建缓存路径异常：{WORK}")
    shutil.rmtree(WORK)
    print(archive)
    print("SHA256: " + checksum)


if __name__ == "__main__":
    main()
