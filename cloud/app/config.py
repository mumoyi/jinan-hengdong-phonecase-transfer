import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    path = ROOT / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()

# 抓取机安装目录。云端下发的代码跑在 code/ 里，工具和数据仍放在安装目录。
_AGENT_HOME = Path(os.environ["AGENT_HOME"]) if os.environ.get("AGENT_HOME") else None
# 打包进程序目录的 adb / scrcpy，以及用户目录里的官方工具
_TOOL_DIRS = (
    ROOT / "tools" / "platform-tools",
    ROOT / "tools" / "scrcpy",
    ROOT / "win" / "tools" / "platform-tools",
    ROOT / "win" / "tools" / "scrcpy",
    Path.home() / ".local" / "bin",
)
if _AGENT_HOME:
    _TOOL_DIRS = (
        _AGENT_HOME / "tools" / "platform-tools",
        _AGENT_HOME / "tools" / "scrcpy",
        *_TOOL_DIRS,
    )
_extra = [str(path) for path in _TOOL_DIRS if path.is_dir()]
if _extra:
    os.environ["PATH"] = os.pathsep.join(_extra) + os.pathsep + os.environ.get("PATH", "")
DATA_DIR = (_AGENT_HOME or ROOT) / "data"
DB_PATH = DATA_DIR / "app.db"
MEDIA_DIR = DATA_DIR / "media"
DEBUG_DIR = DATA_DIR / "debug"
FRONTEND_DIST = ROOT / "frontend" / "dist"

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8787"))

# Docker 里连 Windows 主机 ADB：ADB_HOST=host.docker.internal
ADB_HOST = os.environ.get("ADB_HOST", "127.0.0.1")
ADB_PORT = int(os.environ.get("ADB_PORT", "5037"))
# 同一台电脑上还开着模拟器时，用它指定采集用哪台设备；不填就优先用 USB 插着的真机
ADB_SERIAL = os.environ.get("ADB_SERIAL", "").strip()
IN_DOCKER = os.environ.get("IN_DOCKER", "").lower() in ("1", "true", "yes")

_adb_sock = os.environ.get("ADB_SERVER_SOCKET") or f"tcp:{ADB_HOST}:{ADB_PORT}"
os.environ["ADB_SERVER_SOCKET"] = _adb_sock

DOUYIN_PACKAGE = "com.ss.android.ugc.aweme"

PRODUCT_PAGE_TIMEOUT = 25
SKU_PANEL_TIMEOUT = 15
OCR_POLL_INTERVAL = 1.2

MIMO_BASE_URL = os.environ.get("MIMO_BASE_URL", "https://token-plan-cn.xiaomimimo.com/v1").rstrip("/")
MIMO_API_KEY = os.environ.get("MIMO_API_KEY", "")
MIMO_MODEL = os.environ.get("MIMO_MODEL", "mimo-v2.6-pro")

CLOUD_MODE = os.environ.get("CLOUD_MODE", "").lower() in ("1", "true", "yes")
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")
PUBLIC_PREFIX = os.environ.get("PUBLIC_PREFIX", "").rstrip("/")
# 公网地址，开放接口文档里用作 Base URL
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://dysku.weeksir.xin").rstrip("/")
# 开放接口允许的浏览器来源，逗号分隔；默认不开
ALLOWED_ORIGINS = [
    origin.strip() for origin in os.environ.get("ALLOWED_ORIGINS", "").split(",") if origin.strip()
]

# 首次启动没有管理员时用这组账号创建；密码留空则随机生成并打印到日志
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin").strip() or "admin"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
# 走 HTTPS 时打开，登录 cookie 带 Secure
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes")

DOUYIN_HOSTS = (
    "v.douyin.com",
    "www.douyin.com",
    "douyin.com",
    "www.iesdouyin.com",
    "iesdouyin.com",
)
