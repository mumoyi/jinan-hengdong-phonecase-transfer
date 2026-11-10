from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import select
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from urllib.parse import parse_qs, quote, urlsplit
from datetime import timezone, timedelta
import image_renamer
from material_uploads import MaterialUploads
from phonecase import LinkProducts
from cloud_imports import CloudImports
from phonecase_http import handle_get as phonecase_get, handle_post as phonecase_post
from service_version import SERVICE_ID, VERSION
try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python builds without zoneinfo
    ZoneInfo = None  # type: ignore[assignment,misc]


SERVICE_NAME = "朝杨网络影刀串行调度服务"
try:
    TIMEZONE = ZoneInfo("Asia/Shanghai") if ZoneInfo else timezone(timedelta(hours=8))
except Exception:  # tzdata is absent in some embedded Windows Python builds.
    TIMEZONE = timezone(timedelta(hours=8))
HEARTBEAT_INTERVAL_SECONDS = 120
HEARTBEAT_TIMEOUT_SECONDS = 600
HANDOFF_DELAY_SECONDS = 10
SIGNAL_RETRY_SECONDS = 30
MAX_SIGNAL_RETRIES = 3
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
READ_CHUNK_BYTES = 1024 * 1024
SYSTEM_CACHE_NAMES = frozenset({"thumbs.db", "ehthumbs.db", "desktop.ini"})

APPS = [
    {"id": "p1", "name": "拼多多"},
    {"id": "p2", "name": "淘宝"},
    {"id": "p3", "name": "京东"},
    {"id": "p4", "name": "抖店"},
]
APP_IDS = [app["id"] for app in APPS]
COMPONENTS = [
    {"id": "pricing", "label": "产品定价表.xlsx", "kind": "file", "name": "产品定价表.xlsx", "scope": "listing"},
    {"id": "title", "label": "标题.txt", "kind": "file", "name": "标题.txt", "scope": "product"},
    {"id": "main_images", "label": "页面展示主图/", "kind": "directory", "name": "页面展示主图", "scope": "product"},
    {"id": "square_images", "label": "1比1主图/", "kind": "directory", "name": "1比1主图", "scope": "product"},
    {"id": "white_image", "label": "白底图/", "kind": "directory", "name": "白底图", "scope": "product"},
    {"id": "selling_images", "label": "材质卖点图/", "kind": "directory", "name": "材质卖点图", "scope": "product"},
    {"id": "sku_images", "label": "SKU图/", "kind": "directory", "name": "SKU图", "scope": "product"},
    {"id": "detail_images", "label": "详情图/", "kind": "directory", "name": "详情图", "scope": "product"},
    {"id": "video", "label": "主图视频/", "kind": "directory", "name": "主图视频", "scope": "product"},
]
DEFAULT_RULES = {app_id: {component["id"]: component["id"] != "video" for component in COMPONENTS} for app_id in APP_IDS}
PUBLISH_BY_IMAGE_CHOICES = ["是", "否"]
TAOBAO_SHOP_CHOICES = ["TFZF", "cat kite"]
COMPOSITION_CONTENT_CHOICES = ["100%", "96%（含）-100%（不含）", "91%(含)-95%(含)", "31%（含）—50%（含）", "30%及以下"]


class APIError(Exception):
    def __init__(self, status: int, message: str, details: Any = None):
        super().__init__(message)
        self.status = status
        self.details = details


def now_local() -> datetime:
    return datetime.now(TIMEZONE)


def timestamp() -> str:
    return now_local().isoformat(timespec="seconds")


