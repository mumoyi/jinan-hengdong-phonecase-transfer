"""用第三方软件「抖悟空」采集：把链接填进它的窗口，点开始，等它导出，再把导出的文件夹转成任务结果。

抖悟空导出结构：
  <商品名>/SKU图/SKU图_1_<规格名>.jpg  主图/主图_1.jpg  详情图/详情图_1.jpg  视频/…  商品信息汇总.xlsx
商品信息汇总.xlsx 里「尺码规格信息」是每个规格组合一行，相同的值用合并单元格，读的时候要往下填。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import traceback
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image

from app.config import MEDIA_DIR

SUMMARY = "商品信息汇总.xlsx"
DONE_DIR = "已处理"
WINDOW_WORDS = ("抖悟空", "抓取助手")
EXPORT_TIMEOUT = 5 * 60
# 抖悟空每张图之间隔 2～5 秒下载，目录这么久不动才算导完
SETTLE_SECONDS = 8

_NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
_SEQ_RE = re.compile(r"_(\d+)(?:_|$)")


# ---------- 解析导出 ----------


@dataclass
class Export:
    title: str = ""
    base: dict[str, str] = field(default_factory=dict)
    params: list[tuple[str, str]] = field(default_factory=list)
    prices: dict | None = None
    skus: list[tuple[str, Path]] = field(default_factory=list)
    main: list[Path] = field(default_factory=list)
    detail: list[Path] = field(default_factory=list)


def _col_index(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _split_ref(ref: str) -> tuple[int, int]:
    return int(re.search(r"\d+", ref).group(0)) - 1, _col_index(ref)


def _read_sheets(path: Path) -> dict[str, list[list[str]]]:
    """xlsx → {表名: 二维表}。合并单元格按左上角的值填满。"""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")))
        rels = {
            r.get("Id"): r.get("Target")
            for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        }
        sheets: dict[str, list[list[str]]] = {}
        for sheet in ET.fromstring(z.read("xl/workbook.xml")).find("m:sheets", _NS):
            target = rels[sheet.get(f"{{{_NS['r']}}}id")].lstrip("/")
            target = target if target.startswith("xl/") else "xl/" + target
            root = ET.fromstring(z.read(target))
            grid: dict[tuple[int, int], str] = {}
            for row in root.find("m:sheetData", _NS).findall("m:row", _NS):
                for cell in row.findall("m:c", _NS):
                    kind = cell.get("t")
                    value = cell.find("m:v", _NS)
                    if kind == "s" and value is not None:
                        text = shared[int(value.text)]
                    elif kind == "inlineStr":
                        text = "".join(t.text or "" for t in cell.iter(f"{{{_NS['m']}}}t"))
                    else:
                        text = value.text if value is not None and value.text else ""
                    grid[_split_ref(cell.get("r"))] = text.strip()
            for merge in root.iter(f"{{{_NS['m']}}}mergeCell"):
                start, _, end = merge.get("ref").partition(":")
                (r1, c1), (r2, c2) = _split_ref(start), _split_ref(end or start)
                top = grid.get((r1, c1), "")
                for r in range(r1, r2 + 1):
                    for c in range(c1, c2 + 1):
                        grid.setdefault((r, c), top)
                        if not grid[(r, c)]:
                            grid[(r, c)] = top
            if not grid:
                sheets[sheet.get("name")] = []
                continue
            rows = max(r for r, _ in grid) + 1
            cols = max(c for _, c in grid) + 1
            sheets[sheet.get("name")] = [[grid.get((r, c), "") for c in range(cols)] for r in range(rows)]
    return sheets


def _pairs(table: list[list[str]]) -> list[tuple[str, str]]:
    return [(row[0], row[1]) for row in table if len(row) >= 2 and row[0] and row[1]]


def _fmt_price(text: str) -> str:
    text = text.replace("¥", "").replace("￥", "").strip()
    # 抖悟空没取到价格时填「N/A」
    if text.upper() in ("N/A", "NA", "-", "--", "无"):
        return ""
    try:
        return f"{float(text):.2f}".rstrip("0").rstrip(".")
    except ValueError:
        return text


def _prices(table: list[list[str]]) -> dict | None:
    """表头最后一列是价格，前面每列一个规格维度。"""
    if len(table) < 2:
        return None
    header = table[0]
    price_col = next((i for i in range(len(header) - 1, -1, -1) if "价" in header[i]), None)
    if price_col is None:
        return None
    dims = [i for i, name in enumerate(header) if name and i != price_col]
    rows = []
    for line in table[1:]:
        specs = [line[i] if i < len(line) else "" for i in dims]
        if not any(specs):
            continue
        price = line[price_col] if price_col < len(line) else ""
        rows.append({"specs": specs, "price": _fmt_price(price), "stock": ""})
    if not rows:
        return None
    return {"dims": [header[i] for i in dims], "rows": rows}


def _seq(path: Path) -> int:
    match = _SEQ_RE.search(path.stem)
    return int(match.group(1)) if match else 0


def _images(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    files = [p for p in folder.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif")]
    return sorted(files, key=lambda p: (_seq(p), p.name))


def parse_export(folder: Path) -> Export:
    sheets = _read_sheets(folder / SUMMARY)
    out = Export()
    base = dict(_pairs(sheets.get("商品基础信息", [])))
    out.base = base
    out.title = base.get("商品名称", "") or folder.name
    out.params = _pairs(sheets.get("参数信息", []))
    for key in ("商品ID", "类目", "店铺名", "店铺评分"):
        if base.get(key):
            out.params.append((key, base[key].rstrip(">")))
    out.prices = _prices(sheets.get("尺码规格信息", []))

    # 文件名里的「/」被抖悟空换成了「_」，能对回规格表里的原名就用原名
    originals = {}
    if out.prices:
        for row in out.prices["rows"]:
            name = row["specs"][0]
            originals.setdefault(re.sub(r'[\\/:*?"<>|]', "_", name), name)
    for path in _images(folder / "SKU图"):
        name = re.sub(r"^SKU图_\d+_?", "", path.stem) or path.stem
        out.skus.append((originals.get(name, name), path))
    out.main = _images(folder / "主图")
    out.detail = _images(folder / "详情图")
    return out


# ---------- 等导出 ----------


def output_dir() -> Path:
    """抖悟空的保存目录。agent-config.json 里填 dwk_output_dir 可以改；默认是它自己所在的桌面文件夹。"""
    cfg_path = os.environ.get("AGENT_CONFIG")
    if cfg_path and Path(cfg_path).is_file():
        try:
            custom = json.loads(Path(cfg_path).read_text(encoding="utf-8")).get("dwk_output_dir")
            if custom:
                return Path(custom)
        except (OSError, ValueError):
            pass
    return Path.home() / "Desktop" / "抖悟空v2.8.2"


def _exports(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return [p for p in root.iterdir() if p.is_dir() and p.name != DONE_DIR and (p / SUMMARY).is_file()]


def _tree_state(folder: Path) -> tuple:
    files = [p for p in folder.rglob("*") if p.is_file()]
    return tuple(sorted((str(p), p.stat().st_size) for p in files))


def snapshot(root: Path) -> set[str]:
    return {p.name for p in _exports(root)}


def wait_export(
    root: Path, before: set[str], since: float, log, timeout: float | None = None, poll: float = 2.0
) -> Path | None:
    """等提交后新出现（或汇总表被重写）的导出文件夹，文件不再变化再返回。"""
    deadline = time.monotonic() + (EXPORT_TIMEOUT if timeout is None else timeout)
    folder: Path | None = None
    state = None
    stable_since = 0.0
    while time.monotonic() < deadline:
        if folder is None:
            fresh = [
                p for p in _exports(root) if p.name not in before or (p / SUMMARY).stat().st_mtime >= since - 2
            ]
            if fresh:
                folder = max(fresh, key=lambda p: (p / SUMMARY).stat().st_mtime)
                log(f"抖悟空导出到 {folder.name}")
        if folder is not None:
            now_state = _tree_state(folder)
            if now_state != state:
                state = now_state
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= SETTLE_SECONDS:
                return folder
        time.sleep(poll)
    return None


def archive_export(folder: Path, task_id: int) -> None:
    """处理过的移到「已处理」，同一个商品再采时不会拿到旧文件。"""
    done = folder.parent / DONE_DIR
    done.mkdir(exist_ok=True)
    target = done / f"{task_id}-{folder.name}"
    n = 2
    while target.exists():
        target = done / f"{task_id}-{folder.name}-{n}"
        n += 1
    shutil.move(str(folder), str(target))


# ---------- 操作抖悟空窗口（Windows） ----------


class DwkError(RuntimeError):
    def __init__(self, message: str, shot: Image.Image | None = None) -> None:
        super().__init__(message)
        self.shot = shot


class Window:
    """按标题找到抖悟空主窗口；界面不是原生控件，靠截图 OCR 找按钮再点。"""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.wt = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._dpi_aware()
        u = self.user32
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.GetForegroundWindow.restype = wintypes.HWND
        u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u.SetClipboardData.restype = wintypes.HANDLE
        u.OpenClipboard.argtypes = [wintypes.HWND]
        self.kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        self.kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        self.kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        self.kernel32.GlobalLock.restype = ctypes.c_void_p
        self.kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        self.hwnd = self._find()
        if not self.hwnd:
            raise DwkError("没找到抖悟空窗口，请在抓取机电脑上打开抖悟空并保持登录")

    def _dpi_aware(self) -> None:
        # 不声明的话高分屏下截图和点击坐标对不上
        try:
            self.user32.SetProcessDpiAwarenessContext(self.ctypes.c_void_p(-4))
        except Exception:  # noqa: BLE001
            try:
                self.ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:  # noqa: BLE001
                pass

    def _find(self):
        found = []
        proto = self.ctypes.WINFUNCTYPE(self.wt.BOOL, self.wt.HWND, self.wt.LPARAM)

        def each(hwnd, _lparam):
            if self.user32.IsWindowVisible(hwnd):
                buf = self.ctypes.create_unicode_buffer(256)
                self.user32.GetWindowTextW(hwnd, buf, 256)
                # 资源管理器里打开的「抖悟空v2.8.2」文件夹窗口不算
                if all(w in buf.value for w in WINDOW_WORDS):
                    r = self.wt.RECT()
                    self.user32.GetWindowRect(hwnd, self.ctypes.byref(r))
                    found.append(((r.right - r.left) * (r.bottom - r.top), hwnd, buf.value))
            return True

        self.user32.EnumWindows(proto(each), 0)
        # 同名的可能还有托盘、启动画面之类的小窗口，取最大的那个
        found.sort(key=lambda f: f[0], reverse=True)
        self.title = found[0][2] if found else ""
        return found[0][1] if found and found[0][0] > 200 * 200 else None

    def rect(self) -> tuple[int, int, int, int]:
        r = self.wt.RECT()
        self.user32.GetWindowRect(self.hwnd, self.ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    def activate(self) -> None:
        if self.user32.IsIconic(self.hwnd):
            self.user32.ShowWindow(self.hwnd, 9)  # SW_RESTORE
        # 后台进程直接 SetForegroundWindow 会被系统拒绝，先按一下 Alt
        self.user32.keybd_event(0x12, 0, 0, 0)
        self.user32.keybd_event(0x12, 0, 2, 0)
        self.user32.SetForegroundWindow(self.hwnd)
        time.sleep(0.4)

    def shot(self) -> Image.Image:
        """先让窗口自己画到内存里（被别的窗口挡住也能截到），截出来全黑再退回屏幕截图。"""
        try:
            img = self._print_window()
            lo, hi = img.convert("L").getextrema()
            if hi > 16:
                return img
        except Exception:  # noqa: BLE001
            pass
        from PIL import ImageGrab

        return ImageGrab.grab(bbox=self.rect(), all_screens=True).convert("RGB")

    def _print_window(self) -> Image.Image:
        ctypes, wt = self.ctypes, self.wt
        gdi32 = ctypes.WinDLL("gdi32")
        u = self.user32
        u.GetWindowDC.argtypes = [wt.HWND]
        u.GetWindowDC.restype = wt.HDC
        u.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        u.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
        gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
        gdi32.CreateCompatibleDC.restype = wt.HDC
        gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
        gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        gdi32.SelectObject.restype = wt.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
        gdi32.DeleteDC.argtypes = [wt.HDC]

        class BitmapInfoHeader(ctypes.Structure):
            _fields_ = [
                ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD),
            ]

        gdi32.GetDIBits.argtypes = [
            wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.POINTER(BitmapInfoHeader), wt.UINT
        ]
        left, top, right, bottom = self.rect()
        width, height = right - left, bottom - top
        window_dc = u.GetWindowDC(self.hwnd)
        mem_dc = gdi32.CreateCompatibleDC(window_dc)
        bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
        old = gdi32.SelectObject(mem_dc, bitmap)
        try:
            u.PrintWindow(self.hwnd, mem_dc, 2)  # PW_RENDERFULLCONTENT
            header = BitmapInfoHeader(biSize=40, biWidth=width, biHeight=-height, biPlanes=1, biBitCount=32)
            buf = ctypes.create_string_buffer(width * height * 4)
            gdi32.GetDIBits(mem_dc, bitmap, 0, height, buf, ctypes.byref(header), 0)
        finally:
            gdi32.SelectObject(mem_dc, old)
            gdi32.DeleteObject(bitmap)
            gdi32.DeleteDC(mem_dc)
            u.ReleaseDC(self.hwnd, window_dc)
        return Image.frombuffer("RGB", (width, height), buf, "raw", "BGRX", 0, 1)

    def describe(self) -> str:
        fg = self.user32.GetForegroundWindow() == self.hwnd
        return f"窗口「{self.title}」位置 {self.rect()}，{'在最前面' if fg else '不在最前面'}，{'最小化' if self.user32.IsIconic(self.hwnd) else '未最小化'}"

    def click(self, x: int, y: int) -> None:
        left, top, _, _ = self.rect()
        self.user32.SetCursorPos(left + int(x), top + int(y))
        time.sleep(0.05)
        self.user32.mouse_event(0x0002, 0, 0, 0, 0)  # 左键按下
        self.user32.mouse_event(0x0004, 0, 0, 0, 0)  # 左键抬起
        time.sleep(0.3)

    def hotkey(self, key: str) -> None:
        vk = ord(key.upper())
        self.user32.keybd_event(0x11, 0, 0, 0)
        self.user32.keybd_event(vk, 0, 0, 0)
        self.user32.keybd_event(vk, 0, 2, 0)
        self.user32.keybd_event(0x11, 0, 2, 0)
        time.sleep(0.2)

    def set_clipboard(self, text: str) -> None:
        data = (text + "\0").encode("utf-16-le")
        handle = self.kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        pointer = self.kernel32.GlobalLock(handle)
        self.ctypes.memmove(pointer, data, len(data))
        self.kernel32.GlobalUnlock(handle)
        for _ in range(10):
            if self.user32.OpenClipboard(None):
                break
            time.sleep(0.1)
        else:
            raise DwkError("剪贴板被占用，没法把链接填进抖悟空")
        try:
            self.user32.EmptyClipboard()
            self.user32.SetClipboardData(13, handle)  # CF_UNICODETEXT
        finally:
            self.user32.CloseClipboard()


def _find_text(items, *words):
    for it in items:
        text = re.sub(r"\s+", "", it.text or "")
        if any(w in text for w in words):
            return it
    return None


def _blob(items) -> str:
    return "".join(re.sub(r"\s+", "", it.text or "") for it in items)


def submit(url: str, log) -> Window:
    """把链接填进抖悟空、点「开始批量下载」。"""
    from app.phone.ocr import recognize

    win = Window()
    win.activate()
    shot = win.shot()
    items = recognize(shot)
    blob = _blob(items)
    if "未登录" in blob or "请登录" in blob or "已过期" in blob or "未激活" in blob:
        raise DwkError("抖悟空没有登录或卡密已到期", shot)
    start = _find_text(items, "开始批量下载", "开始")
    label = _find_text(items, "商品链接")
    below = _find_text(items, "保存目录")
    if start is None or label is None:
        seen = "、".join(re.sub(r"\s+", "", it.text or "") for it in items) or "什么字都没认出"
        raise DwkError(
            f"抖悟空窗口里没认出「商品链接」「开始批量下载」。{win.describe()}，截图 {shot.size}，认出：{seen}",
            shot,
        )
    # 链接框在「商品链接/ID」和「保存目录」之间；点框的上半部分，避开右下角的「清空」按钮。
    # 不点「清空」：它是红底白字的小按钮，OCR 常只认出一个「清」；全选再粘贴一样能换掉旧链接
    bottom = below.y1 if below is not None else label.y2 + 120
    box_y = label.y2 + max(12, (bottom - label.y2) // 4)
    win.click(shot.width // 2, box_y)
    win.set_clipboard(url)
    win.hotkey("a")
    win.hotkey("v")
    time.sleep(0.3)
    key = url.rstrip("/").rsplit("/", 1)[-1][:8]
    if key and key not in _blob(recognize(win.shot())):
        log("填完链接没在抖悟空里认出来，照样点开始")
    win.click(start.cx, start.cy)
    log("已在抖悟空里提交，等它导出")
    return win


# ---------- 任务 ----------


def _save_image(src: Path, dest: Path, fmt: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as img:
        img = img.convert("RGB")
        if fmt == "PNG":
            img.save(dest, "PNG")
        else:
            img.save(dest, "JPEG", quality=92)


def apply_export(session, task, export: Export) -> None:
    from app.models import PageImage, Sku

    task.title = export.title[:512] or None
    task.params_json = json.dumps(export.params, ensure_ascii=False) if export.params else None
    task.prices_json = json.dumps(export.prices, ensure_ascii=False) if export.prices else None
    task.skus.clear()
    task.page_images.clear()
    session.flush()
    for order, (name, path) in enumerate(export.skus):
        rel = f"skus/{task.id}/{order:02d}.png"
        _save_image(path, MEDIA_DIR / rel, "PNG")
        session.add(Sku(task_id=task.id, name=name[:120], image_path=rel, sort_order=order))
    order = 0
    for kind, files in (("main", export.main), ("detail", export.detail)):
        for index, path in enumerate(files):
            rel = f"tasks/{task.id}/{kind}/{index:02d}.jpg"
            _save_image(path, MEDIA_DIR / rel, "JPEG")
            session.add(PageImage(task_id=task.id, kind=kind, image_path=rel, sort_order=order))
            order += 1
    task.sku_count = len(export.skus)


def _save_debug_image(img: Image.Image, session, task) -> None:
    try:
        rel = f"debug/{task.id}.png"
        (MEDIA_DIR / rel).parent.mkdir(parents=True, exist_ok=True)
        img.save(MEDIA_DIR / rel, "PNG")
        task.debug_image_path = rel
        session.commit()
    except Exception:  # noqa: BLE001
        pass


def _save_window_debug(win: Window | None, session, task) -> None:
    if win is None:
        return
    try:
        img = win.shot()
    except Exception:  # noqa: BLE001
        return
    _save_debug_image(img, session, task)


def run_task(task_id: int) -> None:
    from app.db import SessionLocal
    from app.models import Task, utcnow
    from app.phone.douyin import _fail, _log

    session = SessionLocal()
    win: Window | None = None
    try:
        task = session.get(Task, task_id)
        if not task:
            return
        task.status = "running"
        task.started_at = utcnow()
        task.error_message = None
        session.commit()
        log = lambda msg: _log(session, task, msg)  # noqa: E731
        if sys.platform != "win32":
            _fail(session, task, "抖悟空只能在 Windows 抓取机上用")
            return
        root = output_dir()
        if not root.is_dir():
            _fail(session, task, f"没找到抖悟空的保存目录 {root}，请在 agent-config.json 里填 dwk_output_dir")
            return
        log(f"用抖悟空采集 {task.source_url}")
        before = snapshot(root)
        started = time.time()
        try:
            win = submit(task.source_url, log)
        except DwkError as exc:
            if exc.shot is not None:
                _save_debug_image(exc.shot, session, task)
            _fail(session, task, str(exc))
            return
        folder = wait_export(root, before, started, log)
        if folder is None:
            _save_window_debug(win, session, task)
            _fail(session, task, f"抖悟空 {EXPORT_TIMEOUT // 60} 分钟内没有导出，详情看截图")
            return
        export = parse_export(folder)
        if not export.skus and not export.main:
            _save_window_debug(win, session, task)
            _fail(session, task, "抖悟空导出的文件夹里没有图片，请在抖悟空里勾选主图、详情、SKU")
            return
        apply_export(session, task, export)
        if export.prices is None:
            log("抖悟空没导出规格价格，请在抖悟空里选「完整导出（含类目和SKU价格）」")
        elif not any(r["price"] for r in export.prices["rows"]):
            log("抖悟空这次没取到价格（表里全是 N/A），规格组合照样记下")
        task.status = "success"
        task.finished_at = utcnow()
        task.error_message = None
        rows = len(export.prices["rows"]) if export.prices else 0
        log(
            f"完成：SKU {len(export.skus)} 个，主图 {len(export.main)} 张，详情图 {len(export.detail)} 张，"
            f"参数 {len(export.params)} 项，价格 {rows} 行"
        )
        session.commit()
        try:
            archive_export(folder, task.id)
        except OSError as exc:
            log(f"导出文件夹没能移到「{DONE_DIR}」：{exc}")
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        task = session.get(Task, task_id)
        if task:
            _save_window_debug(win, session, task)
            _fail(session, task, f"采集异常：{exc}\n{traceback.format_exc()}")
        else:
            raise
    finally:
        session.close()
