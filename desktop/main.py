from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urlsplit
from datetime import timezone, timedelta
from transfer import Transfers
from phonecase import LinkProducts
from cloud_imports import CloudImports
from phonecase_http import handle_get as phonecase_get, handle_post as phonecase_post
from service_version import SERVICE_ID, VERSION
try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python builds without zoneinfo
    ZoneInfo = None  # type: ignore[assignment,misc]


SERVICE_NAME = "手机壳搬货"
try:
    TIMEZONE = ZoneInfo("Asia/Shanghai") if ZoneInfo else timezone(timedelta(hours=8))
except Exception:  # tzdata is absent in some embedded Windows Python builds.
    TIMEZONE = timezone(timedelta(hours=8))
HEARTBEAT_INTERVAL_SECONDS = 120
HEARTBEAT_TIMEOUT_SECONDS = 600
HANDOFF_DELAY_SECONDS = 10
SIGNAL_RETRY_SECONDS = 30
MAX_SIGNAL_RETRIES = 3

APPS = [{"id": "p4", "name": "手机壳搬货"}]
APP_IDS = [app["id"] for app in APPS]
DEFAULT_RULES = {"p4": {}}


class APIError(Exception):
    def __init__(self, status: int, message: str, details: Any = None):
        super().__init__(message)
        self.status = status
        self.details = details


def now_local() -> datetime:
    return datetime.now(TIMEZONE)


