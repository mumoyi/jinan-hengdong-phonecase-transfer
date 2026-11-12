"""Build the independent Windows desktop delivery with the project interpreter."""
from pathlib import Path
from importlib.metadata import distribution
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from desktop_launcher import InstanceLock, tray_icon_image
from service_version import VERSION

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
OUT = PROJECT / "release"
WORK = PROJECT / ".packaging-build"
NAME = "手机壳搬货"
ARCHIVE = NAME + "-windows-x64.zip"
OUTPUTS = (NAME, ARCHIVE, ARCHIVE + ".sha256", "build-info.json")


def validate_package(package):
    expected = {NAME + '.exe', '_internal', '使用说明.txt', '停止搬货.cmd'}
    if {p.name for p in package.iterdir()} != expected:
        raise RuntimeError('客户包只能包含主程序、运行依赖、使用说明和停止入口')
    if not (package / (NAME + '.exe')).is_file() or not (package / '_internal').is_dir():
        raise RuntimeError('客户包缺少程序或运行依赖')
    forbidden = {'.git', '.venv', 'evidence', 'logs', 'link-cache', 'service-control'}
    for file in package.rglob('*'):
        if file.is_symlink() or forbidden.intersection(file.relative_to(package).parts):
            raise RuntimeError(f'客户包包含非交付文件：{file}')
        if file.is_file() and (file.suffix.lower() in {'.py', '.pyc', '.pem', '.key', '.sqlite3', '.db'}
                               or file.name.startswith(('.env', 'scheduler.sqlite3'))):
            raise RuntimeError(f'客户包包含源码或运行数据：{file}')
    if not (package / '_internal/licenses/Python-LICENSE.txt').is_file():
        raise RuntimeError('客户包缺少 Python 许可证')


def check_unlocked(paths):
    """Check Windows sharing locks before moving any previous release file."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    close = kernel.CloseHandle
    close.argtypes = [ctypes.c_void_p]
    for path in paths:
        files = path.rglob('*') if path.is_dir() else [path]
        for file in files:
            if not file.is_file():
                continue
            handle = create(str(file.resolve()), 0x80000000, 0, None, 3, 0x80, None)
            if handle == ctypes.c_void_p(-1).value:
                raise RuntimeError(f'交付文件被占用或不可访问，请关闭占用程序后重试：{file}')
            close(handle)


def publish(staging, output):
    """Retain the previous release until every new artifact has been installed."""
    output.mkdir(parents=True, exist_ok=True)
    check_unlocked([output / name for name in OUTPUTS])
    backup = staging / 'previous'
    backup.mkdir()
    moved, installed = [], []
    try:
        for name in OUTPUTS:
            if (output / name).exists():
                os.replace(output / name, backup / name)
                moved.append(name)
        for name in OUTPUTS:
            os.replace(staging / name, output / name)
            installed.append(name)
    except OSError as exc:
        for name in reversed(installed):
            os.replace(output / name, staging / name)
        for name in reversed(moved):
            os.replace(backup / name, output / name)
        raise RuntimeError('交付文件替换失败，旧交付包已恢复；请关闭占用程序后重试：'+str(exc)) from None
    shutil.rmtree(backup)


def build(staging):
    icon = staging / "app.ico"
    tray_icon_image().save(icon, sizes=[(16,16),(32,32),(48,48),(64,64)])
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
        "--name", NAME, "--icon", str(icon), "--distpath", str(staging),
        "--workpath", str(staging/"work"), "--specpath", str(staging),
        "--collect-submodules", "webview", "--collect-data", "webview", "--collect-binaries", "webview",
        "--hidden-import", "clr", "--hidden-import", "pystray._win32", "--exclude-module", "tkinter",
        str(ROOT/"desktop_launcher.py")], cwd=ROOT, check=True)
    package = staging / NAME
    (package/"停止搬货.cmd").write_bytes((
        '@echo off\r\nchcp 65001 >nul\r\nstart "" /wait "%~dp0'+NAME+'.exe" --stop\r\nexit /b %errorlevel%\r\n').encode("utf-8"))
    shutil.copyfile(PROJECT/'docs/使用说明.txt', package/'使用说明.txt')
    licenses=package/"_internal"/"licenses"
    licenses.mkdir(exist_ok=True)
    for name in ("pywebview","pythonnet","clr_loader","Pillow","pystray","six","pyinstaller","xlrd"):
        dist=distribution(name)
        for file in dist.files or []:
            if "license" in Path(file).name.lower() or "copying" in Path(file).name.lower():
                source=Path(dist.locate_file(file))
                if source.is_file(): shutil.copyfile(source,licenses/(name+"-"+source.name))
    python_license=Path(sys.base_prefix)/"LICENSE.txt"
    if python_license.exists(): shutil.copyfile(python_license,licenses/"Python-LICENSE.txt")
    validate_package(package)
    archive=staging/ARCHIVE
    with zipfile.ZipFile(archive,"w",zipfile.ZIP_DEFLATED) as z:
        for file in sorted(package.rglob("*")):
            if file.is_file():z.write(file,Path(NAME)/file.relative_to(package))
    with zipfile.ZipFile(archive) as z:
        if z.testzip() is not None:
            raise RuntimeError('压缩包完整性检查失败')
        for file in package.rglob('*'):
            if file.is_file() and z.read((Path(NAME)/file.relative_to(package)).as_posix()) != file.read_bytes():
                raise RuntimeError(f'压缩包内容不一致：{file}')
    checksum=hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(checksum+"  "+archive.name+"\n",encoding="utf-8")
    (staging/"build-info.json").write_text(json.dumps({"version":VERSION,"python":sys.version,
        "packages":{n:distribution(n).version for n in ("pywebview","Pillow","pystray","pyinstaller","xlrd")},
        "sourceSha256":{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in ROOT.glob("*.py")},
        "zipSha256":checksum},ensure_ascii=False,indent=2),encoding="utf-8")
    return checksum


def main():
    WORK.mkdir(exist_ok=True)
    lock = InstanceLock(WORK/'build.lock')
    if not lock.acquire():
        raise RuntimeError('已有构建正在进行，请等待完成后重试')
    staging = Path(tempfile.mkdtemp(prefix='customer-', dir=WORK))
    try:
        checksum = build(staging)
        publish(staging, OUT)
        print(OUT/ARCHIVE)
        print('SHA256: '+checksum)
    finally:
        backup = staging/'previous'
        if backup.exists() and any(backup.iterdir()):
            print('旧交付文件保存在：'+str(backup), file=sys.stderr)
        else:
            shutil.rmtree(staging)
        lock.release()

if __name__=="__main__":main()
