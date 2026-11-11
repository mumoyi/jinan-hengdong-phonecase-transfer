"""Build the independent Windows desktop delivery with the project interpreter."""
from pathlib import Path
from importlib.metadata import distribution
import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from desktop_launcher import tray_icon_image
from service_version import VERSION

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
OUT = PROJECT / "release"
WORK = PROJECT / ".packaging-build"
NAME = "晋安恒东手机壳搬货"


def main():
    OUT.mkdir(exist_ok=True)
    WORK.mkdir(exist_ok=True)
    icon = WORK / "app.ico"
    tray_icon_image().save(icon, sizes=[(16,16),(32,32),(48,48),(64,64)])
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
        "--name", NAME, "--icon", str(icon), "--distpath", str(OUT),
        "--workpath", str(WORK/"work"), "--specpath", str(WORK),
        "--collect-all", "webview", "--hidden-import", "clr", "--hidden-import", "pystray._win32", "--exclude-module", "tkinter",
        str(ROOT/"desktop_launcher.py")], cwd=ROOT, check=True)
    package = OUT / NAME
    (package/"停止搬货.cmd").write_bytes((
        '@echo off\r\nchcp 65001 >nul\r\nstart "" /wait "%~dp0'+NAME+'.exe" --stop\r\nexit /b %errorlevel%\r\n').encode("utf-8"))
    for source in (PROJECT/"docs").glob("*.md"):
        if source.name in ("客户操作说明.md", "影刀接入说明.md"):
            shutil.copyfile(source, package/source.name)
    shutil.copyfile(ROOT/"rpa_handshake.py",package/"rpa_handshake.py")
    licenses=package/"_internal"/"licenses"
    licenses.mkdir(exist_ok=True)
    for name in ("pywebview","pythonnet","clr_loader","Pillow","pystray","six","pyinstaller"):
        dist=distribution(name)
        for file in dist.files or []:
            if "license" in Path(file).name.lower() or "copying" in Path(file).name.lower():
                source=Path(dist.locate_file(file))
                if source.is_file(): shutil.copyfile(source,licenses/(name+"-"+source.name))
    python_license=Path(sys.base_prefix)/"LICENSE.txt"
    if python_license.exists(): shutil.copyfile(python_license,licenses/"Python-LICENSE.txt")
    archive=OUT/(NAME+"-windows-x64.zip")
    with zipfile.ZipFile(archive,"w",zipfile.ZIP_DEFLATED) as z:
        for file in sorted(package.rglob("*")):
            if file.is_file():z.write(file,Path(NAME)/file.relative_to(package))
    checksum=hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(checksum+"  "+archive.name+"\n",encoding="utf-8")
    (OUT/"build-info.json").write_text(json.dumps({"version":VERSION,"python":sys.version,
        "packages":{n:distribution(n).version for n in ("pywebview","Pillow","pystray","pyinstaller")},
        "sourceSha256":{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in ROOT.glob("*.py")},
        "zipSha256":checksum},ensure_ascii=False,indent=2),encoding="utf-8")
    print(archive)
    print("SHA256: "+checksum)

if __name__=="__main__":main()