def timestamp() -> str:
    return now_local().isoformat(timespec="seconds")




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
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.drafts_dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir.mkdir(parents=True, exist_ok=True)
        self.signals_dir.mkdir(parents=True, exist_ok=True)
        for app_id in APP_IDS:
            (self.signals_dir / app_id).mkdir(parents=True, exist_ok=True)
        self._init_db()
        self.links = LinkProducts(self, APIError)
        self.cloud_imports = CloudImports(self, APIError)
        self.transfer = Transfers(self, APIError)
        from media_store import MediaStore
        self.media = MediaStore(self, APIError)
        from excel_jobs import ExcelJobs
        self.excel = ExcelJobs(APIError)
        from auto_shutdown import AutoShutdown
        self.auto_shutdown = AutoShutdown(self)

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
            if getattr(self, "auto_shutdown", None) and self.auto_shutdown.requested:
                raise APIError(503, "电脑正在关机，暂不接受新任务")
            connection = self._connect()
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
                if getattr(self, "auto_shutdown", None):
                    self.auto_shutdown.observe(connection)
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
        return {
            "activeProcessNames": json_load(row["active_process_names"], []),
            "triggerDirectories": {app_id: self.media.config()['signalDirectory'] if app_id=='p4' and hasattr(self,'media') else str(self.signals_dir / app_id) for app_id in APP_IDS},
            "heartbeatIntervalSeconds": HEARTBEAT_INTERVAL_SECONDS,
            "heartbeatTimeoutSeconds": HEARTBEAT_TIMEOUT_SECONDS,
        }


    def create_batch(self) -> dict[str, Any]:
        batch_id = "batch-" + now_local().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        created_at = timestamp()
        with self._transaction() as connection:
            connection.execute("INSERT INTO batches (id, status, created_at) VALUES (?, 'draft', ?)", (batch_id, created_at))
            connection.executemany(
                "INSERT INTO batch_apps (batch_id, app_id, status) VALUES (?, ?, 'not_uploaded')",
                [(batch_id, app_id) for app_id in APP_IDS],
            )
            self._log(connection, f"已创建商品任务 {batch_id}", scope=batch_id)
        return {"batchId": batch_id, "status": "draft", "createdAt": created_at}
























    def advance_queue(self, at: datetime | None = None) -> None:
        at = at or now_local()
        owner = self.cloud_imports.account_id()
        if getattr(self, "auto_shutdown", None) and self.auto_shutdown.requested:
            return
        if not owner:
            return
        with self._lock:
            if hasattr(self,'media') and self.media.busy():
                return
            from bulk_publish import cleanup_signals, resume_pending
            cleanup_signals(self)
            with self._transaction() as connection:
                resume_pending(self,connection,owner)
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
                        """SELECT q.run_date, q.batch_id, q.status,COALESCE(chosen.priority,0) AS priority FROM night_queue q JOIN link_products p ON p.batch_id=q.batch_id
                        LEFT JOIN (SELECT i.product_id,MAX(b.sequence) AS priority,MIN(b.position) AS position
                            FROM bulk_publish_intents b JOIN transfer_items i ON i.id=b.item_id AND i.owner=b.owner AND i.generation=b.generation
                            WHERE b.status IN ('pending','queued') AND i.deleted=0 GROUP BY i.product_id) chosen ON chosen.product_id=p.id
                        WHERE q.status IN ('queued', 'running') AND json_extract(p.document, '$.ownerId')=?
                        ORDER BY COALESCE(chosen.priority,0) DESC,chosen.position,q.run_date,q.position LIMIT 1""", (owner,)
                    ).fetchone()
                    if not item:
                        return
                    pending_priority = connection.execute("""SELECT MAX(b.sequence) FROM bulk_publish_intents b
                        JOIN transfer_items i ON i.id=b.item_id AND i.owner=b.owner AND i.generation=b.generation
                        LEFT JOIN link_products p ON p.id=i.product_id LEFT JOIN media_products m ON m.product=p.id
                        WHERE b.owner=? AND b.status='pending' AND i.deleted=0
                        AND i.status IN ('queued','collecting','downloading','preparing','ready','duplicate')
                        AND COALESCE(m.state,'available')!='restore_failed'
                        AND (i.product_id='' OR p.state IN ('draft','confirmed','queued'))""",(owner,)).fetchone()[0]
                    if pending_priority and pending_priority > item['priority']:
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
            product_owner = connection.execute("SELECT document FROM link_products WHERE batch_id=?", (run["batch_id"],)).fetchone()
            if not product_owner or json.loads(product_owner[0]).get("ownerId") != self.cloud_imports.account_id():
                return {"action":"skip", "reason":"account_not_connected"}
            app = connection.execute("SELECT material_path, validation_json, publish_options FROM batch_apps WHERE batch_id = ? AND app_id = ?", (run["batch_id"], app_id)).fetchone()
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
        self.auto_shutdown.tick()
        if self.auto_shutdown.requested:
            return
        self.media.kick()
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

    def _retry_waiting_signal(self, at: datetime, force: bool = False, manual_run_id: str = "") -> None:
        with self._transaction() as connection:
            run = connection.execute("SELECT r.* FROM runs r JOIN service_state s ON s.active_run_id = r.id WHERE s.id = 1").fetchone()
            if manual_run_id:
                if not run or run['id']!=manual_run_id or run['claimed_at'] or run['status'] not in ('waiting_claim','timeout_waiting_exit'):
                    raise APIError(409, "任务状态已变化，请刷新记录")
            elif not run or run["status"] != "waiting_claim" or run["signal_retries"] >= MAX_SIGNAL_RETRIES:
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
            retries = 0 if manual_run_id else run["signal_retries"] + 1
            connection.execute("UPDATE runs SET trigger_file = ?, last_signal_at = ?, signal_retries = ?,status='waiting_claim' WHERE id = ?", (name, at.isoformat(timespec="seconds"), retries, run["id"]))
            if manual_run_id:
                connection.execute("UPDATE batch_apps SET status='waiting' WHERE batch_id=? AND app_id=?", (run['batch_id'],run['app_id']))
                self._log(connection, "已手动通知上架助手", scope=run['batch_id'], data={'runId':run['id']})
                return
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
        last = run["last_heartbeat_at"] or run["last_signal_at"] or run["created_at"]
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
                connection.execute("UPDATE link_products SET state='pending_verification',message='发布回报中断，请核实店铺' WHERE batch_id=? AND state='publishing'", (run["batch_id"],))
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






    def flow_errors(self, limit: int = 200) -> list[dict[str, Any]]:
        owner = self.cloud_imports.account_id()
        if not owner:
            return []
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT e.*, p.document FROM events e
                   JOIN link_products p ON p.batch_id = e.scope
                   WHERE e.level = 'error' AND EXISTS (
                     SELECT 1 FROM transfer_items i WHERE i.product_id = p.id AND i.owner = ?)
                   ORDER BY e.id DESC LIMIT ?""", (owner, limit)
            ).fetchall()
        return [{"createdAt": row["created_at"], "scope": row["scope"], "message": row["message"],
                 "productTitle": json_load(row["document"], {}).get("title", ""),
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
        if getattr(self, "auto_shutdown", None):
            with self._lock:
                self.auto_shutdown.cancel("软件已退出，已取消自动关机")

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


from phonecase_ui import PAGE




class Handler(BaseHTTPRequestHandler):
    # Keep HTTP input unbuffered to support predictable shutdown.
    #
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
            if parsed_origin.scheme != "http" or parsed_origin.hostname not in ("127.0.0.1", "localhost", "::1") or parsed_origin.port != self.server.server_port:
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
                self._check_loopback()
                self._json(200, self.scheduler.transfer.state())
            elif parsed.path == "/api/v1/errors":
                self._check_loopback()
                raw_limit = parse_qs(parsed.query).get("limit", ["200"])[0]
                if not raw_limit.isdigit() or not 1 <= int(raw_limit) <= 500:
                    raise APIError(400, "limit 必须在 1 到 500 之间")
                self._json(200, {"events": self.scheduler.flow_errors(int(raw_limit))})
            elif parsed.path == "/api/v1/health":
                self._json(200, self.server.health())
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

    def do_PUT(self):
        self._json(404, {"error": "接口不存在"})

    def do_DELETE(self):
        self._json(404, {"error": "接口不存在"})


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
    return Path(base) / "JinanHengdongPhonecaseTransfer"


def main() -> None:
    parser = argparse.ArgumentParser(description=SERVICE_NAME)
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅限本机")
    parser.add_argument("--port", type=int, default=8788)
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