def choose_local_directory() -> Path | None:
    if os.name != "nt":
        raise APIError(501, "本机源目录模式仅支持 Windows 文件夹选择窗口")
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.Text = '朝杨网络 · 选择材料目录'; "
        "$owner.StartPosition = 'CenterScreen'; "
        "$owner.Size = New-Object System.Drawing.Size(1, 1); "
        "$owner.ShowInTaskbar = $false; $owner.TopMost = $true; "
        "$dialog = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$dialog.Description = '选择上架类目目录（目录内直接包含款号文件夹）'; "
        "$dialog.ShowNewFolderButton = $false; "
        "try { $owner.Show(); $owner.Activate(); "
        "if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) "
        "{ [Console]::Out.Write($dialog.SelectedPath) } "
        "} finally { $dialog.Dispose(); $owner.Dispose() }"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True,
        )
    except subprocess.TimeoutExpired as error:
        raise APIError(408, "选择材料目录超时，选择窗口已关闭，请重新点击上传材料") from error
    except (OSError, subprocess.CalledProcessError) as error:
        raise APIError(500, f"无法打开本机文件夹选择窗口：{error}") from error
    selected = result.stdout.strip()
    return Path(selected) if selected else None


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_load(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


class Scheduler:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir.expanduser().resolve()
        self.db_path = self.data_dir / "scheduler.sqlite3"
        self.drafts_dir = self.data_dir / "drafts"
        self.batches_dir = self.data_dir / "batches"
        self.signals_dir = self.data_dir / "signals"
        self._lock = threading.RLock()
        self.stop_event = threading.Event()
        self._signal_lock = threading.Lock()
        self._source_picker_requests: dict[str, dict[str, Any]] = {}
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.drafts_dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir.mkdir(parents=True, exist_ok=True)
        self.signals_dir.mkdir(parents=True, exist_ok=True)
        for app_id in APP_IDS:
            (self.signals_dir / app_id).mkdir(parents=True, exist_ok=True)
        self._init_db()
        self.uploads = MaterialUploads(self, APIError)
        self.links = LinkProducts(self, APIError)
        self.cloud_imports = CloudImports(self, APIError)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            if self.stop_event.is_set():
                raise APIError(503, "服务正在关闭")
            connection = self._connect()
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def _init_db(self) -> None:
        with self._lock, self._connection() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    schedule_time TEXT NOT NULL,
                    queue_mode TEXT NOT NULL,
                    component_rules TEXT NOT NULL,
                    active_process_names TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    submitted_at TEXT,
                    started_at TEXT,
                    completed_at TEXT,
                    message TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS batch_apps (
                    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                    app_id TEXT NOT NULL,
                    uploaded INTEGER NOT NULL DEFAULT 0,
                    upload_started INTEGER NOT NULL DEFAULT 0,
                    root_name TEXT NOT NULL DEFAULT '',
                    material_path TEXT NOT NULL DEFAULT '',
                    file_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'not_uploaded',
                    validation_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (batch_id, app_id)
                );
                CREATE TABLE IF NOT EXISTS draft_files (
                    batch_id TEXT NOT NULL,
                    app_id TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY (batch_id, app_id, relative_path),
                    FOREIGN KEY (batch_id, app_id) REFERENCES batch_apps(batch_id, app_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS night_runs (
                    run_date TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    queue_mode TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS night_queue (
                    run_date TEXT NOT NULL REFERENCES night_runs(run_date) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    batch_id TEXT NOT NULL REFERENCES batches(id),
                    status TEXT NOT NULL,
                    PRIMARY KEY (run_date, batch_id)
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    app_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    run_token TEXT NOT NULL,
                    trigger_file TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    claimed_at TEXT,
                    last_heartbeat_at TEXT,
                    heartbeat_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    finished_at TEXT
                );
                CREATE TABLE IF NOT EXISTS service_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_run_id TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    message TEXT NOT NULL,
                    data_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_batches_status ON batches(status, submitted_at);
                CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_events_created ON events(id DESC);
                """
            )
            if "schedule_enabled" not in {row["name"] for row in connection.execute("PRAGMA table_info(settings)")}:
                # Existing installs retain their configured daily schedule; new installs opt in.
                connection.execute("ALTER TABLE settings ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 1")
            connection.execute(
                "INSERT OR IGNORE INTO settings (id, schedule_time, queue_mode, component_rules, active_process_names, schedule_enabled) VALUES (1, '21:00', 'latest', ?, '[]', 0)",
                (json_dump(DEFAULT_RULES),),
            )
            connection.execute("INSERT OR IGNORE INTO service_state (id, active_run_id) VALUES (1, NULL)")
            if "trigger_directories" not in {row["name"] for row in connection.execute("PRAGMA table_info(settings)")}:
                connection.execute("ALTER TABLE settings ADD COLUMN trigger_directories TEXT NOT NULL DEFAULT '{}'")
            if "next_dispatch_at" not in {row["name"] for row in connection.execute("PRAGMA table_info(service_state)")}:
                connection.execute("ALTER TABLE service_state ADD COLUMN next_dispatch_at TEXT")
            run_columns = {row["name"] for row in connection.execute("PRAGMA table_info(runs)")}
            if "signal_retries" not in run_columns:
                connection.execute("ALTER TABLE runs ADD COLUMN signal_retries INTEGER NOT NULL DEFAULT 0")
            if "last_signal_at" not in run_columns:
                connection.execute("ALTER TABLE runs ADD COLUMN last_signal_at TEXT")
            if 'default_rename_mode' not in {row['name'] for row in connection.execute('PRAGMA table_info(settings)')}:
                connection.execute("ALTER TABLE settings ADD COLUMN default_rename_mode TEXT NOT NULL DEFAULT 'copy'")
            if 'default_convert_sku_to_jpg' not in {row['name'] for row in connection.execute('PRAGMA table_info(settings)')}:
                connection.execute("ALTER TABLE settings ADD COLUMN default_convert_sku_to_jpg INTEGER NOT NULL DEFAULT 1")
            if 'publish_options' not in {row['name'] for row in connection.execute('PRAGMA table_info(batch_apps)')}:
                connection.execute("ALTER TABLE batch_apps ADD COLUMN publish_options TEXT NOT NULL DEFAULT '{}'")
            connection.commit()

    @staticmethod
    def _log(connection: sqlite3.Connection, message: str, scope: str = "service", level: str = "info", data: Any = None) -> None:
        connection.execute(
            "INSERT INTO events (created_at, level, scope, message, data_json) VALUES (?, ?, ?, ?, ?)",
            (timestamp(), level, scope, message, json_dump(data or {})),
        )

    def settings(self) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM settings WHERE id = 1").fetchone()
        rules = json_load(row["component_rules"], DEFAULT_RULES)
        for app_id in APP_IDS:
            rules.setdefault(app_id, DEFAULT_RULES[app_id].copy())
            for component in COMPONENTS:
                rules[app_id].setdefault(component["id"], DEFAULT_RULES[app_id][component["id"]])
        return {
            "scheduleEnabled": bool(row["schedule_enabled"]),
            "scheduleTime": row["schedule_time"],
            "timezone": "Asia/Shanghai",
            "queueMode": row["queue_mode"],
            "defaultRenameMode": row["default_rename_mode"],
            "defaultConvertSkuToJpg": bool(row["default_convert_sku_to_jpg"]),
            "componentRules": rules,
            "components": COMPONENTS,
            "publishOptionChoices": {"publishByImage": PUBLISH_BY_IMAGE_CHOICES, "compositionContent": COMPOSITION_CONTENT_CHOICES, "shopName": TAOBAO_SHOP_CHOICES},
            "activeProcessNames": json_load(row["active_process_names"], []),
            "triggerDirectories": {app_id: str(self.signals_dir / app_id) for app_id in APP_IDS} | json_load(row["trigger_directories"], {}),
            "heartbeatIntervalSeconds": HEARTBEAT_INTERVAL_SECONDS,
            "heartbeatTimeoutSeconds": HEARTBEAT_TIMEOUT_SECONDS,
        }

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if 'defaultRenameMode' in payload and payload['defaultRenameMode'] not in ('copy', 'source'):
            raise APIError(400, 'defaultRenameMode 只能是 copy 或 source')
        if 'defaultConvertSkuToJpg' in payload and not isinstance(payload['defaultConvertSkuToJpg'], bool):
            raise APIError(400, 'defaultConvertSkuToJpg 必须是布尔值')
        if payload and set(payload) <= {'defaultRenameMode', 'defaultConvertSkuToJpg'}:
            with self._transaction() as connection:
                if 'defaultRenameMode' in payload:
                    connection.execute('UPDATE settings SET default_rename_mode=? WHERE id=1', (payload['defaultRenameMode'],))
                if 'defaultConvertSkuToJpg' in payload:
                    connection.execute('UPDATE settings SET default_convert_sku_to_jpg=? WHERE id=1', (payload['defaultConvertSkuToJpg'],))
            return self.settings()
        current = self.settings()
        schedule_enabled = payload.get("scheduleEnabled", current["scheduleEnabled"])
        if not isinstance(schedule_enabled, bool):
            raise APIError(400, "scheduleEnabled 必须是布尔值")
        schedule_time = payload.get("scheduleTime", current["scheduleTime"])
        if not schedule_enabled and schedule_time == "":
            schedule_time = current["scheduleTime"]
        queue_mode = payload.get("queueMode", current["queueMode"])
        if not isinstance(schedule_time, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", schedule_time):
            raise APIError(400, "时间格式应为 HH:MM（24 小时制）")
        if queue_mode not in ("latest", "fifo"):
            raise APIError(400, "queueMode 只能是 latest 或 fifo")

        rules = current["componentRules"]
        submitted_rules = payload.get("componentRules", {})
        if not isinstance(submitted_rules, dict):
            raise APIError(400, "componentRules 格式错误")
        known_components = {component["id"] for component in COMPONENTS}
        for app_id, app_rules in submitted_rules.items():
            if app_id not in APP_IDS or not isinstance(app_rules, dict):
                raise APIError(400, "应用模板配置格式错误")
            for component_id, required in app_rules.items():
                if component_id not in known_components or not isinstance(required, bool):
                    raise APIError(400, "必需项配置格式错误")
                rules[app_id][component_id] = required

        process_names = payload.get("activeProcessNames", current["activeProcessNames"])
        if not isinstance(process_names, list) or any(not isinstance(item, str) for item in process_names):
            raise APIError(400, "进程名列表格式错误")
        process_names = sorted({Path(item.strip()).name.lower() for item in process_names if item.strip()})
        if any("/" in item or "\\" in item for item in process_names):
            raise APIError(400, "进程名只填写可执行文件名，例如 rpa.exe")

        with self._transaction() as connection:
            if 'defaultRenameMode' in payload:
                connection.execute('UPDATE settings SET default_rename_mode=? WHERE id=1', (payload['defaultRenameMode'],))
            if 'defaultConvertSkuToJpg' in payload:
                connection.execute('UPDATE settings SET default_convert_sku_to_jpg=? WHERE id=1', (payload['defaultConvertSkuToJpg'],))
            if "triggerDirectories" in payload:
                submitted = payload["triggerDirectories"]
                if not isinstance(submitted, dict) or any(app_id not in APP_IDS for app_id in submitted):
                    raise APIError(400, "触发器目录配置格式错误")
                directories = self.settings()["triggerDirectories"]
                old_directories = directories.copy()
                for app_id, value in submitted.items():
                    if not isinstance(value, str) or not value.strip():
                        raise APIError(400, f"{app_id} 请填写绝对目录路径")
                    path = Path(value.strip().strip('"')).expanduser()
                    if not path.is_absolute():
                        raise APIError(400, f"{app_id} 请填写绝对目录路径")
                    try:
                        directories[app_id] = str(path.resolve())
                    except (OSError, ValueError) as error:
                        raise APIError(400, f"{app_id} 目录路径无效：{error}") from error
                if len({os.path.normcase(path) for path in directories.values()}) != len(APP_IDS):
                    raise APIError(400, "每个应用必须使用独立的触发器目录，目录不能重复")
                if directories != old_directories:
                    active = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()["active_run_id"]
                    if active:
                        raise APIError(409, "当前有待领取或运行中的任务，请在任务结束后修改触发器目录")
                    for app_id, value in directories.items():
                        path = Path(value)
                        probe = path / (".write-check-" + uuid.uuid4().hex + ".tmp")
                        try:
                            path.mkdir(parents=True, exist_ok=True)
                            with probe.open("xb") as output:
                                output.write(b"check")
                            probe.unlink()
                        except (OSError, ValueError) as error:
                            raise APIError(400, f"{app_id} 目录无法创建或写入：{error}") from error
                    connection.execute("UPDATE settings SET trigger_directories = ? WHERE id = 1", (json_dump(directories),))
            connection.execute(
                "UPDATE settings SET schedule_time = ?, queue_mode = ?, component_rules = ?, active_process_names = ?, schedule_enabled = ? WHERE id = 1",
                (schedule_time, queue_mode, json_dump(rules), json_dump(process_names), int(schedule_enabled)),
            )
            self._log(connection, "服务设置已更新", data={"scheduleEnabled": schedule_enabled, "scheduleTime": schedule_time, "queueMode": queue_mode})
        return self.settings()

    def create_batch(self) -> dict[str, Any]:
        batch_id = "batch-" + now_local().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        created_at = timestamp()
        with self._transaction() as connection:
            connection.execute("INSERT INTO batches (id, status, created_at) VALUES (?, 'draft', ?)", (batch_id, created_at))
            connection.executemany(
                "INSERT INTO batch_apps (batch_id, app_id, status) VALUES (?, ?, 'not_uploaded')",
                [(batch_id, app_id) for app_id in APP_IDS],
            )
            self._log(connection, f"已创建材料批次 {batch_id}", scope=batch_id)
        return {"batchId": batch_id, "status": "draft", "createdAt": created_at}

    @staticmethod
    def validate_publish_options(options: Any, app_id: str = "p1") -> dict[str, str]:
        if app_id == "p2":
            if not isinstance(options, dict) or options.get("shopName") not in TAOBAO_SHOP_CHOICES:
                raise APIError(422, "请先选择淘宝的当前上架店铺")
            return {"shopName": options["shopName"]}
        if not isinstance(options, dict) or options.get("publishByImage") not in PUBLISH_BY_IMAGE_CHOICES or options.get("compositionContent") not in COMPOSITION_CONTENT_CHOICES:
            raise APIError(422, "请先选择拼多多的“是否以图发品”和“成分含量”")
        return {key: options[key] for key in ("publishByImage", "compositionContent")}

    def save_publish_options(self, batch_id: str, app_id: str, options: Any) -> dict[str, str]:
        self._check_id(batch_id)
        if app_id not in ("p1", "p2"):
            raise APIError(400, "只有拼多多和淘宝需要配置上架选项")
        options = self.validate_publish_options(options, app_id)
        with self._transaction() as connection:
            batch = connection.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
            if not batch:
                raise APIError(404, "批次不存在")
            app = connection.execute("SELECT uploaded, publish_options FROM batch_apps WHERE batch_id=? AND app_id=?", (batch_id, app_id)).fetchone()
            if not app["uploaded"]:
                raise APIError(409, "请先上传对应平台材料")
            # Legacy inactive batches may fill previously absent options once.
            active = connection.execute("SELECT 1 FROM night_queue WHERE batch_id=? AND status IN ('queued','running')", (batch_id,)).fetchone()
            if active or batch["status"] in ("queued", "running") or (batch["status"] != "draft" and json_load(app["publish_options"], {})):
                raise APIError(409, "该批次上架选项已冻结，请新建批次修改")
            connection.execute("UPDATE batch_apps SET publish_options=? WHERE batch_id=? AND app_id=?", (json_dump(options), batch_id, app_id))
        return options

    def _require_publish_options(self, connection: sqlite3.Connection, batch_id: str) -> None:
        apps = connection.execute("SELECT app_id, uploaded, publish_options FROM batch_apps WHERE batch_id=? AND app_id IN ('p1','p2')", (batch_id,)).fetchall()
        for app in apps:
            if app["uploaded"]:
                self.validate_publish_options(json_load(app["publish_options"], {}), app["app_id"])

    @staticmethod
    def _safe_relative_path(value: str) -> tuple[str, ...]:
        if not value or "\x00" in value:
            raise APIError(400, "文件相对路径无效")
        normalized = value.replace("\\", "/")
        path = PurePosixPath(normalized)
        parts = path.parts
        invalid = set('<>:"|?*')
        if path.is_absolute() or not parts or any(part in ("", ".", "..") for part in parts):
            raise APIError(400, "文件相对路径必须位于上传目录内")
        if any(any(char in invalid or ord(char) < 32 for char in part) for part in parts):
            raise APIError(400, "文件名包含 Windows 不支持的字符")
        if any(part.endswith((" ", ".")) for part in parts) or len(normalized) > 800:
            raise APIError(400, "文件名或路径长度无效")
        return parts

    @staticmethod
    def ignored_material_file(name: str) -> bool:
        return name.casefold() in SYSTEM_CACHE_NAMES or name.startswith("~$") or name.endswith(".part")

    def discard_upload(self, relative: str, length: int, stream: BinaryIO) -> dict[str, Any]:
        # Consume the entire request body so the next keep-alive request remains valid.
        remaining = length
        while remaining:
            if self.stop_event.is_set():
                raise APIError(503, "服务正在关闭，上传已中止")
            chunk = stream.read(min(READ_CHUNK_BYTES, remaining))
            if not chunk:
                raise APIError(400, "上传连接提前结束")
            remaining -= len(chunk)
        return {"relativePath": relative, "bytes": 0, "ignored": True}

    def remove_material_caches(self, root: Path) -> int:
        root = root.resolve()
        allowed = (self.drafts_dir, self.batches_dir, self.uploads.root)
        if not any(root.is_relative_to(base.resolve()) and root != base.resolve() for base in allowed):
            raise APIError(409, "仅清理服务材料目录中的系统缓存")
        removed = 0
        def scan_error(error):
            raise error
        try:
            for folder, directories, names in os.walk(root, followlinks=False, onerror=scan_error):
                directories[:] = [name for name in directories
                                  if not Path(folder, name).is_symlink() and not Path(folder, name).is_junction()]
                for name in names:
                    if name.casefold() not in SYSTEM_CACHE_NAMES:
                        continue
                    path = Path(folder, name)
                    if path.is_symlink():
                        continue
                    path.unlink()
                    removed += 1
        except OSError as error:
            raise APIError(409, f"系统缓存清理失败，请关闭占用材料目录的程序后重试：{error}") from error
        return removed

    def refresh_material_index(self, connection, batch_id: str, app_id: str, root: Path) -> int:
        files = self._index_draft_tree(root)
        connection.execute("DELETE FROM draft_files WHERE batch_id=? AND app_id=?", (batch_id, app_id))
        connection.executemany("INSERT INTO draft_files (batch_id,app_id,relative_path,bytes,sha256) VALUES (?,?,?,?,?)",
                               [(batch_id, app_id, relative, size, digest) for relative, size, digest in files])
        connection.execute("UPDATE batch_apps SET file_count=? WHERE batch_id=? AND app_id=?", (len(files), batch_id, app_id))
        return len(files)

    def begin_upload(self, batch_id: str, app_id: str, rename_mode: str = "copy", require_preview: bool = False, convert_sku_to_jpg: bool = False) -> dict[str, Any]:
        self._require_app(app_id)
        if rename_mode != "copy":
            raise APIError(400, "普通网页上传仅支持重命名服务副本")
        if require_preview:
            return self.uploads.begin(batch_id, app_id, convert_sku_to_jpg=convert_sku_to_jpg)
        with self._transaction() as connection:
            if self.uploads.pending(batch_id, app_id):
                raise APIError(409, '该平台有待确认材料，请先完成或取消预览')
            batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise APIError(404, "批次不存在")
            if batch["status"] != "draft":
                raise APIError(409, "只有草稿批次可以上传材料")
            staging = self.drafts_dir / batch_id / app_id
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)
            connection.execute("DELETE FROM draft_files WHERE batch_id = ? AND app_id = ?", (batch_id, app_id))
            connection.execute(
                "UPDATE batch_apps SET uploaded = 0, upload_started = 1, root_name = '', file_count = 0, status = 'uploading' WHERE batch_id = ? AND app_id = ?",
                (batch_id, app_id),
            )
            self._log(connection, f"開始上傳 {app_id} 材料", scope=batch_id)
        return {"batchId": batch_id, "appId": app_id, "uploadStarted": True}

    def delete_materials(self, batch_id: str, app_id: str) -> dict[str, Any]:
        self._check_id(batch_id)
        self._require_app(app_id)
        with self._transaction() as connection:
            if self.uploads.pending(batch_id, app_id):
                raise APIError(409, '请先完成或取消材料预览')
            batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise APIError(404, "批次不存在")
            if batch["status"] != "draft":
                raise APIError(409, "只能删除草稿材料；已提交批次的材料快照保留")
            staging = self.drafts_dir / batch_id / app_id
            if staging.exists():
                if not staging.resolve().is_relative_to(self.drafts_dir.resolve()):
                    raise APIError(409, "材料目录不在草稿目录内")
                shutil.rmtree(staging)
            connection.execute("DELETE FROM draft_files WHERE batch_id = ? AND app_id = ?", (batch_id, app_id))
            connection.execute(
                "UPDATE batch_apps SET uploaded = 0, upload_started = 0, root_name = '', material_path = '', file_count = 0, status = 'not_uploaded', validation_json = '{}', result_json = '{}' WHERE batch_id = ? AND app_id = ?",
                (batch_id, app_id),
            )
            self._log(connection, f"已删除 {app_id} 草稿材料", scope=batch_id)
        return {"batchId": batch_id, "appId": app_id, "deleted": True}

    def upload_stream(self, batch_id: str, app_id: str, relative_path: str, length: int, stream: BinaryIO, upload_id: str = "") -> dict[str, Any]:
        self._require_app(app_id)
        if length < 0 or length > MAX_UPLOAD_BYTES:
            raise APIError(413, "单个文件不得超过 2 GiB")
        if upload_id:
            return self.uploads.write(batch_id, app_id, upload_id, relative_path, length, stream)
        parts = self._safe_relative_path(relative_path)
        rel = "/".join(parts)
        with self._lock:
            if self.stop_event.is_set():
                raise APIError(503, "服务正在关闭")
            connection = self._connect()
            try:
                batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
                app = connection.execute("SELECT upload_started FROM batch_apps WHERE batch_id = ? AND app_id = ?", (batch_id, app_id)).fetchone()
                if not batch:
                    raise APIError(404, "批次不存在")
                if batch["status"] != "draft" or not app or not app["upload_started"]:
                    raise APIError(409, "请先开始该应用的文件夹上传")
                if connection.execute("SELECT 1 FROM draft_files WHERE batch_id = ? AND app_id = ? AND relative_path = ?", (batch_id, app_id, rel)).fetchone():
                    raise APIError(409, f"重复文件路径：{rel}")
                if self.ignored_material_file(parts[-1]):
                    return self.discard_upload(rel, length, stream)
                target_dir = self.drafts_dir.joinpath(batch_id, app_id, *parts[:-1])
                target_dir.mkdir(parents=True, exist_ok=True)
                target = target_dir / parts[-1]
                temporary = target.with_name(target.name + ".upload-" + uuid.uuid4().hex + ".part")
                digest = hashlib.sha256()
                remaining = length
                try:
                    with temporary.open("xb") as output:
                        while remaining:
                            if self.stop_event.is_set():
                                raise APIError(503, "服务正在关闭，上传已中止，请重新上传")
                            chunk = stream.read(min(READ_CHUNK_BYTES, remaining))
                            if self.stop_event.is_set():
                                raise APIError(503, "服务正在关闭，上传已中止，请重新上传")
                            if not chunk:
                                raise APIError(400, "上传连接提前结束")
                            output.write(chunk)
                            digest.update(chunk)
                            remaining -= len(chunk)
                    if self.stop_event.is_set():
                        raise APIError(503, "服务正在关闭，上传已中止，请重新上传")
                    os.replace(temporary, target)
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "INSERT INTO draft_files (batch_id, app_id, relative_path, bytes, sha256) VALUES (?, ?, ?, ?, ?)",
                        (batch_id, app_id, rel, length, digest.hexdigest()),
                    )
                    first = parts[0] if len(parts) > 1 else ""
                    connection.execute(
                        "UPDATE batch_apps SET root_name = CASE WHEN root_name = '' THEN ? ELSE root_name END, file_count = file_count + 1 WHERE batch_id = ? AND app_id = ?",
                        (first, batch_id, app_id),
                    )
                    connection.commit()
                except Exception:
                    connection.rollback()
                    temporary.unlink(missing_ok=True)
                    target.unlink(missing_ok=True)
                    raise
            finally:
                connection.close()
        return {"relativePath": rel, "bytes": length, "sha256": digest.hexdigest()}

    def finish_upload(self, batch_id: str, app_id: str, upload_id: str = "") -> dict[str, Any]:
        self._require_app(app_id)
        if upload_id:
            return self.uploads.preview(batch_id, app_id, upload_id)
        with self._lock:
            if self.uploads.pending(batch_id, app_id):
                raise APIError(409, '请通过预览确认本次上传')
        staging = self.drafts_dir / batch_id / app_id
        try:
            listing_roots = self._listing_roots_for_rename(staging)
            actions = []
            errors = []
            for listing_root in listing_roots:
                _, root_actions, root_errors = image_renamer.preview_root(listing_root, app_id=app_id)
                actions.extend(root_actions)
                errors.extend(root_errors)
            if errors:
                raise APIError(422, "图片重命名预览失败，草稿副本未处理", errors)
            image_renamer.apply_actions(actions)
        except Exception as error:
            with self._transaction() as connection:
                connection.execute(
                    "UPDATE batch_apps SET upload_started = 0, uploaded = 0, status = 'not_uploaded' WHERE batch_id = ? AND app_id = ?",
                    (batch_id, app_id),
                )
                self._log(connection, f"{app_id} 图片重命名失败：{error}", scope=batch_id, level="error")
            if isinstance(error, APIError):
                raise
            raise APIError(422, f"图片重命名失败，草稿副本未处理：{error}") from error

        self.remove_material_caches(staging)
        files = self._index_draft_tree(staging)
        if not files:
            raise APIError(400, "重命名后没有可上传的文件")
        with self._transaction() as connection:
            batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
            app = connection.execute("SELECT upload_started FROM batch_apps WHERE batch_id = ? AND app_id = ?", (batch_id, app_id)).fetchone()
            if not batch:
                raise APIError(404, "批次不存在")
            if batch["status"] != "draft" or not app or not app["upload_started"]:
                raise APIError(409, "上传状态无效")
            connection.execute("DELETE FROM draft_files WHERE batch_id = ? AND app_id = ?", (batch_id, app_id))
            connection.executemany(
                "INSERT INTO draft_files (batch_id, app_id, relative_path, bytes, sha256) VALUES (?, ?, ?, ?, ?)",
                [(batch_id, app_id, relative, size, digest) for relative, size, digest in files],
            )
            count = len(files)
            connection.execute(
                "UPDATE batch_apps SET uploaded = 1, upload_started = 0, file_count = ?, status = 'not_uploaded' WHERE batch_id = ? AND app_id = ?",
                (count, batch_id, app_id),
            )
            converted = sum(action.convert_to_jpg for action in actions)
            self._log(connection, f"{app_id} 材料上传并重命名完成，共 {count} 个文件", scope=batch_id,
                      data={"renamed": len(actions), "convertedToJpg": converted})
        return {"appId": app_id, "fileCount": count, "uploaded": True,
                "renamed": len(actions), "convertedToJpg": sum(action.convert_to_jpg for action in actions)}

    @staticmethod
    def _listing_roots_for_rename(staging: Path) -> list[Path]:
        validation = Scheduler.validate_package(staging, {})
        relative = validation.get("listingRelative")
        if relative and relative != ".":
            root = (staging / PurePosixPath(relative)).resolve()
            if root.is_relative_to(staging.resolve()) and root.is_dir():
                return [root]
        styles = []
        for product in (staging, *(path for path in staging.rglob("*") if path.is_dir() and not path.is_symlink())):
            if image_renamer.looks_like_style_dir(product):
                styles.append(product)
        roots = sorted({product.parent.resolve() for product in styles}, key=lambda path: path.as_posix().casefold())
        if not roots:
            raise APIError(422, "没有找到包含页面展示主图、1比1主图、详情图或SKU图的款号目录")
        return roots

    @staticmethod
    def _index_draft_tree(root: Path) -> list[tuple[str, int, str]]:
        files = []
        for path in root.rglob("*"):
            if path.is_symlink() or not path.is_file() or Scheduler.ignored_material_file(path.name):
                continue
            relative = "/".join(Scheduler._safe_relative_path(path.relative_to(root).as_posix()))
            digest = hashlib.sha256()
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(READ_CHUNK_BYTES), b""):
                    digest.update(chunk)
            files.append((relative, path.stat().st_size, digest.hexdigest()))
        return files

    def start_source_picker(self, batch_id: str, app_id: str, convert_sku_to_jpg: bool = False) -> dict[str, Any]:
        self._check_id(batch_id)
        self._require_app(app_id)
        with self._connection() as connection:
            batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise APIError(404, "批次不存在")
            if batch["status"] != "draft":
                raise APIError(409, "只有草稿批次可以上传材料")
        request_id = uuid.uuid4().hex
        self._source_picker_requests[request_id] = {"status": "choosing", "createdAt": time.monotonic()}
        threading.Thread(target=self._finish_source_picker, args=(request_id, batch_id, app_id, convert_sku_to_jpg),
                         daemon=True, name="source-folder-picker").start()
        return {"requestId": request_id, "status": "choosing"}

    def _finish_source_picker(self, request_id: str, batch_id: str, app_id: str, convert_sku_to_jpg: bool = False) -> None:
        try:
            source_root = choose_local_directory()
            if source_root is None:
                self._source_picker_requests[request_id] = {"status": "cancelled", "createdAt": time.monotonic()}
                return
            preview = self.preview_source_upload(batch_id, app_id, source_root, convert_sku_to_jpg)
            self._source_picker_requests[request_id] = {"status": "ready", **preview, "createdAt": time.monotonic()}
        except Exception as error:
            self._source_picker_requests[request_id] = {
                "status": "error", "error": str(error), "createdAt": time.monotonic(),
            }

    def source_picker_status(self, request_id: str) -> dict[str, Any]:
        request = self._source_picker_requests.get(request_id)
        if not request:
            raise APIError(404, "源目录选择请求不存在或已过期")
        if time.monotonic() - request["createdAt"] > 900:
            self._source_picker_requests.pop(request_id, None)
            raise APIError(410, "源目录选择请求已过期")
        return {key: value for key, value in request.items() if key not in ("createdAt", "sourceRoot", "actions")}

    def preview_source_upload(self, batch_id: str, app_id: str, source_root: Path, convert_sku_to_jpg: bool = False) -> dict[str, Any]:
        return self.uploads.source_preview(batch_id, app_id, source_root, convert_sku_to_jpg)

    def cancel_source_preview(self, preview_id: str) -> dict[str, Any]:
        return self.uploads.cancel_preview(preview_id)

    def confirm_source_upload(self, batch_id: str, app_id: str, preview_id: str) -> dict[str, Any]:
        with self._lock:
            upload_id, session = self.uploads.find_preview(preview_id)
            if session['mode'] != 'source':
                raise APIError(409, '预览方式不匹配')
            return self.uploads.confirm(batch_id, app_id, upload_id, preview_id)

    def submit_batch(self, batch_id: str) -> dict[str, Any]:
        self._check_id(batch_id)
        with self._lock:
            if self.uploads.pending(batch_id):
                raise APIError(409, '仍有材料待预览确认，请先确认或取消')
            connection = self._connect()
            moved: list[tuple[Path, Path]] = []
            try:
                connection.execute("BEGIN IMMEDIATE")
                batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
                if not batch:
                    raise APIError(404, "批次不存在")
                if batch["status"] != "draft":
                    raise APIError(409, "只有草稿批次可以提交")
                app_rows = connection.execute("SELECT * FROM batch_apps WHERE batch_id = ? ORDER BY app_id", (batch_id,)).fetchall()
                uploaded = [row for row in app_rows if row["uploaded"]]
                if not uploaded:
                    raise APIError(400, "至少上传一个应用材料文件夹后才能提交")
                if any(row["upload_started"] for row in app_rows):
                    raise APIError(409, "仍有应用文件夹正在上传")
                self._require_publish_options(connection, batch_id)

                settings = connection.execute("SELECT component_rules FROM settings WHERE id = 1").fetchone()
                rules = json_load(settings["component_rules"], DEFAULT_RULES)
                validation_results: dict[str, Any] = {}
                prepared: list[tuple[sqlite3.Row, Path, Path, dict[str, Any]]] = []
                for row in uploaded:
                    staging = self.drafts_dir / batch_id / row["app_id"]
                    self.remove_material_caches(staging)
                    raw_files = [p for p in staging.rglob("*") if p.is_file() and not Scheduler.ignored_material_file(p.name)]
                    if not raw_files:
                        validation_results[row["app_id"]] = {"ok": False, "errors": ["上传目录中没有有效文件"]}
                        continue
                    first_parts = {PurePosixPath(p.relative_to(staging).as_posix()).parts[0] for p in raw_files}
                    single_root = next(iter(first_parts)) if len(first_parts) == 1 else None
                    normalized_root = staging / single_root if single_root and (staging / single_root).is_dir() else staging
                    app_rules = rules.get(row["app_id"], DEFAULT_RULES[row["app_id"]])
                    validation = self.validate_package(normalized_root, app_rules, row["app_id"])
                    # A category uploaded directly must keep its original directory name.
                    if validation["ok"] and validation["listingRelative"] == "." and normalized_root != staging:
                        normalized_root = staging
                        validation = self.validate_package(normalized_root, app_rules, row["app_id"])
                    validation_results[row["app_id"]] = validation
                    if validation["ok"]:
                        destination = self.batches_dir / batch_id / row["app_id"]
                        prepared.append((row, normalized_root, destination, validation))

                failures = {app_id: result["errors"] for app_id, result in validation_results.items() if not result["ok"]}
                if failures:
                    raise APIError(422, "材料校验未通过，请按缺失项补齐后重新上传", failures)

                for row, source, destination, validation in prepared:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        raise APIError(409, "批次材料目录已存在")
                    os.replace(source, destination)
                    moved.append((source, destination))
                    for temp_file in destination.rglob("~$*"):
                        temp_file.unlink(missing_ok=True)
                    self.refresh_material_index(connection, batch_id, row["app_id"], destination)
                    root_name = row["root_name"] or ""
                    connection.execute(
                        "UPDATE batch_apps SET material_path = ?, root_name = ?, validation_json = ?, status = 'pending' WHERE batch_id = ? AND app_id = ?",
                        (str(destination.resolve()), root_name, json_dump(validation), batch_id, row["app_id"]),
                    )
                connection.execute("UPDATE batches SET status = 'submitted', submitted_at = ?, message = '' WHERE id = ?", (timestamp(), batch_id))
                self._log(connection, f"批次 {batch_id} 已提交并冻结", scope=batch_id, data={"apps": [row["app_id"] for row, *_ in prepared]})
                connection.commit()
            except Exception:
                connection.rollback()
                for source, destination in reversed(moved):
                    if destination.exists() and not source.exists():
                        source.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(destination, source)
                raise
            finally:
                connection.close()
        shutil.rmtree(self.drafts_dir / batch_id, ignore_errors=True)
        return {"batchId": batch_id, "status": "submitted", "apps": validation_results}

    @staticmethod
    def validate_package(root: Path, rules: dict[str, bool], app_id: str = "") -> dict[str, Any]:
        if not root.exists() or not root.is_dir():
            return {"ok": False, "errors": ["应用材料目录不存在"], "products": []}
        files = [p for p in root.rglob("*") if p.is_file() and not Scheduler.ignored_material_file(p.name)]
        # Shared pricing is category material, not a product marker.
        product_files = {"标题.txt"}
        product_dirs = {c["name"].casefold() for c in COMPONENTS if c["scope"] == "product" and c["kind"] == "directory"}
        candidates: list[Path] = []
        for folder in [root, *(p for p in root.rglob("*") if p.is_dir())]:
            children = list(folder.iterdir())
            if any((p.is_file() and p.name.casefold() in product_files) or
                   (p.is_dir() and p.name.casefold() in product_dirs) for p in children):
                candidates.append(folder)
        if not candidates:
            return {"ok": False, "errors": ["未找到包含标题或图片目录的款号目录"], "products": []}

        errors: list[str] = []
        products = [folder.relative_to(root).as_posix() for folder in sorted(candidates)]
        categories = {PurePosixPath(product).parent.as_posix() for product in products}
        listing_relative = next(iter(categories)) if len(categories) == 1 else None
        if "." in products or listing_relative is None:
            errors.append("请上传一个类目目录或仅包含一个类目的应用目录，目录内应直接包含款号文件夹")
        for component in COMPONENTS:
            if not rules.get(component["id"], DEFAULT_RULES[APP_IDS[0]][component["id"]]):
                continue
            if component["scope"] == "listing":
                folders = [root / listing_relative] if listing_relative is not None and "." not in products else []
                # Taobao accepts either one shared table or a table in every style.
                if component["id"] == "pricing" and app_id == "p2" and folders:
                    shared = any(p.is_file() and p.name.casefold() == component["name"].casefold()
                                 for p in folders[0].iterdir())
                    if not shared:
                        folders = candidates
            else:
                folders = candidates
            for folder in folders:
                relative = folder.relative_to(root).as_posix()
                children = {p.name.casefold(): p for p in folder.iterdir()}
                target = children.get(component["name"].casefold())
                if component["kind"] == "file":
                    if not target or not target.is_file():
                        errors.append(f"{relative}: 缺少必需文件 {component['name']}")
                elif not target or not target.is_dir() or not any(
                    p.is_file() and not Scheduler.ignored_material_file(p.name) for p in target.rglob("*")
                ):
                    errors.append(f"{relative}: 缺少非空必需目录 {component['name']}/")
        return {"ok": not errors, "errors": errors, "products": products, "productCount": len(products), "fileCount": len(files), "listingRelative": listing_relative}

    def maybe_schedule(self, at: datetime | None = None) -> dict[str, Any] | None:
        at = at or now_local()
        today = at.astimezone(TIMEZONE).date().isoformat()
        settings = self.settings()
        if not settings["scheduleEnabled"]:
            return None
        scheduled_hour, scheduled_minute = (int(part) for part in settings["scheduleTime"].split(":"))
        if (at.astimezone(TIMEZONE).hour, at.astimezone(TIMEZONE).minute) < (scheduled_hour, scheduled_minute):
            return None
        with self._transaction() as connection:
            if not connection.execute("SELECT schedule_enabled FROM settings WHERE id=1").fetchone()[0]:
                return None
            exists = connection.execute("SELECT 1 FROM night_runs WHERE run_date = ?", (today,)).fetchone()
            if exists:
                return {"runDate": today, "alreadyScheduled": True}
            candidates = connection.execute("SELECT id FROM batches WHERE status = 'submitted' ORDER BY submitted_at, id").fetchall()
            mode = settings["queueMode"]
            chosen = list(candidates)
            if mode == "latest" and chosen:
                newest = chosen[-1]
                for old in chosen[:-1]:
                    connection.execute("UPDATE batches SET status = 'superseded', message = '被更新的批次取代；可手动重新排队' WHERE id = ?", (old["id"],))
                    self._log(connection, f"批次 {old['id']} 未运行，已由较新批次替代", scope=old["id"], level="warning")
                chosen = [newest]
            if not chosen:
                connection.execute("INSERT INTO night_runs (run_date, status, queue_mode, created_at, message) VALUES (?, 'empty', ?, ?, '无已提交批次')", (today, mode, timestamp()))
                self._log(connection, f"{today} 定时调度：没有可运行批次，未触发影刀", scope="scheduler", level="warning")
                return {"runDate": today, "status": "empty", "batchCount": 0}
            connection.execute("INSERT INTO night_runs (run_date, status, queue_mode, created_at) VALUES (?, 'queued', ?, ?)", (today, mode, timestamp()))
            for index, row in enumerate(chosen, 1):
                connection.execute("INSERT INTO night_queue (run_date, position, batch_id, status) VALUES (?, ?, ?, 'queued')", (today, index, row["id"]))
                connection.execute("UPDATE batches SET status = 'queued' WHERE id = ?", (row["id"],))
            self._log(connection, f"{today} 定时调度已建立队列，共 {len(chosen)} 个批次（{mode}）", scope="scheduler", data={"batches": [row["id"] for row in chosen]})
        self.advance_queue()
        return {"runDate": today, "status": "queued", "batchCount": len(chosen)}

    def advance_queue(self, at: datetime | None = None) -> None:
        at = at or now_local()
        with self._lock:
            with self._connection() as connection:
                active = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()["active_run_id"]
                if active:
                    run = connection.execute("SELECT status FROM runs WHERE id = ?", (active,)).fetchone()
                    if run and run["status"] in ("waiting_claim", "running", "timeout_waiting_exit"):
                        return
            while True:
                with self._transaction() as connection:
                    active = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()["active_run_id"]
                    if active:
                        return
                    item = connection.execute(
                        "SELECT q.run_date, q.batch_id, q.status FROM night_queue q WHERE q.status IN ('queued', 'running') ORDER BY q.run_date, q.position LIMIT 1"
                    ).fetchone()
                    if not item:
                        return
                    batch_id = item["batch_id"]
                    connection.execute("UPDATE night_queue SET status = 'running' WHERE run_date = ? AND batch_id = ?", (item["run_date"], batch_id))
                    connection.execute("UPDATE night_runs SET status = 'running' WHERE run_date = ? AND status = 'queued'", (item["run_date"],))
                    connection.execute("UPDATE batches SET status = 'running', started_at = COALESCE(started_at, ?) WHERE id = ?", (timestamp(), batch_id))
                    app_rows = connection.execute("SELECT * FROM batch_apps WHERE batch_id = ? ORDER BY app_id", (batch_id,)).fetchall()
                    pending = [row for row in app_rows if row["status"] in ("pending", "not_uploaded")]
                    next_app = None
                    for row in pending:
                        if not row["uploaded"]:
                            connection.execute("UPDATE batch_apps SET status = 'skipped', result_json = ? WHERE batch_id = ? AND app_id = ?", (json_dump({"status": "skipped", "reason": "no_material"}), batch_id, row["app_id"]))
                            self._log(connection, f"{row['app_id']} 无材料，跳过", scope=batch_id)
                            continue
                        next_app = row
                        break
                    if next_app:
                        due = connection.execute("SELECT next_dispatch_at FROM service_state WHERE id = 1").fetchone()[0]
                        if due and at < datetime.fromisoformat(due):
                            return
                        run_id = "run-" + uuid.uuid4().hex[:16]
                        token = uuid.uuid4().hex + uuid.uuid4().hex
                        trigger_name = f"{now_local().strftime('%Y%m%dT%H%M%S')}_{batch_id}_{next_app['app_id']}_{uuid.uuid4().hex[:8]}.signal"
                        signal_dir = Path(self.settings()["triggerDirectories"][next_app["app_id"]])
                        signal_path = signal_dir / trigger_name
                        try:
                            self._publish_signal(signal_path, self.stop_event, self._signal_lock)
                            connection.execute(
                                "INSERT INTO runs (id, batch_id, app_id, run_token, trigger_file, status, created_at) VALUES (?, ?, ?, ?, ?, 'waiting_claim', ?)",
                                (run_id, batch_id, next_app["app_id"], token, trigger_name, timestamp()),
                            )
                            connection.execute("UPDATE batch_apps SET status = 'waiting' WHERE batch_id = ? AND app_id = ?", (batch_id, next_app["app_id"]))
                            connection.execute("UPDATE service_state SET active_run_id = ?, next_dispatch_at = NULL WHERE id = 1", (run_id,))
                            self._log(connection, f"已通过重命名发布 {next_app['app_id']} 文件触发信号", scope=batch_id, data={"runId": run_id, "signal": str(signal_path)})
                        except Exception:
                            signal_path.unlink(missing_ok=True)
                            raise
                        return
                    unfinished = connection.execute("SELECT COUNT(*) AS n FROM batch_apps WHERE batch_id = ? AND status NOT IN ('success', 'partial_failed', 'skipped', 'timeout')", (batch_id,)).fetchone()["n"]
                    if unfinished:
                        return
                    failures = connection.execute("SELECT COUNT(*) AS n FROM batch_apps WHERE batch_id = ? AND status IN ('partial_failed', 'timeout')", (batch_id,)).fetchone()["n"]
                    final_status = "partial_failed" if failures else "completed"
                    connection.execute("UPDATE batches SET status = ?, completed_at = ?, message = ? WHERE id = ?", (final_status, timestamp(), "存在失败应用" if failures else "全部应用已处理", batch_id))
                    connection.execute("UPDATE night_queue SET status = 'completed' WHERE run_date = ? AND batch_id = ?", (item["run_date"], batch_id))
                    connection.execute("UPDATE night_runs SET status = CASE WHEN EXISTS (SELECT 1 FROM night_queue WHERE run_date = ? AND status = 'queued') THEN 'running' ELSE ? END WHERE run_date = ?", (item["run_date"], final_status, item["run_date"]))
                    self._log(connection, f"批次 {batch_id} 已结束：{final_status}", scope=batch_id)

    def claim(self, app_id: str, trigger_file: str = "") -> dict[str, Any]:
        self._require_app(app_id)
        with self._transaction() as connection:
            active_id = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()["active_run_id"]
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (active_id,)).fetchone() if active_id else None
            if not run or run["status"] != "waiting_claim" or run["app_id"] != app_id:
                return {"action": "skip", "reason": "duplicate_or_not_expected"}
            if trigger_file and self._basename(trigger_file) != run["trigger_file"]:
                return {"action": "skip", "reason": "trigger_file_mismatch"}
            app = connection.execute("SELECT material_path, validation_json, publish_options FROM batch_apps WHERE batch_id = ? AND app_id = ?", (run["batch_id"], app_id)).fetchone()
            publish_options = self.validate_publish_options(json_load(app["publish_options"], {}), app_id) if app_id in ("p1", "p2") else None
            validation = json_load(app["validation_json"], {})
            listing_relative = validation.get("listingRelative")
            if listing_relative is None:
                # Old snapshots with an intact category folder can still be claimed.
                products = validation.get("products", [])
                categories = {PurePosixPath(product).parent.as_posix() for product in products}
                if products and "." not in products and len(categories) == 1:
                    listing_relative = next(iter(categories))
            if not listing_relative or listing_relative == ".":
                raise APIError(409, "该旧批次缺少明确的类目目录，请重新上传并提交批次")
            material_root = Path(app["material_path"]).resolve()
            listing_root = (material_root / listing_relative).resolve()
            if not listing_root.is_relative_to(material_root) or not listing_root.is_dir():
                raise APIError(409, "本批次上架类目目录不存在，请检查批次材料")
            removed = self.remove_material_caches(material_root)
            # Also repair stale cache records left by older uploads or interrupted cleanup.
            cached_rows = connection.execute("SELECT relative_path FROM draft_files WHERE batch_id=? AND app_id=?", (run["batch_id"], app_id)).fetchall()
            if removed or any(Path(row["relative_path"]).name.casefold() in SYSTEM_CACHE_NAMES for row in cached_rows):
                count = self.refresh_material_index(connection, run["batch_id"], app_id, material_root)
                validation["fileCount"] = count
                connection.execute("UPDATE batch_apps SET validation_json=? WHERE batch_id=? AND app_id=?", (json_dump(validation), run["batch_id"], app_id))
                self._log(connection, f"{app_id} 已排除系统缓存并更新材料清单", scope=run["batch_id"], data={"removedFiles": removed})
            link_info = self.links.claim_info(connection, run["batch_id"], run["id"])
            claimed_at = timestamp()
            connection.execute("UPDATE runs SET status = 'running', claimed_at = ?, last_heartbeat_at = ? WHERE id = ?", (claimed_at, claimed_at, run["id"]))
            connection.execute("UPDATE batch_apps SET status = 'running' WHERE batch_id = ? AND app_id = ?", (run["batch_id"], app_id))
            self._log(connection, f"{app_id} 已领取任务", scope=run["batch_id"], data={"runId": run["id"]})
            return {
                "action": "run",
                **link_info,
                "batchId": run["batch_id"],
                "runId": run["id"],
                "attempt": run["attempt"],
                "materialRoot": app["material_path"],
                "appId": app_id,
                "listingRoot": str(listing_root),
                "runToken": run["run_token"],
                **({"publishOptions": publish_options} if app_id in ("p1", "p2") else {}),
            }

    def heartbeat(self, run_id: str, token: str, context: dict[str, Any]) -> dict[str, Any]:
        with self._transaction() as connection:
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not run or not self._token_matches(run, token):
                raise APIError(404, "运行任务不存在或令牌无效")
            if run["status"] in ("success", "partial_failed", "skipped", "timeout", "cancelled"):
                return {"accepted": True, "duplicate": True, "status": run["status"]}
            if run["status"] not in ("running", "timeout_waiting_exit"):
                raise APIError(409, "任务尚未领取")
            clean_context = {key: value for key, value in context.items() if key in ("stage", "product", "message") and isinstance(value, (str, int, float, bool, type(None)))}
            connection.execute("UPDATE runs SET status = 'running', last_heartbeat_at = ?, heartbeat_json = ? WHERE id = ?", (timestamp(), json_dump(clean_context), run_id))
            connection.execute("UPDATE batch_apps SET status = 'running' WHERE batch_id = ? AND app_id = ?", (run["batch_id"], run["app_id"]))
            self._log(connection, f"{run['app_id']} 心跳", scope=run["batch_id"], data=clean_context)
        return {"accepted": True, "status": "running"}

    def report_error(self, run_id: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            raise APIError(400, "message 必须是非空异常文本")
        error_message = message.strip()[:4000]
        stage = payload.get("stage", "")
        product = payload.get("product", "")
        if not isinstance(stage, str) or not isinstance(product, str):
            raise APIError(400, "stage 和 product 必须是字符串")
        context = {"runId": run_id, "appId": "", "stage": stage[:200], "product": product[:200], "message": error_message}
        with self._transaction() as connection:
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not run or not self._token_matches(run, token):
                raise APIError(404, "运行任务不存在或令牌无效")
            if run["status"] in ("success", "partial_failed", "skipped", "timeout", "cancelled"):
                return {"accepted": True, "duplicate": True, "status": run["status"]}
            if run["status"] not in ("running", "timeout_waiting_exit"):
                raise APIError(409, "任务尚未领取")
            context["appId"] = run["app_id"]
            self._log(connection, f"{run['app_id']} 流程异常：{error_message}", scope=run["batch_id"], level="error", data=context)
        return {"accepted": True, "runId": run_id, "status": run["status"]}

    def report_result(self, run_id: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        status = payload.get("status")
        if status not in ("success", "partial_failed", "skipped"):
            raise APIError(400, "status 只能是 success、partial_failed 或 skipped")
        product_fields = ("processedProducts", "failedProducts", "unprocessedProducts")
        result = {field: payload.get(field, []) for field in product_fields}
        if any(not isinstance(result[field], list) or any(not isinstance(item, str) for item in result[field]) for field in product_fields):
            raise APIError(400, "款号列表必须为字符串数组")
        result.update({"status": status, "message": str(payload.get("message", ""))[:1000]})
        with self._transaction() as connection:
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not run or not self._token_matches(run, token):
                raise APIError(404, "运行任务不存在或令牌无效")
            if run["status"] in ("success", "partial_failed", "skipped", "timeout", "cancelled"):
                return {"accepted": True, "duplicate": True, "status": run["status"]}
            if run["status"] not in ("running", "timeout_waiting_exit"):
                raise APIError(409, "任务尚未领取")
            self.links.finish_run(connection, run, result)
            status = result["status"]
            connection.execute("UPDATE runs SET status = ?, result_json = ?, finished_at = ? WHERE id = ?", (status, json_dump(result), timestamp(), run_id))
            connection.execute("UPDATE batch_apps SET status = ?, result_json = ? WHERE batch_id = ? AND app_id = ?", (status, json_dump(result), run["batch_id"], run["app_id"]))
            connection.execute("UPDATE service_state SET active_run_id = NULL WHERE id = 1 AND active_run_id = ?", (run_id,))
            due = (now_local() + timedelta(seconds=HANDOFF_DELAY_SECONDS)).isoformat()
            connection.execute("UPDATE service_state SET next_dispatch_at = ? WHERE id = 1", (due,))
            self._log(connection, f"{run['app_id']} 回报结果：{status}", scope=run["batch_id"], level="warning" if status == "partial_failed" else "info", data=result)
            self._log(connection, f"回报已接收，等待 {HANDOFF_DELAY_SECONDS} 秒后再触发下一应用", scope=run["batch_id"], data={"nextDispatchAt": due})
        return {"accepted": True, "status": status}

    def tick(self, at: datetime | None = None) -> None:
        at = at or now_local()
        self.maybe_schedule(at)
        self.cloud_imports.kick()
        self._check_timeout(at)
        self._retry_waiting_signal(at)
        self.advance_queue(at)

    def cancel_run(self, run_id: str | None = None) -> dict[str, Any]:
        with self._transaction() as connection:
            active_id = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()[0]
            queue = connection.execute("SELECT run_date, batch_id FROM night_queue WHERE status = 'running' ORDER BY run_date DESC, position LIMIT 1").fetchone()
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (active_id,)).fetchone() if active_id else None
            if active_id and (not run or run["status"] not in ("waiting_claim", "running", "timeout_waiting_exit")):
                raise APIError(409, "该任务已结束，请刷新页面")
            if not run and queue:
                run = connection.execute("SELECT * FROM runs WHERE batch_id = ? ORDER BY created_at DESC LIMIT 1", (queue["batch_id"],)).fetchone()
            if not queue or (run_id and (not run or run["id"] != run_id)):
                raise APIError(409, "当前没有可取消的调度任务，请刷新页面")
            batch_id = run["batch_id"] if run else queue["batch_id"]
            run_date = queue["run_date"]
            result = {"status": "cancelled", "reason": "用户取消当前批次"}
            if active_id:
                self.links.finish_run(connection, run, {})
                connection.execute("UPDATE runs SET status = 'cancelled', result_json = ?, finished_at = ? WHERE id = ?",
                                   (json_dump(result), timestamp(), active_id))
                connection.execute("UPDATE batch_apps SET status = 'cancelled', result_json = ? WHERE batch_id = ? AND app_id = ?",
                                   (json_dump(result), batch_id, run["app_id"]))
            connection.execute("UPDATE batch_apps SET status = 'cancelled', result_json = ? WHERE batch_id = ? AND status IN ('pending', 'waiting')",
                               (json_dump(result), batch_id))
            queue_rows = connection.execute("SELECT batch_id, status FROM night_queue WHERE run_date = ? AND status IN ('queued', 'running')", (run_date,)).fetchall()
            for row in queue_rows:
                if row["status"] == "queued":
                    connection.execute("UPDATE batches SET status = 'submitted', message = '已取消本轮调度，批次保留待下次调度' WHERE id = ? AND status = 'queued'", (row["batch_id"],))
                elif row["batch_id"] == batch_id:
                    connection.execute("UPDATE batches SET status = 'cancelled', completed_at = ?, message = '用户取消当前批次' WHERE id = ?",
                                       (timestamp(), row["batch_id"]))
            connection.execute("UPDATE night_queue SET status = 'cancelled' WHERE run_date = ? AND status IN ('queued', 'running')", (run_date,))
            connection.execute("UPDATE night_runs SET status = 'cancelled', message = '用户取消本轮调度' WHERE run_date = ?", (run_date,))
            connection.execute("UPDATE service_state SET active_run_id = NULL, next_dispatch_at = NULL WHERE id = 1")
            self._log(connection, "用户取消当前批次及本轮剩余队列", scope=batch_id, level="warning",
                       data={"runId": active_id, "runDate": run_date})

        if active_id:
            trigger_dir = Path(self.settings()["triggerDirectories"][run["app_id"]])
            (trigger_dir / run["trigger_file"]).unlink(missing_ok=True)
        return {"accepted": True, "status": "cancelled", "batchId": batch_id, "runId": active_id}

    def _retry_waiting_signal(self, at: datetime, force: bool = False) -> None:
        with self._transaction() as connection:
            run = connection.execute("SELECT r.* FROM runs r JOIN service_state s ON s.active_run_id = r.id WHERE s.id = 1").fetchone()
            if not run or run["status"] != "waiting_claim" or run["signal_retries"] >= MAX_SIGNAL_RETRIES:
                return
            last = datetime.fromisoformat(run["last_signal_at"] or run["created_at"])
            if not force and (at - last).total_seconds() < SIGNAL_RETRY_SECONDS:
                return
            folder = Path(self.settings()["triggerDirectories"][run["app_id"]])
            name = f"{at.strftime('%Y%m%dT%H%M%S')}_{run['batch_id']}_{run['app_id']}_{uuid.uuid4().hex[:8]}.signal"
            previous = folder / run["trigger_file"]
            if previous.exists():
                self._rename_signal(previous, folder / name)
            else:
                self._publish_signal(folder / name, self.stop_event, self._signal_lock)
            retries = run["signal_retries"] + 1
            connection.execute("UPDATE runs SET trigger_file = ?, last_signal_at = ?, signal_retries = ? WHERE id = ?", (name, at.isoformat(timespec="seconds"), retries, run["id"]))
            self._log(connection, f"{run['app_id']} 尚未领取，重发同一任务信号（{retries}/{MAX_SIGNAL_RETRIES}）", scope=run["batch_id"], data={"runId": run["id"]})
            if retries == MAX_SIGNAL_RETRIES:
                self._log(connection, f"{run['app_id']} 已达到自动重发上限；若仍未领取，请检查影刀触发器和运行状态", scope=run["batch_id"], level="warning")

    def _check_timeout(self, at: datetime) -> None:
        settings = self.settings()
        with self._connection() as connection:
            active_id = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()["active_run_id"]
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (active_id,)).fetchone() if active_id else None
        if not run:
            return
        last = run["last_heartbeat_at"] or run["created_at"]
        try:
            last_time = datetime.fromisoformat(last)
        except ValueError:
            last_time = at
        if (at - last_time).total_seconds() < HEARTBEAT_TIMEOUT_SECONDS:
            return
        transitioned = run["status"] != "timeout_waiting_exit"
        with self._transaction() as connection:
            current = connection.execute("SELECT status FROM runs WHERE id = ?", (run["id"],)).fetchone()
            if not current or current["status"] in ("success", "partial_failed", "skipped", "timeout", "cancelled"):
                return
            if transitioned:
                connection.execute("UPDATE runs SET status = 'timeout_waiting_exit' WHERE id = ?", (run["id"],))
                connection.execute("UPDATE batch_apps SET status = 'timeout_waiting_exit' WHERE batch_id = ? AND app_id = ?", (run["batch_id"], run["app_id"]))
                self._log(connection, f"{run['app_id']} 达到 {HEARTBEAT_TIMEOUT_SECONDS} 秒没有心跳；等待确认应用退出", scope=run["batch_id"], level="warning", data={"runId": run["id"]})
        process_names = settings["activeProcessNames"]
        if not process_names:
            return
        active_names = self._active_processes(process_names)
        if active_names is None or active_names:
            return
        self._finish_timeout(run["id"], "配置的影刀/浏览器进程均未运行")

    @staticmethod
    def _active_processes(names: list[str]) -> list[str] | None:
        if os.name != "nt":
            return None
        try:
            completed = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=10, check=True)
            running = set()
            for row in csv.reader(completed.stdout.splitlines()):
                if row:
                    running.add(Path(row[0]).name.lower())
            return sorted(set(names) & running)
        except (OSError, subprocess.SubprocessError, csv.Error):
            return None

    def confirm_exited(self, run_id: str) -> dict[str, Any]:
        result = self._finish_timeout(run_id, "用户确认当前应用已退出")
        if not result.get("duplicate"):
            self.advance_queue()
        return result

    def _finish_timeout(self, run_id: str, reason: str) -> dict[str, Any]:
        with self._transaction() as connection:
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not run:
                raise APIError(404, "运行任务不存在")
            if run["status"] in ("success", "partial_failed", "skipped", "timeout", "cancelled"):
                return {"accepted": True, "duplicate": True, "status": run["status"]}
            if run["status"] != "timeout_waiting_exit":
                raise APIError(409, "任务尚未进入超时待确认状态")
            result = {"status": "timeout", "reason": reason, "failedProducts": [], "unprocessedProducts": [], "processedProducts": []}
            self.links.finish_run(connection, run, result)
            connection.execute("UPDATE runs SET status = 'timeout', result_json = ?, finished_at = ? WHERE id = ?", (json_dump(result), timestamp(), run_id))
            connection.execute("UPDATE batch_apps SET status = 'timeout', result_json = ? WHERE batch_id = ? AND app_id = ?", (json_dump(result), run["batch_id"], run["app_id"]))
            connection.execute("UPDATE service_state SET active_run_id = NULL WHERE id = 1 AND active_run_id = ?", (run_id,))
            self._log(connection, f"{run['app_id']} 已标记超时并释放运行锁：{reason}", scope=run["batch_id"], level="warning")
        return {"accepted": True, "status": "timeout"}

    def test_batch(self, batch_id: str, confirmed_run_id: str = "") -> dict[str, Any]:
        self._check_id(batch_id)
        self.links.guard_retry(batch_id)
        with self._lock:
            with self._connection() as connection:
                batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
                if not batch:
                    raise APIError(404, "批次不存在")
                active_id = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()[0]
                run = connection.execute("SELECT * FROM runs WHERE id = ?", (active_id,)).fetchone() if active_id else None
                if (run and run["batch_id"] != batch_id) or connection.execute(
                    "SELECT 1 FROM night_queue WHERE status IN ('queued', 'running') AND batch_id != ?", (batch_id,)
                ).fetchone():
                    raise APIError(409, "其他批次正在运行或排队，请等待其结束后再测试")
            with self._connection() as connection:
                self._require_publish_options(connection, batch_id)
            if confirmed_run_id and (not run or confirmed_run_id != run["id"]):
                raise APIError(409, "运行任务已变化，请刷新后重新测试")
            if run and run["status"] == "waiting_claim":
                # A repeated click must not create a second run or invalidate its token.
                resent = (now_local() - datetime.fromisoformat(run["created_at"])).total_seconds() >= 10
                if resent:
                    with self._transaction() as connection:
                        folder = Path(self.settings()["triggerDirectories"][run["app_id"]])
                        name = f"{now_local().strftime('%Y%m%dT%H%M%S')}_{batch_id}_{run['app_id']}_{uuid.uuid4().hex[:8]}.signal"
                        previous = folder / run["trigger_file"]
                        if previous.exists():
                            self._rename_signal(previous, folder / name)
                        else:
                            self._publish_signal(folder / name, self.stop_event, self._signal_lock)
                        connection.execute("UPDATE runs SET trigger_file = ?, created_at = ? WHERE id = ?", (name, timestamp(), run["id"]))
                        self._log(connection, f"测试批次：重新发送 {run['app_id']} 待领取信号", scope=batch_id, data={"runId": run["id"]})
                return {"batchId": batch_id, "runId": run["id"], "reused": True, "message": "已重新发送触发信号，等待影刀领取" if resent else "任务已发出，等待影刀领取，请勿重复启动"}
            if run:
                if confirmed_run_id != run["id"]:
                    raise APIError(409, "上次任务尚未回报结束。请先停止影刀应用及其操作窗口，再确认重新测试。", {"confirmExitedRunId": run["id"]})
                names = self.settings()["activeProcessNames"]
                if names and self._active_processes(names) != []:
                    raise APIError(409, "进程检查尚未确认退出，请关闭配置的影刀/浏览器进程后再测试")
                with self._transaction() as connection:
                    connection.execute("UPDATE runs SET status = 'timeout_waiting_exit' WHERE id = ?", (run["id"],))
                self._finish_timeout(run["id"], "用户在测试批次时确认影刀已停止")
            if batch["status"] == "draft":
                self.submit_batch(batch_id)
            else:
                with self._transaction() as connection:
                    apps = connection.execute("SELECT uploaded, material_path FROM batch_apps WHERE batch_id = ?", (batch_id,)).fetchall()
                    if not any(app["uploaded"] for app in apps):
                        raise APIError(400, "批次没有可运行材料")
                    if any(app["uploaded"] and not Path(app["material_path"]).is_dir() for app in apps):
                        raise APIError(409, "批次材料目录不完整")
                    # End the old queue without dispatching its next app before the retry.
                    previous_dates = [row[0] for row in connection.execute("SELECT run_date FROM night_queue WHERE batch_id = ? AND status IN ('queued', 'running')", (batch_id,))]
                    connection.execute("UPDATE night_queue SET status = 'completed' WHERE batch_id = ? AND status IN ('queued', 'running')", (batch_id,))
                    for run_date in previous_dates:
                        connection.execute("UPDATE night_runs SET status = 'partial_failed', message = '用户停止后重新测试批次' WHERE run_date = ?", (run_date,))
                    connection.execute("UPDATE batch_apps SET status = CASE WHEN uploaded = 1 THEN 'pending' ELSE 'not_uploaded' END, result_json = '{}' WHERE batch_id = ?", (batch_id,))
            with self._transaction() as connection:
                run_date = now_local().strftime("%Y-%m-%d") + "-test-" + uuid.uuid4().hex[:12]
                connection.execute("INSERT INTO night_runs (run_date, status, queue_mode, created_at, message) VALUES (?, 'queued', 'fifo', ?, '手动测试单个批次')", (run_date, timestamp()))
                connection.execute("INSERT INTO night_queue (run_date, position, batch_id, status) VALUES (?, 0, ?, 'queued')", (run_date, batch_id))
                connection.execute("UPDATE batches SET status = 'queued', started_at = NULL, completed_at = NULL, message = '手动测试' WHERE id = ?", (batch_id,))
                self._log(connection, "手动测试批次：按拼多多、淘宝、京东、抖店顺序上架", scope=batch_id)
            self.advance_queue()
            return {"batchId": batch_id, "message": "批次测试已启动，等待影刀领取任务"}

    def requeue_batch(self, batch_id: str) -> dict[str, Any]:
        self.links.guard_retry(batch_id)
        with self._transaction() as connection:
            batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise APIError(404, "批次不存在")
            if batch["status"] not in ("superseded", "completed", "partial_failed", "cancelled"):
                raise APIError(409, "只有已结束或被替代的批次可以重新排队")
            apps = connection.execute("SELECT * FROM batch_apps WHERE batch_id = ?", (batch_id,)).fetchall()
            if not any(row["uploaded"] for row in apps):
                raise APIError(409, "批次没有可运行材料")
            if any(row["uploaded"] and not Path(row["material_path"]).is_dir() for row in apps):
                raise APIError(409, "批次材料目录不完整")
            self._require_publish_options(connection, batch_id)
            connection.execute("UPDATE batches SET status = 'submitted', submitted_at = ?, completed_at = NULL, started_at = NULL, message = '已重新排队' WHERE id = ?", (timestamp(), batch_id))
            connection.execute("UPDATE batch_apps SET status = CASE WHEN uploaded = 1 THEN 'pending' ELSE 'not_uploaded' END, result_json = '{}' WHERE batch_id = ?", (batch_id,))
            self._log(connection, f"批次 {batch_id} 已重新排队", scope=batch_id)
        return {"batchId": batch_id, "status": "submitted"}

    def delete_batch(self, batch_id: str) -> dict[str, Any]:
        self._check_id(batch_id)
        with self._transaction() as connection:
            if self.uploads.pending(batch_id):
                raise APIError(409, '请先完成或取消材料预览，再删除批次')
            batch = connection.execute("SELECT status FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise APIError(404, "批次不存在")
            if batch["status"] in ("queued", "running"):
                raise APIError(409, "运行中或待运行批次不能删除")
            connection.execute("DELETE FROM night_queue WHERE batch_id = ?", (batch_id,))
            connection.execute("DELETE FROM batches WHERE id = ?", (batch_id,))
            self._log(connection, f"批次 {batch_id} 已删除", scope="service")
        shutil.rmtree(self.drafts_dir / batch_id, ignore_errors=True)
        shutil.rmtree(self.batches_dir / batch_id, ignore_errors=True)
        return {"deleted": True, "batchId": batch_id}

    @staticmethod
    def _material_products(paths: list[str]) -> list[str]:
        products = set()
        directories = {c["name"] for c in COMPONENTS if c["scope"] == "product" and c["kind"] == "directory"}
        for path in map(PurePosixPath, paths):
            if path.name == "标题.txt":
                products.add(path.parent.as_posix())
            for parent in path.parents:
                if parent.name in directories:
                    products.add(parent.parent.as_posix())
                    break
        return sorted(products)

    def uploaded_materials(self, batch_id: str, app_id: str) -> dict[str, Any]:
        self._check_id(batch_id)
        self._require_app(app_id)
        with self._connection() as connection:
            app = connection.execute("SELECT root_name FROM batch_apps WHERE batch_id = ? AND app_id = ?", (batch_id, app_id)).fetchone()
            if not app:
                raise APIError(404, "批次不存在")
            files = connection.execute("SELECT relative_path, bytes FROM draft_files WHERE batch_id = ? AND app_id = ? ORDER BY relative_path", (batch_id, app_id)).fetchall()
        return {"rootName": app["root_name"], "files": [{"path": row["relative_path"], "bytes": row["bytes"]} for row in files]}

    def flow_errors(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM events WHERE level = 'error' ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{"createdAt": row["created_at"], "scope": row["scope"], "message": row["message"],
                 "data": json_load(row["data_json"], {})} for row in rows]

    def status(self) -> dict[str, Any]:
        with self._connection() as connection:
            batch_rows = connection.execute("SELECT * FROM batches ORDER BY created_at DESC LIMIT 30").fetchall()
            batches = []
            for batch in batch_rows:
                app_rows = connection.execute("SELECT * FROM batch_apps WHERE batch_id = ? ORDER BY app_id", (batch["id"],)).fetchall()
                app_values = []
                for row in app_rows:
                    app = next(a for a in APPS if a["id"] == row["app_id"])
                    product_files = connection.execute(
                        "SELECT relative_path FROM draft_files WHERE batch_id = ? AND app_id = ?",
                        (batch["id"], row["app_id"]),
                    ).fetchall()
                    app_values.append({
                        "appId": row["app_id"], "name": app["name"], "uploaded": bool(row["uploaded"]),
                        "uploading": bool(row["upload_started"]), "fileCount": row["file_count"], "status": row["status"],
                        "validation": json_load(row["validation_json"], {}), "result": json_load(row["result_json"], {}),
                        "rootName": row["root_name"], "productFolders": self._material_products([file["relative_path"] for file in product_files]),
                        **({"publishOptions": json_load(row["publish_options"], {})} if row["app_id"] in ("p1", "p2") else {}),
                    })
                batches.append({"id": batch["id"], "status": batch["status"], "createdAt": batch["created_at"], "submittedAt": batch["submitted_at"], "completedAt": batch["completed_at"], "message": batch["message"], "apps": app_values})
            dispatch_at = connection.execute("SELECT next_dispatch_at FROM service_state WHERE id = 1").fetchone()[0]
            active_id = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()["active_run_id"]
            active = connection.execute("SELECT * FROM runs WHERE id = ?", (active_id,)).fetchone() if active_id else None
            active_queue = connection.execute("SELECT q.run_date, q.batch_id FROM night_queue q WHERE q.status = 'running' ORDER BY q.run_date DESC, q.position LIMIT 1").fetchone()
            active_value = None
            if active:
                active_value = {
                    "runId": active["id"], "batchId": active["batch_id"], "appId": active["app_id"], "status": active["status"],
                    "createdAt": active["created_at"], "lastHeartbeatAt": active["last_heartbeat_at"],
                    "heartbeat": json_load(active["heartbeat_json"], {}), "triggerFile": active["trigger_file"],
                    "signalRetries": active["signal_retries"],
                }
            events = connection.execute("SELECT * FROM events ORDER BY id DESC LIMIT 60").fetchall()
            event_values = [{"createdAt": row["created_at"], "level": row["level"], "scope": row["scope"], "message": row["message"], "data": json_load(row["data_json"], {})} for row in events]
            night_rows = connection.execute("SELECT * FROM night_runs ORDER BY run_date DESC LIMIT 7").fetchall()
            nights = [{"runDate": row["run_date"], "status": row["status"], "queueMode": row["queue_mode"], "message": row["message"]} for row in night_rows]
        return {"service": SERVICE_NAME, "now": timestamp(), "dataDir": str(self.data_dir), "apps": APPS, "settings": self.settings(), "activeRun": active_value, "activeQueue": dict(active_queue) if active_queue else None, "nextDispatchAt": dispatch_at, "batches": batches, "nightRuns": nights, "events": event_values}

    def stop_dispatch(self) -> None:
        with self._signal_lock:
            self.stop_event.set()

    def _rename_signal(self, source: Path, target: Path) -> None:
        with self._signal_lock:
            if self.stop_event.is_set():
                raise APIError(503, "服务正在关闭，未发送触发信号")
            os.rename(source, target)

    @staticmethod
    def _publish_signal(signal_path: Path, stop_event=None, signal_lock=None) -> None:
        signal_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = signal_path.with_name("pending_" + signal_path.name)
        try:
            with temporary.open("xb") as output:
                output.write(b"RUN\n")
                output.flush()
                os.fsync(output.fileno())
            # Both names must match ShadowBot's *.signal filter. Let creation settle
            # before renaming so Windows does not coalesce away the old name.
            time.sleep(2)
            with signal_lock if signal_lock is not None else nullcontext():
                if stop_event is not None and stop_event.is_set():
                    raise APIError(503, "服务正在关闭，未发送触发信号")
                os.rename(temporary, signal_path)
        finally:
            temporary.unlink(missing_ok=True)

    def recover(self) -> None:
        with self._transaction() as connection:
            row = connection.execute("SELECT active_run_id FROM service_state WHERE id = 1").fetchone()
            active_id = row["active_run_id"]
            run = connection.execute("SELECT * FROM runs WHERE id = ?", (active_id,)).fetchone() if active_id else None
            if not run or run["status"] not in ("waiting_claim", "running", "timeout_waiting_exit"):
                connection.execute("UPDATE service_state SET active_run_id = NULL WHERE id = 1")
                active_id = None
            self._log(connection, "调度服务已启动或恢复", scope="service", data={"activeRunId": active_id})
        self._retry_waiting_signal(now_local(), force=True)
        self.tick()

    @staticmethod
    def _token_matches(run: sqlite3.Row, token: str) -> bool:
        return bool(token) and run["run_token"] == token

    @staticmethod
    def _basename(value: str) -> str:
        return value.replace("\\", "/").rsplit("/", 1)[-1]

    @staticmethod
    def _require_app(app_id: str) -> None:
        if app_id not in APP_IDS:
            raise APIError(404, "未知应用编号")

    @staticmethod
    def _check_id(value: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
            raise APIError(400, "标识格式错误")


PAGE = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>朝杨网络影刀串行调度服务</title>
<style>
:root{font-family:Segoe UI,"Microsoft YaHei",sans-serif;color:#1d2733;background:#f4f6f9}*{box-sizing:border-box}body{margin:0}header{background:#fff;border-bottom:1px solid #e4e8ee;padding:18px 28px;display:flex;align-items:center;justify-content:space-between;gap:18px;position:sticky;top:0;z-index:2}h1{font-size:20px;margin:0}header small{color:#758195}main{max-width:1250px;margin:24px auto;padding:0 20px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}.card,.panel{background:#fff;border:1px solid #e2e7ef;border-radius:12px;padding:16px;box-shadow:0 2px 8px #152a4510}.card h3{margin:0 0 6px;font-size:16px}.muted{color:#758195;font-size:13px}.badge{display:inline-block;padding:4px 8px;border-radius:99px;background:#eef2f7;color:#536175;font-size:12px}.badge.ok{background:#e5f6ed;color:#17844a}.badge.warn{background:#fff2dc;color:#a15f00}.card-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}button,.button{border:0;border-radius:8px;padding:9px 13px;background:#2477ed;color:#fff;font-size:13px;cursor:pointer}button[aria-pressed="true"]{background:#2477ed;color:#fff}.button.secondary,button.secondary{background:#eef2f7;color:#344257}.button.danger,button.danger{background:#d94747}.button:disabled,button:disabled{opacity:.5;cursor:wait}input[type=time],input[type=text],select{padding:9px;border:1px solid #d5dce6;border-radius:7px;font:inherit}input[type=file]{display:none}.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.section{margin:18px 0 10px}.section h2{font-size:17px;margin:0 0 10px}.panel{margin:14px 0}.settings-row{display:flex;gap:22px;align-items:center;flex-wrap:wrap}.component-rules{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px;margin-top:12px}.component-rules label{font-size:13px;color:#39475b}.list{display:grid;gap:10px}.batch{border:1px solid #e4e8ef;border-radius:9px;padding:12px}.batch-head{display:flex;gap:10px;justify-content:space-between;align-items:center;flex-wrap:wrap}.apps{display:flex;gap:6px;flex-wrap:wrap;margin-top:9px}.appchip{font-size:12px;background:#f3f5f8;border-radius:6px;padding:5px 8px}.appchip.success{color:#16834b;background:#eaf7ef}.appchip.partial_failed,.appchip.timeout,.appchip.timeout_waiting_exit{color:#a35700;background:#fff3df}.appchip.skipped{color:#748092}.appchip.cancelled{color:#697586;background:#eef1f5}.events{max-height:350px;overflow:auto}.event{padding:8px 0;border-bottom:1px solid #eef0f4;font-size:13px}.event time{color:#768297;margin-right:8px}.flow-error .error-message{padding-top:6px;color:#8c2525;white-space:pre-wrap;overflow-wrap:anywhere}.alert{padding:12px;border-radius:8px;background:#fff2dc;color:#754600;margin-bottom:12px}.progress{font-size:12px;color:#536175;margin-top:8px;word-break:break-word}.hidden{display:none!important}dialog{border:0;border-radius:12px;padding:22px;max-width:450px;box-shadow:0 12px 60px #0004}dialog::backdrop{background:#15203466}@media(max-width:600px){header{padding:14px;align-items:flex-start;flex-direction:column}main{padding:0 12px}}
button.secondary[aria-pressed="true"]{background:#2477ed;color:#fff}.flow-error .error-message{padding-top:6px;color:#8c2525;white-space:pre-wrap;overflow-wrap:anywhere}
</style></head><body>
<header><div><h1>朝杨网络影刀串行调度</h1><small id="serviceLine">连接本机服务中…</small></div><div class="toolbar"><span id="activeLine" class="badge">未运行</span><button id="newBatchBtn">新建材料批次</button></div></header>
<main><p><a href="/phonecase">手机壳链接搬货：导入、确认与发布记录</a></p>
<section class="panel"><div class="section"><h2>影刀文件触发器目录</h2></div><p class="muted">每个应用对应一个独立目录，可直接复制到影刀，也可粘贴新的绝对路径后保存。影刀设置：只监控“重命名”，关闭“包含子路径”，文件类型 *.signal。服务先写入 .tmp，再重命名为 .signal。</p><div id="triggerDirectories" class="list"></div><div class="actions"><button id="saveTriggerDirectories">保存触发器目录</button><span id="triggerDirectoryStatus" class="progress" role="status"></span></div><p class="muted">保存后请同步修改影刀中的监控目录。新目录会自动创建；当前有待领取或运行中的任务时，请等任务结束后再修改。</p></section>
<section class="panel"><div class="section"><h2>调度设置（可选）</h2></div><div class="settings-row"><label><input id="scheduleEnabled" type="checkbox"> 启用定时上架</label><label>每日上架时间 <input id="scheduleTime" type="time" value="21:00"></label><label>批次策略 <select id="queueMode"><option value="latest">只运行最新批次</option><option value="fifo">多批次先进先出</option></select></label><label style="flex:1;min-width:260px">检测运行进程 <input id="processNames" type="text" style="width:min(440px,100%)" placeholder="可选：rpa.exe, chrome.exe"></label><button id="saveSettings">保存调度设置</button></div><div id="scheduleStatus" class="progress" role="status"></div><p class="muted">未启用时无需配置上架时间，可用“测试本批次”手动运行。关闭后不再创建新的定时任务，已启动的批次继续执行。使用 Asia/Shanghai 时间。影刀建议每 2 分钟发送一次心跳，连续 10 分钟未收到心跳才进入超时检查。进程名用于心跳超时后的自动退出确认；若不设置，超时后会暂停并等待你在页面确认已退出。</p></section>
<section class="panel"><div class="section"><h2>材料模板必需项设置</h2></div><div class="toolbar"><label>应用 <select id="rulesApp"></select></label><button id="saveCurrentRules">保存当前平台</button></div><div id="rulesGrid" class="component-rules"></div><div id="rulesStatus" class="progress" role="status"></div><p class="muted">勾选表示必需，关闭勾选表示可选。定价表放在类目目录，多个款号共用；淘宝也支持每个款号内分别放表。标题、图片和视频检查每个款号目录。此处独立保存，不修改上架时间。</p><details id="batchRules"><summary>批量应用当前勾选</summary><p class="muted">把当前整套勾选复制到所选平台，覆盖其全部必需项规则；未选类目保持原样。</p><div class="toolbar"><button id="selectAllRuleTargets" class="secondary">全选平台</button><button id="clearRuleTargets" class="secondary">清空选择</button></div><div id="ruleTargets" class="component-rules"></div><div class="actions"><button id="saveBatchRules" disabled>保存到所选平台</button></div></details></section>
<section class="section"><h2>本轮材料 <span id="draftLabel" class="muted"></span></h2><div id="uploadNotice" class="muted">选择材料后预览改名，确认处理后完成上传。</div><div id="cards" class="grid" style="margin-top:12px"></div><div id="filePickers"></div><div class="actions"><button id="submitBatchBtn" disabled>校验并提交批次</button><button id="testDraftBtn" class="secondary" disabled>测试本批次</button><span id="uploadProgress" class="progress"></span></div></section>
<section class="section"><h2>运行状态</h2><div id="activePanel" class="panel muted">当前没有运行任务。</div></section>
<section class="section"><h2>材料批次与历史</h2><div class="toolbar" style="margin-bottom:12px"><label><input id="selectAllBatches" type="checkbox"> 全选可删除批次</label><button id="deleteSelectedBatches" class="danger" disabled>删除所选（0）</button><span id="batchDeleteStatus" class="progress" role="status"></span></div><div id="batches" class="list"></div></section>
<section class="section"><h2>调度日历</h2><div id="nights" class="list"></div></section>
<section class="section"><h2>运行日志</h2><div class="toolbar" role="tablist" aria-label="运行日志分组"><button id="allEventsTab" class="secondary" aria-pressed="true" onclick="setLogView('all')">全部日志</button><button id="flowErrorsTab" class="secondary" aria-pressed="false" onclick="setLogView('errors')">流程报错 <span id="flowErrorCount"></span></button></div><div id="events" class="panel events"></div></section>
</main><dialog id="publishOptionsDialog" oncancel="if(publishOptionsSaving)event.preventDefault()"><form id="publishOptionsForm"><h3 id="publishOptionsTitle">上架选项</h3><p class="muted">请为本批次选择，提交后随材料一起保存。</p><p><label>该店铺是否为以图发品 <select id="publishByImage" required></select></label></p><p><label>成分含量 <select id="compositionContent" required></select></label></p><p><label>当前上架店铺 <select id="shopName"></select></label></p><p id="publishOptionsStatus" class="progress" role="status"></p><div class="actions"><button type="submit">保存并继续</button><button type="button" class="secondary" onclick="document.getElementById('publishOptionsDialog').close()">取消</button></div></form></dialog><dialog id="materialExampleDialog" aria-labelledby="materialExampleTitle" style="width:760px;max-width:calc(100vw - 32px);max-height:calc(100dvh - 32px);overflow:auto"><h3 id="materialExampleTitle"></h3><p class="alert"><strong>选择“类目文件夹”上传</strong>，文件夹内直接放各款号目录；不要选择单个款号或图片目录。</p><p id="materialExampleRulesNote" class="muted">下方按该平台已保存的设置标注必需/可选。必需目录内需有实际材料，产品定价表放在类目目录，与款号文件夹同级，多个款号共用。</p><pre id="materialExampleTree" style="overflow-x:auto;font-size:13px;line-height:1.6"></pre><p class="muted">类目目录名仅作示例，应与影刀流程认可的类目一致。图片名称仅为示例，上传后可通过改名预览处理；SKU 按款号、序号、颜色和备注命名，已规范的名称保持不变。</p><button onclick="document.getElementById('materialExampleDialog').close()">关闭</button></dialog><dialog id="materialDialog" style="width:800px;max-width:90vw"><h3 id="materialTitle"></h3><p class="muted">以下为上传时的相对路径和文件大小。系统缓存及临时文件会自动忽略。</p><pre id="materialFiles" style="max-height:55vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px"></pre><button onclick="document.getElementById('materialDialog').close()">关闭</button></dialog><dialog id="uploadModeDialog" oncancel="if(modeSaving)event.preventDefault()"><h3>材料重命名方式</h3><label><input type="radio" name="renameMode" value="copy" checked> 仅处理上传材料</label><p><label><input type="radio" name="renameMode" value="source"> 同时处理原目录文件</label></p><p><label><input id="convertSkuToJpg" type="checkbox" checked> SKU 图片转为 JPG</label><span class="muted">（只控制格式转换，SKU 始终按规则命名；GIF 不转换，自动记住选择）</span></p><p><label><input id="saveRenameDefault" type="checkbox"> 设为默认</label></p><p id="renameDefaultStatus" class="progress" role="status"></p><div class="actions"><button id="confirmUploadModeBtn" onclick="continueUploadMode()">确认</button><button id="cancelUploadModeBtn" class="secondary" onclick="document.getElementById('uploadModeDialog').close()">取消</button></div></dialog><dialog id="sourcePreviewDialog" style="width:900px;max-width:92vw" oncancel="event.preventDefault();cancelMaterialUpload()"><h3>预览改名</h3><p id="sourcePreviewSummary" class="muted"></p><pre id="sourcePreviewReport" style="max-height:55vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px"></pre><div class="actions"><button id="confirmSourceUploadBtn" onclick="confirmMaterialUpload()">确认处理</button><button id="repreviewUploadBtn" class="secondary" onclick="repreviewMaterialUpload()">重新预览</button><button id="cancelSourceUploadBtn" class="secondary" onclick="cancelMaterialUpload()">取消</button></div></dialog><dialog id="confirmDialog"><p id="confirmText"></p><div class="actions"><button id="confirmYes">确认继续</button><button id="confirmNo" class="secondary">返回</button></div></dialog>
<script>
const $=id=>document.getElementById(id);let state=null,draftId=null,uploading=false,logView='all',flowErrorEvents=[];const appNames={};const selectedBatches=new Set();let deletingBatches=false,testingBatch=false;
let triggerDirectoriesDirty=false,triggerDirectoriesSaving=false;
let scheduleDirty=false,scheduleSaving=false,rulesDirty=false,rulesSaving=false,currentRulesApp='p1',settingsRevision=0;
function renderTriggerDirectories(){
 const container=$('triggerDirectories');
 if(!container.children.length){container.innerHTML=state.apps.map(a=>`<div class="toolbar"><label for="trigger-${a.id}" style="width:190px">${esc(appLabel(a.id))}</label><input id="trigger-${a.id}" data-trigger="${a.id}" type="text" style="flex:1;min-width:200px" spellcheck="false"><button class="secondary" data-copy-trigger="${a.id}">复制</button></div>`).join('');
 container.addEventListener('input',()=>{triggerDirectoriesDirty=true;$('triggerDirectoryStatus').textContent='有未保存的目录修改';});
 container.addEventListener('click',async event=>{const appId=event.target.dataset.copyTrigger;if(!appId)return;const input=$('trigger-'+appId);try{await navigator.clipboard.writeText(input.value);$('triggerDirectoryStatus').textContent=`${appId} 目录已复制${triggerDirectoriesDirty?'（当前有未保存修改）':''}`;}catch{input.focus();input.select();$('triggerDirectoryStatus').textContent='目录已选中，请按 Ctrl+C 复制';}});
 }
 if(!triggerDirectoriesDirty&&!triggerDirectoriesSaving){for(const app of state.apps)$('trigger-'+app.id).value=state.settings.triggerDirectories[app.id];}
 const active=!!state.activeRun;
 for(const input of container.querySelectorAll('input'))input.disabled=active||triggerDirectoriesSaving;
 $('saveTriggerDirectories').disabled=active||triggerDirectoriesSaving;
}
$('saveTriggerDirectories').onclick=async()=>{
 const triggerDirectories=Object.fromEntries([...document.querySelectorAll('[data-trigger]')].map(input=>[input.dataset.trigger,input.value]));
 triggerDirectoriesSaving=true;renderTriggerDirectories();
 try{const saved=await api('/api/v1/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({triggerDirectories})});state.settings=saved;triggerDirectoriesDirty=false;for(const app of state.apps)$('trigger-'+app.id).value=saved.triggerDirectories[app.id];$('triggerDirectoryStatus').textContent='已保存。请同步更新影刀中的监控目录。';}
 catch(e){$('triggerDirectoryStatus').textContent='保存失败：'+e.message;}
 finally{triggerDirectoriesSaving=false;await refresh();}
};
async function api(path,opts={}){const r=await fetch(path,{...opts,headers:{...(opts.headers||{})}});let body={};try{body=await r.json()}catch{}if(!r.ok)throw Object.assign(new Error(body.error||`HTTP ${r.status}`),{body,status:r.status});return body}
function esc(v){return String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function badge(text,kind=""){return `<span class="badge ${kind}">${esc(text)}</span>`}
function statusText(s){return ({draft:"草稿",submitted:"待调度",queued:"队列中",running:"运行中",completed:"已完成",partial_failed:"部分失败",cancelled:"已取消",superseded:"被新批次替代",not_uploaded:"未上传",uploading:"上传中",pending:"待运行",waiting:"等待触发",waiting_claim:"等待影刀领取",success:"成功",skipped:"跳过",timeout:"超时",timeout_waiting_exit:"等待确认退出",empty:"无可运行批次"})[s]||s||"未上传"}
function appLabel(id){return `${id} · ${appNames[id]||id}`}
let exampleLoading=false;
window.showMaterialExample=async function(appId){
 if(exampleLoading||$('materialExampleDialog').open)return;
 exampleLoading=true;
 try{
  const latest=await api('/api/v1/status');
  const app=latest.apps.find(a=>a.id===appId);if(!app)return;
  const folder='女士居家睡衣';
  const useDraft=appId===currentRulesApp&&rulesDirty;
  const rules=useDraft?Object.fromEntries([...document.querySelectorAll('[data-rule]')].map(input=>[input.dataset.rule,input.checked])):(latest.settings.componentRules[appId]||{});
  const samples={main_images:['主图 (1).jpg','主图 (2).jpg'],square_images:['主图 (1).jpg'],white_image:['原始文件名.jpg'],selling_images:['原始文件名.jpg'],sku_images:['SKU-款号001-01-浅紫色-长袖长裤.jpg'],detail_images:['详情页_01.jpg'],video:['视频.mp4']};
  if(appId==='p4')samples.main_images=['页面展示主图 (1).jpg','页面展示主图 (2).jpg'];
  const lines=[`${folder}/  ← 上传时选择这个文件夹`];
  const components=latest.settings.components;
  components.filter(c=>c.scope==='listing').forEach(c=>lines.push(`├─ ${c.name}  【${rules[c.id]===false?'可选':'必需'}】`));
  lines.push('├─ 款号001/');
  components.filter(c=>c.scope==='product').forEach((component,index,items)=>{
   const last=index===items.length-1;
   lines.push(`│  ${last?'└─':'├─'} ${component.name}${component.kind==='directory'?'/':''}  【${rules[component.id]===false?'可选':'必需'}】`);
   const files=samples[component.id]||[];
   files.forEach((name,i)=>lines.push(`│  ${last?'   ':'│  '}${i===files.length-1?'└─':'├─'} ${name}`));
  });
  lines.push('└─ 款号002/','   └─ 同上结构');
  $('materialExampleTitle').textContent=`${app.id} · ${app.name} · 示例文件格式`;
  $('materialExampleRulesNote').textContent=(useDraft?'下方按当前勾选标注必需/可选；修改尚未保存，提交校验以保存后的设置为准。':'下方按该平台已保存的设置标注必需/可选。')+'必需目录内需有实际材料，产品定价表放在类目目录，与款号文件夹同级，多个款号共用。';
  if(appId==='p2')$('materialExampleRulesNote').textContent+='淘宝也可不放共享表，改为每个款号内分别放置产品定价表；两种方式任选其一。';
  $('materialExampleTree').textContent=lines.join('\n');
  $('materialExampleDialog').showModal();$('materialExampleDialog').scrollTop=0;
 }catch(e){alert('示例加载失败：'+e.message);}
 finally{exampleLoading=false;}
};
async function refresh(){try{const revision=settingsRevision;const latest=await api('/api/v1/status');if(revision!==settingsRevision&&state)latest.settings=state.settings;state=latest;if(logView==='errors')flowErrorEvents=(await api('/api/v1/errors?limit=200')).events;render();}catch(e){$('serviceLine').textContent='本机服务连接失败：'+e.message}}
function render(){if(!state)return;for(const a of state.apps)appNames[a.id]=a.name;renderTriggerDirectories();$('serviceLine').textContent=`${state.service} · ${state.now} · ${state.dataDir}`;renderScheduleSettings();renderRules();renderCards();renderActive();renderBatches();renderNights();renderEvents();}
function renderScheduleSettings(){
 if(!scheduleDirty&&!scheduleSaving){$('scheduleEnabled').checked=state.settings.scheduleEnabled;$('scheduleTime').value=state.settings.scheduleTime;$('queueMode').value=state.settings.queueMode;$('processNames').value=state.settings.activeProcessNames.join(', ');}
 for(const id of ['scheduleEnabled','processNames','saveSettings'])$(id).disabled=scheduleSaving;
 for(const id of ['scheduleTime','queueMode'])$(id).disabled=scheduleSaving||!$('scheduleEnabled').checked;
}
function renderRules(){
 if(!state)return;
 const select=$('rulesApp');
 if(!select.options.length){
  select.innerHTML=state.apps.map(a=>`<option value="${a.id}">${esc(appLabel(a.id))}</option>`).join('');
  $('ruleTargets').innerHTML=state.apps.map(a=>`<label><input type="checkbox" data-rule-target="${a.id}"> ${esc(appLabel(a.id))}</label>`).join('');
 }
 select.value=currentRulesApp;
 if(!rulesDirty&&!rulesSaving){const rules=state.settings.componentRules[currentRulesApp]||{};$('rulesGrid').innerHTML=state.settings.components.map(c=>`<label><input type="checkbox" data-rule="${c.id}" ${rules[c.id]!==false?'checked':''}> ${esc(c.label)} 必需</label>`).join('');}
 for(const input of document.querySelectorAll('[data-rule], [data-rule-target]'))input.disabled=rulesSaving;
 for(const id of ['rulesApp','saveCurrentRules','selectAllRuleTargets','clearRuleTargets'])$(id).disabled=rulesSaving;
 $('saveBatchRules').disabled=rulesSaving||!document.querySelector('[data-rule-target]:checked');
}
for(const id of ['scheduleTime','queueMode','processNames'])$(id).addEventListener('input',()=>{scheduleDirty=true;$('scheduleStatus').textContent='有未保存的修改';});
$('scheduleEnabled').addEventListener('change',()=>{scheduleDirty=true;$('scheduleStatus').textContent='有未保存的修改';renderScheduleSettings();});
$('rulesGrid').addEventListener('change',()=>{rulesDirty=true;$('rulesStatus').textContent='有未保存的修改';});
$('rulesApp').onchange=()=>{const next=$('rulesApp').value;if(rulesDirty&&!confirm('当前平台有未保存的修改，放弃修改并切换类目？')){$('rulesApp').value=currentRulesApp;return;}currentRulesApp=next;rulesDirty=false;$('rulesStatus').textContent='';renderRules();};
$('ruleTargets').addEventListener('change',renderRules);
function selectRuleTargets(checked){for(const input of document.querySelectorAll('[data-rule-target]'))input.checked=checked;renderRules();}
$('selectAllRuleTargets').onclick=()=>selectRuleTargets(true);
$('clearRuleTargets').onclick=()=>selectRuleTargets(false);
async function saveRules(targets){
 if(rulesSaving||!targets.length)return;
 const rules=Object.fromEntries([...document.querySelectorAll('[data-rule]')].map(input=>[input.dataset.rule,input.checked]));
 const componentRules=Object.fromEntries(targets.map(id=>[id,{...rules}]));
 rulesSaving=true;$('rulesStatus').textContent='正在保存…';renderRules();
 try{const saved=await api('/api/v1/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({componentRules})});settingsRevision++;state.settings=saved;if(targets.includes(currentRulesApp))rulesDirty=false;$('rulesStatus').textContent=`已保存到 ${targets.map(appLabel).join('、')}${rulesDirty?'；当前平台有未保存的修改':''}`;}
 catch(e){$('rulesStatus').textContent='保存失败：'+e.message;}
 finally{rulesSaving=false;renderRules();await refresh();}
}
$('saveCurrentRules').onclick=()=>saveRules([currentRulesApp]);
$('saveBatchRules').onclick=()=>{const targets=[...document.querySelectorAll('[data-rule-target]:checked')].map(input=>input.dataset.ruleTarget);if(!rulesSaving&&targets.length&&confirm(`将当前整套勾选保存到 ${targets.map(appLabel).join('、')}？这会覆盖所选平台的全部必需项规则。`))return saveRules(targets);};
let publishOptionsSaving=false,publishOptionsPending=false;
async function ensurePublishOptions(batchId,edit=false,appId=null){
 const batch=state.batches.find(b=>b.id===batchId);
 for(const app of batch?.apps||[]){
  if(!app.uploaded||!['p1','p2'].includes(app.appId)||(appId&&app.appId!==appId))continue;
  if(!await choosePublishOptions(batch,app,edit))return false;
 }
 return true;
}
async function choosePublishOptions(batch,app,edit){
 const batchId=batch.id,keys=app.appId==='p1'?['publishByImage','compositionContent']:['shopName'];
 const saved=app.publishOptions||{};
 if(!edit&&batch.status!=='draft'&&keys.every(key=>saved[key]))return true;
 if(publishOptionsPending)return false;
 publishOptionsPending=true;
 const dialog=$('publishOptionsDialog'),form=$('publishOptionsForm');
 $('publishOptionsTitle').textContent=appLabel(app.appId)+'上架选项';
 for(const key of ['publishByImage','compositionContent','shopName']){
  $(key).closest('p').hidden=!keys.includes(key);$(key).required=keys.includes(key);
  $(key).innerHTML='<option value="">请选择</option>'+state.settings.publishOptionChoices[key].map(v=>`<option value="${esc(v)}">${esc(v)}</option>`).join('');
  $(key).value=saved[key]||'';
 }
 $('publishOptionsStatus').textContent='';
 return new Promise(resolve=>{
  let accepted=false;
  dialog.onclose=()=>{publishOptionsPending=false;form.onsubmit=null;resolve(accepted)};
  form.onsubmit=async event=>{
   event.preventDefault();if(publishOptionsSaving||!form.reportValidity())return;
   publishOptionsSaving=true;for(const el of form.querySelectorAll('select,button'))el.disabled=true;
   try{
    const options=await api(`/api/v1/batches/${encodeURIComponent(batchId)}/apps/${app.appId}/publish-options`,jsonOptions(Object.fromEntries(keys.map(key=>[key,$(key).value]))));
    app.publishOptions=options;accepted=true;dialog.close();
   }catch(e){$('publishOptionsStatus').textContent='保存失败：'+e.message;}
   finally{publishOptionsSaving=false;for(const el of form.querySelectorAll('select,button'))el.disabled=false;}
  };
  dialog.showModal();
 });
}
window.editPublishOptions=async (batchId,appId)=>{
 if(uploading||deletingBatches||testingBatch||publishOptionsPending)return;
 uploading=true;renderCards();renderBatches();
 try{await ensurePublishOptions(batchId,true,appId)}finally{uploading=false;await refresh()}
};
function renderCards(){const batch=(state.batches||[]).find(x=>x.id===draftId&&x.status==='draft');if(!batch&&!uploading)draftId=null;$('newBatchBtn').disabled=uploading||deletingBatches||testingBatch;if(!$('filePickers').children.length)$('filePickers').innerHTML=state.apps.map(a=>`<input id="pick-${a.id}" type="file" webkitdirectory directory multiple onchange="uploadFolder('${a.id}',this.files);this.value=''">`).join('');$('draftLabel').textContent=batch?`· ${batch.id}`:'';$('uploadNotice').textContent=batch?'每张卡片上传一个平台的材料；预览改名并确认后完成上传。':'直接点击类目卡片上传材料；选择文件夹后自动新建草稿批次。';$('submitBatchBtn').disabled=!batch||uploading||deletingBatches||testingBatch;$('testDraftBtn').disabled=!batch||!batch.apps.some(a=>a.uploaded)||!!state.activeRun||uploading||deletingBatches||testingBatch;
const apps=batch?batch.apps:state.apps.map(a=>({appId:a.id,name:a.name,uploaded:false,status:'not_uploaded',fileCount:0}));$('cards').innerHTML=apps.map(a=>`<article class="card"><div class="card-top"><h3>${esc(a.appId)} · ${esc(a.name)}</h3>${badge(a.uploaded?`${a.fileCount} 个文件`:statusText(a.status),a.uploaded?'ok':'')}</div><div class="muted">${a.validation?.productCount?`${a.validation.productCount} 个款号目录已识别`:a.uploaded?'等待提交校验':'尚未上传'}</div>${a.rootName?`<div class="progress material-summary"><div><strong>上传文件夹：</strong>${esc(a.rootName)}</div><div><strong>款号目录：</strong>${a.productFolders?.length?a.productFolders.slice(0,5).map(esc).join('、')+(a.productFolders.length>5?` 等 ${a.productFolders.length} 个`:''):'尚未识别，请查看文件清单核对'}</div></div>`:''}${['p1','p2'].includes(a.appId)&&a.uploaded?`<div class="progress">${a.appId==='p2'?(a.publishOptions?.shopName?`当前上架店铺：${esc(a.publishOptions.shopName)}`:'上架选项待选择，提交校验时填写'):(a.publishOptions?.publishByImage?`以图发品：${esc(a.publishOptions.publishByImage)} · 成分含量：${esc(a.publishOptions.compositionContent)}`:'上架选项待选择，提交校验时填写')}</div>`:''}${a.validation?.errors?.length?`<div class="progress">${a.validation.errors.slice(0,5).map(esc).join('<br>')}</div>`:''}<div class="actions"><button class="secondary" ${uploading||deletingBatches||testingBatch?'disabled':''} onclick="chooseUploadMode('${a.appId}')">${a.uploaded?'重新上传材料':'上传材料'}</button><button class="secondary" onclick="showMaterialExample('${a.appId}')">示例文件格式</button>${batch&&a.fileCount?`<button class="secondary" ${uploading?'disabled':''} onclick="showMaterials('${batch.id}','${a.appId}')">查看文件清单</button>`:''}${batch&&(a.fileCount||a.uploading)?`<button class="danger" ${uploading||deletingBatches||testingBatch?'disabled':''} onclick="deleteMaterials('${batch.id}','${a.appId}')">删除材料</button>`:''}${batch&&a.uploaded&&['p1','p2'].includes(a.appId)?`<button class="secondary" ${uploading||testingBatch?'disabled':''} onclick="editPublishOptions('${batch.id}','${a.appId}')">上架选项</button>`:''}${batch&&a.uploaded?`<button class="secondary" ${uploading||deletingBatches||testingBatch||!!state.activeRun?'disabled':''} onclick="testBatch('${batch.id}')">测试本批次</button>`:''}</div></article>`).join('')}
window.deleteMaterials=async function(batchId,appId){if(uploading||deletingBatches||testingBatch)return;if(!confirm(`删除 ${appLabel(appId)} 在此草稿中上传的全部材料？原始文件夹保留。`))return;deletingBatches=true;renderCards();renderBatches();try{await api(`/api/v1/batches/${encodeURIComponent(batchId)}/apps/${appId}/materials`,{method:'DELETE'});$('uploadProgress').textContent=`${appLabel(appId)} 材料已删除，可以重新上传`;}catch(e){alert(e.message)}finally{deletingBatches=false;await refresh()}};
window.testBatch=async function(batchId){if(uploading||deletingBatches||testingBatch)return;testingBatch=true;renderCards();renderBatches();$('batchDeleteStatus').textContent='正在准备批次测试…';try{if(!await ensurePublishOptions(batchId))return;if(!confirm('立即测试此批次，实际执行上架。草稿会先校验并冻结；已结束批次会从第一个有材料的应用重新运行。继续？'))return;let result;try{result=await api(`/api/v1/batches/${encodeURIComponent(batchId)}/test`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});}catch(e){const runId=e.body?.details?.confirmExitedRunId;if(!runId)throw e;if(!confirm(e.message+'\n确认影刀已经停止，重新测试整个批次？')){$('batchDeleteStatus').textContent='已取消重新测试，原任务保持不变';return;}result=await api(`/api/v1/batches/${encodeURIComponent(batchId)}/test`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirmedRunId:runId})});}if(draftId===batchId)draftId=null;$('batchDeleteStatus').textContent=result.message;$('uploadProgress').textContent=result.message;}catch(e){const details=e.body?.details;const message=e.message+(details&&!details.confirmExitedRunId?'\n'+Object.entries(details).map(([id,errors])=>`${id}: ${Array.isArray(errors)?errors.join('；'):errors}`).join('\n'):'');$('batchDeleteStatus').textContent='测试未启动：'+e.message;alert(message);}finally{testingBatch=false;await refresh()}};
$('testDraftBtn').onclick=()=>{if(draftId)testBatch(draftId)};
window.showMaterials=async function(batchId,appId){$('materialTitle').textContent=`${appLabel(appId)} · 上传材料`;$('materialFiles').textContent='正在读取…';$('materialDialog').showModal();try{const materials=await api(`/api/v1/batches/${encodeURIComponent(batchId)}/apps/${appId}/materials`);$('materialTitle').textContent=`${appLabel(appId)} · ${materials.rootName||'未上传'} · ${materials.files.length} 个文件`;$('materialFiles').textContent=materials.files.map(file=>`${file.path}  (${file.bytes.toLocaleString()} 字节)`).join('\n')||'尚无已上传文件';}catch(e){$('materialFiles').textContent='读取失败：'+e.message}};
let pendingUploadApp='',uploadPhase='idle',pendingMaterial=null,modeSaving=false,pendingSkuToJpg=true;
function setUploadPhase(phase){uploadPhase=phase;uploading=phase!=='idle';renderCards();renderBatches();}
function jsonOptions(body){return {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}}
window.chooseUploadMode=function(appId){
 if(uploading||deletingBatches||testingBatch||modeSaving)return;
 pendingUploadApp=appId;
 document.querySelector(`input[name="renameMode"][value="${state.settings.defaultRenameMode||'copy'}"]`).checked=true;
 $('convertSkuToJpg').checked=state.settings.defaultConvertSkuToJpg??true;$('saveRenameDefault').checked=false;$('renameDefaultStatus').textContent='';$('uploadModeDialog').showModal();
};
window.continueUploadMode=async function(){
 if(modeSaving)return;
 const appId=pendingUploadApp,mode=document.querySelector('input[name="renameMode"]:checked').value;
 modeSaving=true;for(const input of $('uploadModeDialog').querySelectorAll('input,button'))input.disabled=true;
 try{
  const preferences={defaultConvertSkuToJpg:$('convertSkuToJpg').checked};
  if($('saveRenameDefault').checked)preferences.defaultRenameMode=mode;
  const saved=await api('/api/v1/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(preferences)});
  settingsRevision++;state.settings=saved;
  pendingSkuToJpg=$('convertSkuToJpg').checked;
  $('uploadModeDialog').close();
  if(mode==='source')startSourceUpload(appId);else $('pick-'+appId).click();
 }catch(e){$('renameDefaultStatus').textContent='选项保存失败：'+e.message;}
 finally{modeSaving=false;for(const input of $('uploadModeDialog').querySelectorAll('input,button'))input.disabled=false;}
};
async function ensureDraft(){if(draftId)return draftId;const b=await api('/api/v1/batches',jsonOptions({}));draftId=b.batchId;await refresh();return draftId}
function showMaterialPreview(result){
 Object.assign(pendingMaterial,{uploadId:result.uploadId,previewId:result.previewId});
 $('sourcePreviewReport').textContent=result.report;
 $('sourcePreviewSummary').textContent=result.ok?`识别 ${result.productCount} 个款号；${result.renamed} 张图片待改名，其中 ${result.convertedToJpg} 张转为 JPG。${pendingMaterial.mode==='source'?'确认后将同时处理原目录文件。':''}`:'预览发现问题，请检查下方错误。';
 $('confirmSourceUploadBtn').disabled=!result.ok;$('repreviewUploadBtn').disabled=false;$('cancelSourceUploadBtn').disabled=false;
 setUploadPhase('preview');if(!$('sourcePreviewDialog').open)$('sourcePreviewDialog').showModal();
}
async function startSourceUpload(appId){
 if(uploading||deletingBatches||testingBatch)return;
 setUploadPhase('choosing');$('uploadProgress').textContent='请选择材料目录…';
 try{
  const batchId=await ensureDraft();pendingMaterial={batchId,appId,mode:'source'};
  const started=await api(`/api/v1/batches/${batchId}/apps/${appId}/source-picker`,jsonOptions({convertSkuToJpg:pendingSkuToJpg}));
  let result;
  do{result=await api(`/api/v1/source-pickers/${started.requestId}`);if(result.status==='choosing')await new Promise(resolve=>setTimeout(resolve,350));}while(result.status==='choosing');
  if(result.status==='cancelled'){$('uploadProgress').textContent='已取消选择';pendingMaterial=null;setUploadPhase('idle');return;}
  if(result.status==='error')throw new Error(result.error);
  showMaterialPreview(result);
 }catch(e){$('uploadProgress').textContent='预览失败：'+e.message;pendingMaterial=null;setUploadPhase('idle');}
 finally{await refresh();}
}
window.uploadFolder=async function(appId,fileList){
 if(!fileList||!fileList.length||uploading||deletingBatches||testingBatch)return;
 const files=[...fileList];setUploadPhase('uploading');$('uploadProgress').textContent=`正在读取 ${appNames[appId]} 材料…`;
 try{
  const batchId=await ensureDraft();pendingMaterial={batchId,appId,mode:'copy'};
  const started=await api(`/api/v1/batches/${batchId}/apps/${appId}/upload/start`,jsonOptions({renameMode:'copy',requirePreview:true,convertSkuToJpg:pendingSkuToJpg}));
  pendingMaterial.uploadId=started.uploadId;
  let done=0;
  for(const file of files){
   const rel=file.webkitRelativePath||file.name;
   await api(`/api/v1/batches/${batchId}/apps/${appId}/files?path=${encodeURIComponent(rel)}&uploadId=${started.uploadId}`,{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:file});
   $('uploadProgress').textContent=`${appNames[appId]}：${++done}/${files.length} 文件`;
  }
  $('uploadProgress').textContent='正在生成改名预览…';
  showMaterialPreview(await api(`/api/v1/batches/${batchId}/apps/${appId}/upload/finish`,jsonOptions({uploadId:started.uploadId})));
 }catch(e){
  if(pendingMaterial?.uploadId){try{await cancelPendingMaterial();}catch{}}
  pendingMaterial=null;setUploadPhase('idle');$('uploadProgress').textContent='上传中断，原材料保留：'+e.message;
 }finally{await refresh();}
};
async function cancelPendingMaterial(){
 const p=pendingMaterial;if(!p?.uploadId)return {};
 return api(`/api/v1/batches/${p.batchId}/apps/${p.appId}/upload/cancel`,jsonOptions({uploadId:p.uploadId}));
}
window.cancelMaterialUpload=async function(){
 if(uploadPhase!=='preview')return;
 setUploadPhase('cancelling');$('cancelSourceUploadBtn').disabled=true;$('confirmSourceUploadBtn').disabled=true;$('repreviewUploadBtn').disabled=true;
 try{
  const result=await cancelPendingMaterial();
  $('uploadProgress').textContent=(pendingMaterial?.sourceProcessed||result.sourceProcessed)?'已关闭预览。原目录已处理；请重新选择材料上传。':'已取消本次上传';
  pendingMaterial=null;$('sourcePreviewDialog').close();setUploadPhase('idle');
 }catch(e){setUploadPhase('preview');$('cancelSourceUploadBtn').disabled=false;$('sourcePreviewSummary').textContent='取消未完成：'+e.message;}
 await refresh();
};
window.repreviewMaterialUpload=async function(){
 if(uploadPhase!=='preview'||!pendingMaterial)return;
 setUploadPhase('preparing');for(const button of $('sourcePreviewDialog').querySelectorAll('button'))button.disabled=true;
 try{const p=pendingMaterial;showMaterialPreview(await api(`/api/v1/batches/${p.batchId}/apps/${p.appId}/upload/finish`,jsonOptions({uploadId:p.uploadId})));}
 catch(e){setUploadPhase('preview');$('cancelSourceUploadBtn').disabled=false;$('sourcePreviewSummary').textContent=e.message+'；请取消后重新选择材料。';}
};
window.confirmMaterialUpload=async function(){
 if(uploadPhase!=='preview'||!pendingMaterial||$('confirmSourceUploadBtn').disabled)return;
 setUploadPhase('processing');for(const button of $('sourcePreviewDialog').querySelectorAll('button'))button.disabled=true;
 $('sourcePreviewSummary').textContent='正在处理材料…';
 const p=pendingMaterial;
 try{
  const endpoint=p.mode==='source'?'source/confirm':'upload/confirm';
  const result=await api(`/api/v1/batches/${p.batchId}/apps/${p.appId}/${endpoint}`,jsonOptions({uploadId:p.uploadId,previewId:p.previewId}));
  draftId=p.batchId;pendingMaterial=null;$('sourcePreviewDialog').close();setUploadPhase('idle');
  $('uploadProgress').textContent=`${appNames[p.appId]} 材料处理完成，共 ${result.fileCount} 个文件`;
 }catch(e){
  p.sourceProcessed=!!e.body?.details?.sourceProcessed;
  $('sourcePreviewSummary').textContent=e.message+(e.status?'':'；处理结果未确认，请刷新后核对材料。');
  setUploadPhase('preview');$('cancelSourceUploadBtn').disabled=false;
  $('repreviewUploadBtn').disabled=!!e.body?.details?.reselect;
 }finally{await refresh();}
};
function renderActive(){const a=state.activeRun;if(!a){const waiting=state.nextDispatchAt&&new Date(state.nextDispatchAt)>new Date(state.now);const queue=state.activeQueue;$('activeLine').textContent=waiting?'等待下一应用':'未运行';$('activePanel').innerHTML=waiting?`结果已收到，等待影刀退出；下一应用最早于 ${state.nextDispatchAt} 触发。${queue?`<div class="alert">取消会结束本轮剩余队列，不会关闭影刀或浏览器。</div><button class="danger" onclick="cancelQueue()">取消本轮调度</button>`:''}`:'当前没有运行任务。';return}$('activeLine').textContent=`${a.appId} ${statusText(a.status)}`;$('activePanel').innerHTML=`<div class="toolbar">${badge(`${a.appId} · ${appNames[a.appId]}`,a.status==='timeout_waiting_exit'?'warn':'ok')}${badge(statusText(a.status))}<span class="muted">批次 ${esc(a.batchId)} · 运行 ${esc(a.runId)}</span></div><p>信号文件：<code>${esc(a.triggerFile)}</code></p><p class="muted">最近心跳：${esc(a.lastHeartbeatAt||'等待影刀领取')}</p>${a.status==='waiting_claim'?`<p class="muted">未领取时每 30 秒自动补发，已补发 ${a.signalRetries||0}/3 次。</p>`:''}${a.heartbeat?.stage?`<p>阶段：${esc(a.heartbeat.stage)} ${a.heartbeat.product?`· 款号 ${esc(a.heartbeat.product)}`:''}</p>`:''}${a.status==='timeout_waiting_exit'?'<div class="alert">心跳已超时。进程检测未确认退出，请先在影刀/浏览器中确认应用已经停止，再点击继续。</div><button class="danger" onclick="confirmExited(\''+a.runId+'\')">确认已退出并继续队列</button>':''}<div class="alert">取消会结束服务中的当前批次和本轮剩余队列，不会关闭影刀或浏览器。若应用已启动，请先在影刀停止流程，避免继续上架。</div><button class="danger" onclick="cancelRun(\'${a.runId}\')">取消当前运行</button>`}
window.cancelRun=async function(id){if(!confirm('确认取消当前批次和本轮剩余队列？服务不会关闭影刀或浏览器。若影刀流程已启动，请先在影刀中停止它，避免仍在上架。'))return;try{await api(`/api/v1/runs/${encodeURIComponent(id)}/cancel`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refresh()}catch(e){alert(e.message)}};
window.cancelQueue=async function(){if(!confirm('确认取消当前批次和本轮剩余调度队列？影刀若仍在执行，请先在影刀中停止流程。'))return;try{await api('/api/v1/scheduler/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refresh()}catch(e){alert(e.message)}};
window.confirmExited=async function(id){if(!confirm('请确认对应影刀流程及其操作窗口均已退出。确认后服务会触发下一个应用。'))return;try{await api(`/api/v1/runs/${encodeURIComponent(id)}/confirm-exited`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refresh()}catch(e){alert(e.message)}};
function renderBatches(){const list=state.batches||[];const allowed=list.filter(b=>!['queued','running'].includes(b.status));for(const id of selectedBatches)if(!allowed.some(b=>b.id===id))selectedBatches.delete(id);const busy=uploading||deletingBatches||testingBatch;$('selectAllBatches').disabled=busy||!allowed.length;$('selectAllBatches').checked=!!allowed.length&&selectedBatches.size===allowed.length;$('selectAllBatches').indeterminate=selectedBatches.size>0&&selectedBatches.size<allowed.length;$('deleteSelectedBatches').disabled=busy||!selectedBatches.size;$('deleteSelectedBatches').textContent=`删除所选（${selectedBatches.size}）`;$('batches').innerHTML=list.length?list.map(b=>`<div class="batch"><div class="batch-head"><div><input type="checkbox" aria-label="选择 ${esc(b.id)}" ${busy||['queued','running'].includes(b.status)?'disabled':''} ${selectedBatches.has(b.id)?'checked':''} onchange="toggleBatchSelection('${b.id}',this.checked)"> <strong>${esc(b.id)}</strong> ${badge(statusText(b.status),['completed','success'].includes(b.status)?'ok':['partial_failed','superseded','cancelled'].includes(b.status)?'warn':'')} <span class="muted">${esc(b.createdAt)} ${b.message?'· '+esc(b.message):''}</span></div><div class="actions"><button class="secondary" ${busy||!b.apps.some(a=>a.uploaded)||(state.activeRun&&state.activeRun.batchId!==b.id)?'disabled':''} onclick="testBatch('${b.id}')">测试本批次</button>${b.status==='draft'?`<button class="secondary" ${busy?'disabled':''} onclick="selectDraft('${b.id}')">继续编辑</button>`:''}${['completed','partial_failed','superseded','cancelled'].includes(b.status)?`<button class="secondary" ${busy?'disabled':''} onclick="requeue('${b.id}')">重新排队</button>`:''}${!['queued','running'].includes(b.status)?`<button class="danger" ${busy?'disabled':''} onclick="deleteBatch('${b.id}')">删除</button>`:''}</div></div><div class="apps">${b.apps.map(a=>`<span class="appchip ${a.status}">${esc(a.appId)} ${esc(statusText(a.status))}${a.uploaded?` · ${a.fileCount} 文件`:''}${a.result?.failedProducts?.length?` · 失败款号 ${esc(a.result.failedProducts.join(', '))}`:''}</span>`).join('')}</div></div>`).join(''):'<div class="panel muted">暂无批次。</div>'}
window.toggleBatchSelection=function(id,checked){if(uploading||deletingBatches||testingBatch)return;if(checked)selectedBatches.add(id);else selectedBatches.delete(id);renderBatches()};
$('selectAllBatches').onchange=event=>{if(uploading||deletingBatches||testingBatch)return;selectedBatches.clear();if(event.target.checked)for(const b of state.batches)if(!['queued','running'].includes(b.status))selectedBatches.add(b.id);renderBatches()};
async function deleteBatches(ids){if(uploading||deletingBatches||testingBatch||!ids.length)return;if(!confirm(`删除所选 ${ids.length} 个批次及其本机材料副本？此操作不可撤销。`))return;deletingBatches=true;renderCards();renderBatches();let deleted=0;const failed=[];try{for(const id of ids){try{await api(`/api/v1/batches/${encodeURIComponent(id)}`,{method:'DELETE'});deleted++;selectedBatches.delete(id);if(draftId===id)draftId=null;}catch(e){failed.push(`${id}：${e.message}`)}}$('batchDeleteStatus').textContent=`已删除 ${deleted} 个批次${failed.length?'；删除失败 '+failed.length+' 个：'+failed.join('；'):''}`;if(deleted)$('uploadProgress').textContent='';}finally{deletingBatches=false;await refresh()}}
$('deleteSelectedBatches').onclick=()=>deleteBatches([...selectedBatches]);
window.selectDraft=function(id){if(uploading||deletingBatches||testingBatch)return;draftId=id;renderCards();window.scrollTo({top:0,behavior:'smooth'})};window.requeue=async function(id){if(uploading||deletingBatches||testingBatch)return;try{await api(`/api/v1/batches/${encodeURIComponent(id)}/requeue`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refresh()}catch(e){alert(e.message)}};window.deleteBatch=id=>deleteBatches([id]);
function renderNights(){$('nights').innerHTML=state.nightRuns?.length?state.nightRuns.map(n=>`<div class="batch">${badge(n.runDate)} ${badge(statusText(n.status))} <span class="muted">${n.queueMode==='fifo'?'先进先出':'只运行最新批次'} ${n.message?'· '+esc(n.message):''}</span></div>`).join(''):'<div class="panel muted">尚无定时调度记录。</div>'}
function setLogView(view){logView=view;$('allEventsTab').classList.toggle('selected',view==='all');$('flowErrorsTab').classList.toggle('selected',view==='errors');$('allEventsTab').setAttribute('aria-pressed',String(view==='all'));$('flowErrorsTab').setAttribute('aria-pressed',String(view==='errors'));if(view==='errors')loadFlowErrors();else renderEvents()}
async function loadFlowErrors(){try{flowErrorEvents=(await api('/api/v1/errors?limit=200')).events;renderEvents()}catch(e){$('events').textContent='读取流程报错失败：'+e.message}}
function renderEvents(){const errors=logView==='errors';const rows=errors?flowErrorEvents:state?.events||[];$('flowErrorCount').textContent=errors?`（${flowErrorEvents.length}）`:'';$('events').innerHTML=rows.length?rows.map(e=>errors?`<div class="event flow-error"><div class="toolbar"><time>${esc(e.createdAt)}</time>${badge(e.data?.appId||'流程异常','warn')}<span class="muted">批次 ${esc(e.scope)}${e.data?.product?` · 款号 ${esc(e.data.product)}`:''}${e.data?.stage?` · ${esc(e.data.stage)}`:''}</span></div><div class="muted">运行 ${esc(e.data?.runId||'')}</div><div class="error-message">${esc(e.message)}</div></div>`:`<div class="event"><time>${esc(e.createdAt)}</time>${e.level==='warning'?badge('提示','warn'):''} ${esc(e.message)}</div>`).join(''):`<span class="muted">${errors?'暂无流程报错':'尚无日志。'}</span>`}
$('newBatchBtn').onclick=async()=>{if(uploading||deletingBatches||testingBatch)return;uploading=true;renderCards();renderBatches();try{const b=await api('/api/v1/batches',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});draftId=b.batchId;await refresh()}catch(e){alert(e.message)}finally{uploading=false;await refresh()}};
$('submitBatchBtn').onclick=async()=>{if(!draftId||uploading||deletingBatches||testingBatch)return;uploading=true;renderCards();renderBatches();try{if(!await ensurePublishOptions(draftId))return;if(!confirm('提交后本批次材料和上架选项将冻结。继续？'))return;await api(`/api/v1/batches/${encodeURIComponent(draftId)}/submit`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});draftId=null;$('uploadProgress').textContent='批次校验通过并已提交';await refresh()}catch(e){const details=e.body?.details;if(details){alert(Object.entries(details).map(([id,errors])=>`${id}:\n${errors.join('\n')}`).join('\n\n'))}else alert(e.message);}finally{uploading=false;await refresh()}};
$('saveSettings').onclick=async()=>{if(scheduleSaving)return;const payload={scheduleEnabled:$('scheduleEnabled').checked,...($('scheduleEnabled').checked?{scheduleTime:$('scheduleTime').value}:{}),queueMode:$('queueMode').value,activeProcessNames:$('processNames').value.split(',').map(x=>x.trim()).filter(Boolean)};scheduleSaving=true;$('scheduleStatus').textContent='正在保存…';renderScheduleSettings();try{const saved=await api('/api/v1/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});settingsRevision++;state.settings=saved;scheduleDirty=false;$('scheduleStatus').textContent='调度设置已保存。';}catch(e){$('scheduleStatus').textContent='保存失败：'+e.message;}finally{scheduleSaving=false;renderScheduleSettings();await refresh();}};
refresh();setInterval(refresh,3000);
</script></body></html>'''


class UploadReader:
    """Read available body bytes while allowing shutdown to cancel a slow sender."""

    def __init__(self, connection, stream, stop_event):
        self.connection = connection
        self.stream = stream
        self.stop_event = stop_event

    def read(self, size):
        deadline = time.monotonic() + 5
        while True:
            if self.stop_event.is_set():
                raise APIError(503, "服务正在关闭，上传已中止，请重新上传")
            readable, _, _ = select.select([self.connection], [], [], 0.2)
            if readable:
                return self.stream.read(size)
            if time.monotonic() >= deadline:
                raise APIError(408, "上传数据接收超时，请重新上传")


class Handler(BaseHTTPRequestHandler):
    # Keep body bytes in the socket so UploadReader can poll without missing
    # bytes buffered while the HTTP headers were read.
    rbufsize = 0
    server_version = "LocalRpaScheduler/1.0"
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)

    def handle_one_request(self) -> None:
        if self.server.health()["stopping"]:
            self.close_connection = True
            return
        super().handle_one_request()

    @property
    def scheduler(self) -> Scheduler:
        return self.server.scheduler  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[{timestamp()}] {self.address_string()} {fmt % args}")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.server.health()["stopping"] or self.close_connection:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: Any) -> None:
        self._send(status, json_dump(value).encode("utf-8"), "application/json; charset=utf-8")

    def _body_json(self, max_bytes: int = 1024 * 1024) -> dict[str, Any]:
        content_type = self.headers.get_content_type()
        if content_type != "application/json" and not content_type.endswith("+json"):
            self.close_connection = True
            raise APIError(415, "请求 Content-Type 必须是 application/json")
        length = self._content_length()
        if length > max_bytes:
            raise APIError(413, "请求内容过大")
        chunks = []
        remaining = length
        while remaining:
            chunk = self.rfile.read(remaining)
            if not chunk:
                self.close_connection = True
                raise APIError(400, "请求连接提前结束")
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        try:
            value = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise APIError(400, "请求 JSON 格式错误") from None
        if not isinstance(value, dict):
            raise APIError(400, "请求体必须是 JSON 对象")
        return value

    def _content_length(self) -> int:
        value = self.headers.get("Content-Length")
        if value is None or not value.isdigit():
            raise APIError(411, "需要 Content-Length")
        return int(value)

    def _check_loopback(self) -> None:
        if not self.client_address or self.client_address[0] not in ("127.0.0.1", "::1"):
            raise APIError(403, "仅允许本机访问")
        host = self.headers.get("Host", "").split(":", 1)[0].strip("[]").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise APIError(403, "请求 Host 必须指向本机")
        origin = self.headers.get("Origin")
        if origin:
            parsed_origin = urlsplit(origin)
            if parsed_origin.scheme != "http" or parsed_origin.hostname not in ("127.0.0.1", "localhost", "::1"):
                raise APIError(403, "仅允许本机网页发起的请求")
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise APIError(403, "跨站请求已拒绝")

    def _route_error(self, error: Exception) -> None:
        if isinstance(error, APIError):
            value = {"error": str(error)}
            if error.details is not None:
                value["details"] = error.details
            self._json(error.status, value)
        else:
            print(f"[{timestamp()}] ERROR {type(error).__name__}: {error}")
            self._json(500, {"error": "服务内部错误，请查看控制台日志"})

    def do_GET(self) -> None:
        try:
            parsed = urlsplit(self.path)
            if parsed.path != "/api/v1/health" and not self.server.health()["ready"]:
                self.close_connection = True
                raise APIError(503, "服务正在启动或关闭")
            if phonecase_get(self, parsed):
                return
            if parsed.path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif parsed.path == "/api/v1/status":
                self._json(200, self.scheduler.status())
            elif parsed.path == "/api/v1/errors":
                self._check_loopback()
                raw_limit = parse_qs(parsed.query).get("limit", ["200"])[0]
                if not raw_limit.isdigit() or not 1 <= int(raw_limit) <= 500:
                    raise APIError(400, "limit 必须在 1 到 500 之间")
                self._json(200, {"events": self.scheduler.flow_errors(int(raw_limit))})
            elif parsed.path == "/api/v1/health":
                self._json(200, self.server.health())
            elif match := re.fullmatch(r"/api/v1/source-pickers/([a-f0-9]{32})", parsed.path):
                self._check_loopback()
                self._json(200, self.scheduler.source_picker_status(match.group(1)))
            elif match := re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/materials", parsed.path):
                self._check_loopback()
                self._json(200, self.scheduler.uploaded_materials(match.group(1), match.group(2)))
            else:
                raise APIError(404, "接口不存在")
        except Exception as error:
            self._route_error(error)

    def do_POST(self) -> None:
        try:
            self._check_loopback()
            parsed = urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path == "/api/v1/service/shutdown":
                payload = self._body_json()
                if self.server.lifecycle is None:
                    raise APIError(409, "此实例未使用桌面启动器，请关闭其启动窗口")
                self.server.lifecycle.authorize_shutdown(payload)
                self.server.lifecycle.begin_shutdown()
                self._json(202, {"accepted": True, "status": "stopping"})
                return
            if not self.server.health()["ready"]:
                self.close_connection = True
                raise APIError(503, "服务正在启动或关闭")
            if phonecase_post(self, path):
                return
            if path == "/api/v1/batches":
                self._body_json()
                self._json(201, self.scheduler.create_batch())
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/publish-options", path)
            if match:
                self._json(200, self.scheduler.save_publish_options(match.group(1), match.group(2), self._body_json()))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/upload/start", path)
            if match:
                payload = self._body_json()
                convert_sku_to_jpg = payload.get('convertSkuToJpg', False)
                if not isinstance(convert_sku_to_jpg, bool):
                    raise APIError(400, 'convertSkuToJpg 必须是布尔值')
                require_preview = payload.get('requirePreview', False)
                if not isinstance(require_preview, bool):
                    raise APIError(400, 'requirePreview 必须是布尔值')
                self._json(200, self.scheduler.begin_upload(match.group(1), match.group(2), str(payload.get("renameMode", "copy")), require_preview, convert_sku_to_jpg))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/upload/(confirm|cancel)", path)
            if match:
                payload = self._body_json()
                with self.scheduler._lock:
                    if match.group(3) == 'confirm':
                        result = self.scheduler.uploads.confirm(match.group(1), match.group(2), str(payload.get('uploadId', '')), str(payload.get('previewId', '')))
                    else:
                        result = self.scheduler.uploads.cancel(match.group(1), match.group(2), str(payload.get('uploadId', '')))
                self._json(200, result)
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/source-picker", path)
            if match:
                payload = self._body_json()
                convert_sku_to_jpg = payload.get('convertSkuToJpg', False)
                if not isinstance(convert_sku_to_jpg, bool):
                    raise APIError(400, 'convertSkuToJpg 必须是布尔值')
                self._json(202, self.scheduler.start_source_picker(match.group(1), match.group(2), convert_sku_to_jpg))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/source/confirm", path)
            if match:
                payload = self._body_json()
                self._json(200, self.scheduler.confirm_source_upload(match.group(1), match.group(2), str(payload.get("previewId", ""))))
                return
            match = re.fullmatch(r"/api/v1/source-previews/([a-f0-9]{32})/cancel", path)
            if match:
                self._body_json()
                self._json(200, self.scheduler.cancel_source_preview(match.group(1)))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/files", path)
            if match:
                length = self._content_length()
                rel = parse_qs(parsed.query, keep_blank_values=True).get("path", [""])[0]
                reader = UploadReader(self.connection, self.rfile, self.scheduler.stop_event)
                try:
                    upload_id = parse_qs(parsed.query).get('uploadId', [''])[0]
                    result = self.scheduler.upload_stream(match.group(1), match.group(2), rel, length, reader, upload_id)
                except Exception:
                    self.close_connection = True
                    raise
                self._json(201, result)
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/upload/finish", path)
            if match:
                payload = self._body_json()
                self._json(200, self.scheduler.finish_upload(match.group(1), match.group(2), str(payload.get('uploadId', ''))))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/submit", path)
            if match:
                self._body_json()
                self._json(200, self.scheduler.submit_batch(match.group(1)))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/requeue", path)
            if match:
                self._body_json()
                self._json(200, self.scheduler.requeue_batch(match.group(1)))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/test", path)
            if match:
                payload = self._body_json()
                self._json(200, self.scheduler.test_batch(match.group(1), str(payload.get("confirmedRunId", ""))))
                return
            if path == "/api/v1/runs/claim":
                payload = self._body_json()
                self._json(200, self.scheduler.claim(str(payload.get("appId", "")), str(payload.get("triggerFile", ""))))
                return
            match = re.fullmatch(r"/api/v1/runs/([^/]+)/heartbeat", path)
            if match:
                payload = self._body_json()
                self._json(200, self.scheduler.heartbeat(match.group(1), str(payload.get("runToken", "")), payload))
                return
            match = re.fullmatch(r"/api/v1/runs/([^/]+)/error", path)
            if match:
                payload = self._body_json()
                self._json(200, self.scheduler.report_error(match.group(1), str(payload.get("runToken", "")), payload))
                return
            match = re.fullmatch(r"/api/v1/runs/([^/]+)/result", path)
            if match:
                payload = self._body_json()
                self._json(200, self.scheduler.report_result(match.group(1), str(payload.pop("runToken", "")), payload))
                return
            match = re.fullmatch(r"/api/v1/runs/([^/]+)/confirm-exited", path)
            if match:
                self._body_json()
                self._json(200, self.scheduler.confirm_exited(match.group(1)))
                return
            match = re.fullmatch(r"/api/v1/runs/([^/]+)/cancel", path)
            if match:
                self._body_json()
                self._json(200, self.scheduler.cancel_run(match.group(1)))
                return
            if path == "/api/v1/scheduler/cancel":
                self._body_json()
                self._json(200, self.scheduler.cancel_run())
                return
            raise APIError(404, "接口不存在")
        except Exception as error:
            self._route_error(error)

    def do_PUT(self) -> None:
        try:
            self._check_loopback()
            if urlsplit(self.path).path != "/api/v1/settings":
                raise APIError(404, "接口不存在")
            self._json(200, self.scheduler.update_settings(self._body_json()))
        except Exception as error:
            self._route_error(error)

    def do_DELETE(self) -> None:
        try:
            self._check_loopback()
            match = re.fullmatch(r"/api/v1/batches/([^/]+)/apps/(p[1-8])/materials", urlsplit(self.path).path)
            if match:
                self._json(200, self.scheduler.delete_materials(match.group(1), match.group(2)))
                return
            match = re.fullmatch(r"/api/v1/batches/([^/?]+)", urlsplit(self.path).path)
            if not match:
                raise APIError(404, "接口不存在")
            self._json(200, self.scheduler.delete_batch(match.group(1)))
        except Exception as error:
            self._route_error(error)


class Server(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], scheduler: Scheduler | None, lifecycle=None):
        super().__init__(address, Handler)
        self.scheduler = scheduler
        self.lifecycle = lifecycle
        self.instance_id = uuid.uuid4().hex

    def health(self) -> dict[str, Any]:
        return {"ok": True, "now": timestamp(), "serviceId": SERVICE_ID, "version": VERSION,
                "instanceId": self.instance_id,
                "ready": self.lifecycle.ready if self.lifecycle else not self.scheduler.stop_event.is_set(),
                "stopping": self.lifecycle.stopping.is_set() if self.lifecycle else self.scheduler.stop_event.is_set()}


def scheduler_loop(scheduler: Scheduler, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            scheduler.tick()
        except Exception as error:
            print(f"[{timestamp()}] scheduler error: {type(error).__name__}: {error}")
        stop.wait(5)


def default_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "ChaoyangRpaScheduler"


def main() -> None:
    parser = argparse.ArgumentParser(description=SERVICE_NAME)
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅限本机")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("本服务仅绑定本机 loopback 地址")
    server = Server((args.host, args.port), None)
    try:
        scheduler = Scheduler(args.data_dir)
        server.scheduler = scheduler
        scheduler.recover()
    except Exception:
        server.server_close()
        raise
    stop = scheduler.stop_event
    thread = threading.Thread(target=scheduler_loop, args=(scheduler, stop), daemon=True, name="scheduler")
    thread.start()
    print(f"{SERVICE_NAME} 已启动：http://127.0.0.1:{args.port}")
    print(f"运行数据目录：{scheduler.data_dir}")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("正在停止服务…")
    finally:
        scheduler.stop_dispatch()
        thread.join(timeout=2)
        server.server_close()


if __name__ == "__main__":
    main()
