"""打开抖音商城商品页、进入规格面板、采集 SKU 卡片。"""

from __future__ import annotations

import json
import re
import threading
import time
import traceback

from PIL import Image

from app.config import MEDIA_DIR, OCR_POLL_INTERVAL, PRODUCT_PAGE_TIMEOUT, SKU_PANEL_TIMEOUT
from app.db import SessionLocal
from app.models import PageImage, Sku, Task, utcnow
from app.web.page_scrape import scrape_product_page
from app.phone.adb import Phone
from app.phone.ocr import OcrItem, recognize
from app.phone.mimo import read_screen, read_viewer_caption
from app.phone.sku_capture import (
    SkuCrop,
    clean_title,
    spec_section_count,
    crop_viewer_image,
    expected_sku_count,
    is_sku_row_text,
    list_title_rows,
    mode_toggle,
    SECTION_COUNT_RE,
    section_title_count,
    thumb_click_point,
)

PRODUCT_HINTS = (
    r"共\s*\d+\s*款",
    r"现在下单",
    r"立即购买",
    r"立即下单",
    r"券后价",
    r"加入购物车",
    r"抖音商城",
    r"抖音旗舰",
    r"退货包邮",
    r"7天无理由",
)

PANEL_HINTS = (
    r"颜色分类",
    r"包装规格",
    r"规格[（(]",
    r"总容量",
    r"请填写地址",
    r"请选规格",
    r"选择规格",
    r"小图",
    r"大图",
    r"已选",
)

BUY_TEXTS = ("现在下单", "立即购买", "立即下单", "马上抢", "领券抢购", "立即抢购", "领券购买", "去购买")
# 底栏购买按钮上可能出现的字；不同手机、不同版本的抖音写法不一样（「享运费险领券抢购」「券后价¥48」）
BUY_BUTTON_WORDS = ("下单", "购买", "抢购", "马上抢", "领券")
SKU_ROW_RE = re.compile(r"共\s*\d+\s*款")

NETWORK_ERROR_HINTS = (
    r"网络异常",
    r"网络不给力",
    r"网络连接失败",
    r"网络错误",
    r"请检查网络",
    r"网络出错",
    r"无网络连接",
)
NETWORK_RETRIES = 2


class NetworkError(RuntimeError):
    pass


def _check_network(items: list[OcrItem]) -> None:
    if _matches_any(_joined_text(items), NETWORK_ERROR_HINTS):
        raise NetworkError("抖音提示网络异常")


def recover_douyin(phone: Phone, log) -> None:
    """杀掉抖音重开，在首页刷几个视频点赞，再回到采集。"""
    log("网络异常：强制结束抖音并重新打开")
    phone.force_stop_douyin()
    time.sleep(1.5)
    phone.launch_douyin()
    time.sleep(8)
    w, h = phone.screen_size()
    for i in range(3):
        # 双击视频中间点赞
        phone.double_click(w // 2, int(h * 0.45))
        log(f"首页第 {i + 1} 个视频已点赞")
        time.sleep(2.5)
        phone.swipe(w // 2, int(h * 0.75), w // 2, int(h * 0.25), 300)
        time.sleep(3)
    log("重新进入采集")


def _log(session, task: Task, msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')}  {msg}"
    task.log_text = (task.log_text or "") + line + "\n"
    session.add(task)
    session.commit()
    try:
        print(f"[task {task.id}] {msg}", flush=True)
    except (OSError, ValueError):
        # Windows 下启动器的输出管道断开时 print 会抛 Errno 22，日志已进库，不能因此判任务失败
        pass


def _save_debug(phone: Phone, task: Task, session) -> None:
    img = phone.last_screenshot or phone.screenshot()
    rel = f"debug/{task.id}.png"
    path = MEDIA_DIR / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG")
    task.debug_image_path = rel
    session.add(task)
    session.commit()


def _joined_text(items: list[OcrItem]) -> str:
    return "\n".join(it.text for it in items)


def _matches_any(blob: str, patterns: tuple[str, ...]) -> bool:
    return any(re.search(p, blob) for p in patterns)


def wait_product_page(phone: Phone, timeout: float = PRODUCT_PAGE_TIMEOUT) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        img = phone.screenshot()
        items = recognize(img)
        blob = _joined_text(items)
        if _matches_any(blob, PRODUCT_HINTS):
            return True
        _check_network(items)
        time.sleep(OCR_POLL_INTERVAL)
    return False


def _click_ocr(phone: Phone, img: Image.Image, items: list[OcrItem], *needles: str) -> bool:
    for it in items:
        for n in needles:
            if n in it.text.replace(" ", ""):
                phone.click(it.cx, it.cy, img)
                return True
    return False


def _click_sku_row(phone: Phone, img: Image.Image, items: list[OcrItem]) -> bool:
    for it in items:
        if SKU_ROW_RE.search(it.text):
            phone.click(it.cx, it.cy, img)
            return True
    return False


def _buy_button(items: list[OcrItem], width: int, height: int) -> OcrItem | None:
    """底栏右侧的购买按钮。只看屏幕最下面一截、右半边，免得点到页面中间的同名文字。"""
    for it in sorted(items, key=lambda item: -item.y1):
        if it.y1 < height * 0.86 or it.cx < width * 0.45:
            continue
        if any(w in it.text.replace(" ", "") for w in BUY_BUTTON_WORDS):
            return it
    return None


def _wait_panel(phone: Phone, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        items = recognize(phone.screenshot())
        if _panel_open(items):
            return True
        _check_network(items)
        time.sleep(OCR_POLL_INTERVAL)
    return False


def open_sku_panel(phone: Phone, timeout: float = SKU_PANEL_TIMEOUT, log=None) -> bool:
    say = log or (lambda _msg: None)
    img = phone.last_screenshot or phone.screenshot()
    items = recognize(img)
    if _panel_open(items):
        return True
    w, h = img.size

    def by_ocr_button() -> bool:
        it = _buy_button(items, w, h)
        if not it:
            return False
        phone.click(it.cx, it.cy, img)
        return True

    def by_u2_text() -> bool:
        return phone.click_text_u2(*BUY_TEXTS, timeout=1.0)

    def by_sku_row() -> bool:
        return _click_sku_row(phone, img, items)

    def by_corner() -> bool:
        # 底栏右侧购买按钮的相对位置兜底
        phone.click(int(w * 0.78), int(h * 0.95), img)
        return True

    # 一种点法点了没反应就换下一种，每种都确认面板真的出来了
    wait = max(4.0, timeout / 3)
    for name, attempt in (("底部购买按钮", by_ocr_button), ("购买按钮文字", by_u2_text),
                          ("「共N款」", by_sku_row), ("底栏右侧", by_corner)):
        if not attempt():
            continue
        if _wait_panel(phone, wait):
            return True
        say(f"点{name}没打开规格面板，换一种点法")
        img = phone.screenshot()
        items = recognize(img)
        if _panel_open(items):
            return True
        if not _matches_any(_joined_text(items), PRODUCT_HINTS):
            # 点到别的页面去了，退回商品页再试
            phone.back()
            time.sleep(0.8)
            img = phone.screenshot()
            items = recognize(img)
    return False


def _swipe_list(phone: Phone, img: Image.Image, short: bool = False) -> None:
    w, h = img.size
    if short:
        phone.swipe(int(w * 0.5), int(h * 0.70), int(w * 0.5), int(h * 0.58), 280, img)
    else:
        phone.swipe(int(w * 0.5), int(h * 0.74), int(w * 0.5), int(h * 0.52), 360, img)
    time.sleep(0.8)


def _page_numbers(text: str) -> tuple[int, int] | None:
    """大图顶部单独一块的页码「3/11」。标题里的「100g*4/10/20瓶」不算。"""
    match = re.fullmatch(r"\W*(\d{1,3})/(\d{1,3})\W*", text.replace(" ", ""))
    if not match:
        return None
    page, total = int(match.group(1)), int(match.group(2))
    if not 1 <= page <= total:
        return None
    return page, total


def _page_label(items: list[OcrItem], height: int) -> str:
    limit = max(80, int(height * 0.22))
    for it in items:
        if it.y1 > limit:
            continue
        pair = _page_numbers(it.text)
        if pair:
            return f"{pair[0]}/{pair[1]}"
    return ""


def _in_image_viewer(items: list[OcrItem], height: int = 0) -> bool:
    blob = _joined_text(items)
    if "滑动查看规格" in blob:
        return True
    if _page_label(items, height or 2400):
        return True
    if any(k in blob for k in ("颜色分类", "包装规格", "加入购物车", "请填写地址", "请选择规格", "大图", "小图")):
        return False
    # 商品页底栏（进店、客服、购买按钮）在，就不是大图页
    if "进店" in blob and "客服" in blob:
        return False
    max_y = max((it.y2 for it in items), default=0)
    # 大图底部是一整句规格名；商品页参数栏里「款式」这种两个字的标签不算
    bottom = [
        it
        for it in items
        if max_y and it.y1 > max_y * 0.72 and ("【" in it.text or "款" in it.text) and len(clean_title(it.text)) >= 4
    ]
    return 1 <= len(bottom) <= 3


def _panel_open(items: list[OcrItem]) -> bool:
    if _in_image_viewer(items):
        return False
    blob = _joined_text(items)
    if any(k in blob for k in ("包装规格", "颜色分类", "规格（", "规格(", "大图", "小图")):
        return True
    return _matches_any(blob, PANEL_HINTS)


def _viewer_open(items: list[OcrItem], height: int = 0) -> bool:
    return _in_image_viewer(items, height)


def ensure_small_list(phone: Phone, log) -> None:
    for _ in range(3):
        img = phone.screenshot()
        items = recognize(img)
        toggle = mode_toggle(items, img.width)
        if toggle and toggle[0] == "big":
            log("已是小图列表")
            return
        if toggle and toggle[0] == "small":
            log("切换到小图")
            phone.click(toggle[1], toggle[2], img)
            time.sleep(0.9)
            continue
        anchor = next(
            (
                it
                for it in items
                if any(k in clean_title(it.text) for k in ("颜色分类", "包装规格", "规格"))
            ),
            None,
        )
        if anchor:
            log("点击规格图切换按钮")
            phone.click(int(img.width * 0.90), anchor.cy, img)
            time.sleep(0.9)
            continue
        log("未找到小图切换按钮，按当前画面继续")
        return
    log("已尝试切换小图")


def _title_keys(title: str) -> list[str]:
    keys: list[str] = []
    match = re.search(r"【([^】]+)】", title)
    if match:
        keys.append(match.group(1))
        code = re.match(r"[A-Za-z0-9]+", match.group(1))
        if code:
            keys.append(code.group(0))
    keys.append(title[:8])
    return [k for k in keys if len(k) >= 2]


def _text_blob(items: list[OcrItem]) -> str:
    return re.sub(r"\s+", "", "".join(it.text for it in items))


def _blob_has_title(items: list[OcrItem], title: str) -> bool:
    blob = _text_blob(items)
    return any(key in blob for key in _title_keys(title))


def _select_row(phone: Phone, img: Image.Image, x: int, y: int, title: str) -> None:
    for dx in (int(img.width * 0.12), 0, int(img.width * 0.22)):
        phone.click(min(img.width - 8, max(8, x + dx)), y, img)
        time.sleep(0.4)
        panel = phone.screenshot()
        items = recognize(panel)
        blob = _text_blob(items)
        if "已选" in blob and _blob_has_title(items, title):
            return
        img = panel


def _settled_shot(phone: Phone, shot: Image.Image | None = None) -> Image.Image:
    """等大图打开动画停住，不翻页。"""
    current = shot or phone.screenshot()
    for _ in range(5):
        time.sleep(0.3)
        nxt = phone.screenshot()
        if _image_digest(current) == _image_digest(nxt):
            return nxt
        current = nxt
    return current


def _thumb_crop(img: Image.Image, x: int, y: int) -> Image.Image:
    side = max(36, int(img.width * 0.1))
    x1 = max(0, x - int(side * 0.55))
    y1 = max(0, y - side // 2)
    return img.crop((x1, y1, min(img.width, x1 + side), min(img.height, y1 + side)))


def _image_digest(img: Image.Image) -> bytes:
    return img.convert("L").resize((24, 24)).tobytes()


_SPEC_MARK = re.compile(r"\d+\s*(?:g|G|克|枚|包|罐|杯|盒|件|只)|[*×xX]\d+|【")


def _spec_like(title: str) -> bool:
    return _SPEC_MARK.search(title) is not None


def _title_on_list(title: str, ocr_rows: list[tuple[str, int, int]]) -> bool:
    if not ocr_rows:
        return True
    for ocr_title, _, _ in ocr_rows:
        if title == ocr_title or title in ocr_title or ocr_title in title:
            return True
    return False


def _on_product_page(shot: Image.Image) -> bool:
    items = recognize(shot)
    # 规格面板底部也有「立即购买」、顶部有「券后价」，面板还开着就不算回到商品页
    if _panel_open(items):
        return False
    return _matches_any(_joined_text(items), PRODUCT_HINTS)


def _list_floor(items: list[OcrItem], height: int) -> int:
    """只把颜色分类标题以上当成遮罩。右上角的大图/小图按钮不算。"""
    floor = 0
    header = _section_header(items)
    if header:
        floor = header.y2 + 8
    for it in items:
        # 只认面板上半部的提示，底部红色按钮也写着「请选择规格」
        if "请选择规格" in clean_title(it.text) and it.y2 < height * 0.5:
            floor = max(floor, it.y2 + 8)
    return floor


def _norm_title(text: str) -> str:
    """OCR 常把括号认成全角或半角，比较前统一掉。"""
    return clean_title(text).replace("（", "(").replace("）", ")").replace("【", "[").replace("】", "]").replace(" ", "")


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _match_row(items: list[OcrItem], title: str, floor: int) -> OcrItem | None:
    """在 floor 以下找这个规格所在的那一行文字。"""
    want = _norm_title(title)
    below = [(_norm_title(it.text), it) for it in items if it.cy > floor]
    # 先找整句对得上的行；没有就只认「被截断的同一行」：开头重合到短的那句末尾差 2 个字以内。
    # 规格之间常常只差数字（100g*4瓶 / 100g*20瓶），只比前几个字会点错行
    hit = next((it for text, it in below if text and (text in want or want in text)), None)
    if hit is None:
        best = 0
        for text, it in below:
            n = _common_prefix(text, want)
            if _truncated_same(text, want) and n > best:
                best, hit = n, it
    return hit


def _row_point(img: Image.Image, items: list[OcrItem], title: str, x: int, y: int) -> tuple[int, int] | None:
    floor = _list_floor(items, img.height)
    hit = _match_row(items, title, floor)
    if hit is not None:
        return thumb_click_point(img, hit.x1, hit.cy, max(12, hit.y2 - hit.y1))
    if y > floor:
        return x, y
    return None


def _still_on_list(shot: Image.Image) -> bool:
    """规格标题还在屏幕上，说明大图没有盖住列表。"""
    if _on_product_page(shot):
        return False
    items = recognize(shot)
    # 大图底部也有规格名，先认页码，避免把大图当成列表
    if _in_image_viewer(items, shot.height):
        return False
    rows = list_title_rows(items, shot.width, shot.height, shot)
    return len(rows) >= 2


def _aim_thumb(
    phone: Phone,
    img: Image.Image,
    x: int,
    y: int,
    title: str,
    ocr_rows: list[tuple[str, int, int]],
) -> tuple[Image.Image, int, int] | None:
    """点这一行标题左侧的缩略图。不用 MiMo 给的顶部预览坐标。"""
    fresh = phone.screenshot()
    items = recognize(fresh)
    floor = _list_floor(items, fresh.height)
    for ocr_title, ox, oy in ocr_rows:
        if oy <= floor:
            continue
        if ocr_title in title or title in ocr_title or title[:8] in ocr_title:
            return fresh, ox, oy
    safe = _row_point(fresh, items, title, x, y)
    if safe:
        return fresh, safe[0], safe[1]
    if y > max(floor, int(fresh.height * 0.34)):
        return fresh, x, y
    return None


def _capture_row(phone: Phone, img: Image.Image, x: int, y: int, title: str) -> tuple[Image.Image, bool] | None:
    """点列表缩略图。关掉面板或退回商品页不算打开。"""
    phone.click(x, y, img)
    time.sleep(0.7)
    shot = _settled_shot(phone)
    if _on_product_page(shot):
        return None
    if not _still_on_list(shot):
        return shot, True
    point = locate_thumb(shot, title)
    if not point:
        return None
    safe = _row_point(shot, recognize(shot), title, point[0], point[1])
    if not safe:
        return None
    phone.click(safe[0], safe[1], shot)
    time.sleep(0.7)
    shot = _settled_shot(phone)
    if _on_product_page(shot):
        return None
    if not _still_on_list(shot):
        return shot, True
    return None


def _back_to_panel(phone: Phone) -> bool:
    img = phone.screenshot()
    items = recognize(img)
    if _panel_open(items) or _still_on_list(img):
        return True
    if _on_product_page(img):
        return open_sku_panel(phone)
    phone.back()
    time.sleep(0.7)
    img = phone.screenshot()
    items = recognize(img)
    if _panel_open(items):
        return True
    if _on_product_page(img):
        return open_sku_panel(phone)
    return False


def _collect_open_viewer(title: str, shot: Image.Image) -> SkuCrop:
    image = crop_viewer_image(shot)
    return SkuCrop(name=title, image=image, box=(0, 0, image.width, image.height))


def _align_mimo_rows(
    model_rows: list[tuple[str, int, int]],
    ocr_rows: list[tuple[str, int, int]],
) -> list[tuple[str, int, int]]:
    """模型负责找行，标题尽量用屏幕上的原文。"""
    used: set[int] = set()
    aligned: list[tuple[str, int, int]] = []
    for title, x, y in model_rows:
        best: int | None = None
        best_d = 56
        for index, (ocr_title, ocr_x, ocr_y) in enumerate(ocr_rows):
            if index in used:
                continue
            dist = abs(ocr_y - y)
            if dist < best_d:
                best = index
                best_d = dist
        if best is None:
            aligned.append((title, x, y))
            continue
        used.add(best)
        ocr_title, ocr_x, ocr_y = ocr_rows[best]
        aligned.append((ocr_title, ocr_x, ocr_y))
    return aligned


def _page_pair(items: list[OcrItem], height: int) -> tuple[int, int] | None:
    limit = max(80, int(height * 0.28))
    for it in items:
        if it.y1 > limit:
            continue
        pair = _page_numbers(it.text)
        if pair:
            return pair
    return None


def _viewer_name(items: list[OcrItem], width: int, height: int) -> str:
    parts: list[str] = []
    for it in sorted(items, key=lambda item: (item.y1, item.x1)):
        if it.y1 < height * 0.70:
            continue
        if it.cx < width * 0.18 or it.cx > width * 0.82:
            continue
        text = clean_title(it.text)
        if not text or "滑动查看" in text:
            continue
        if re.fullmatch(r"\d+/\d+", text.replace(" ", "")):
            continue
        parts.append(text)
    return "".join(parts)


def _read_caption(shot: Image.Image) -> tuple[int | None, int | None, str]:
    items = recognize(shot)
    pair = _page_pair(items, shot.height)
    name = _viewer_name(items, shot.width, shot.height)
    if pair is None or len(name) < 4:
        page, total, mimo_name = read_viewer_caption(shot)
        if pair is None and page:
            pair = (page, total or 0)
        if len(name) < 4 and mimo_name:
            name = clean_title(mimo_name)
    if not pair:
        return None, None, name
    return pair[0], pair[1] or None, name


def _truncated_same(a: str, b: str) -> bool:
    """两句是同一句、只是短的那句尾巴被截断。a、b 已规范化。
    截断只会丢掉末尾的括号、字，不会丢数字：「小面包20g*10枚」和「小面包20g*16枚…」是两款。"""
    n = _common_prefix(a, b)
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    tail = short[n:]
    if n < 6 or len(tail) > 2 or re.search(r"\d", tail):
        return False
    # 断在数字中间（「…100g*4」对「…100g*40瓶」）也不算
    return not (n < len(long) and long[n].isdigit() and short[n - 1].isdigit())


def _same_spec(a: str, b: str) -> bool:
    na, nb = _norm_title(a), _norm_title(b)
    return na == nb or _truncated_same(na, nb)


def _match_saved_title(name: str, titles: list[str]) -> str:
    """大图底部的规格名对回小图列表里的标题。对不上又像规格名时用它自己，不硬套到相近的规格上。"""
    raw = clean_title(name)
    if not raw:
        return ""
    want = _norm_title(raw)
    norm = [(t, _norm_title(t)) for t in titles if t]
    for t, n in norm:
        if n == want:
            return t
    # 列表里的标题被截断（「…(混装62」），整句落在大图名字里：取最长的
    inside = [t for t, n in norm if len(n) >= 6 and n in want]
    if inside:
        return max(inside, key=len)
    # 大图名字被截断，只有唯一一个标题包含它才算
    holders = [t for t, n in norm if len(want) >= 6 and want in n]
    if len(holders) == 1:
        return holders[0]
    best, hit = 0, ""
    for t, n in norm:
        k = _common_prefix(n, want)
        if _truncated_same(n, want) and k > best:
            best, hit = k, t
    if hit:
        return hit
    # 【到手2支装】这类括号里的词，只有一个标题带它时才能当依据；「【整箱】」好几个都有，不能用
    for t, _n in norm:
        match = re.search(r"【([^】]{2,})】", t)
        if match and match.group(1) in raw and sum(match.group(1) in o for o, _ in norm) == 1:
            return t
    if _spec_like(raw) or "【" in raw or "款" in raw:
        return raw
    return ""


def _visible_titles(img: Image.Image) -> list[str]:
    items = recognize(img)
    # 认出「颜色分类（4）」时已确定在规格区，「透明-无支架」这类短名也要收。
    in_section = spec_section_count(items) is not None
    rows = [
        row[0]
        for row in list_title_rows(items, img.width, img.height, img)
        if in_section or _spec_like(row[0])
    ]
    read = read_screen(img)
    if read and read.skus:
        for title, _x, _y in read.skus:
            if is_sku_row_text(title) and (in_section or _spec_like(title)) and title not in rows:
                rows.append(title)
    return rows


def _collect_titles(phone: Phone, expect: int | None, log) -> list[str]:
    titles: list[str] = []
    seen: set[str] = set()
    stagnant = 0
    for _ in range(12):
        img = phone.screenshot()
        items = recognize(img)
        if expect is None:
            expect = spec_section_count(items) or expected_sku_count(items)
        added = 0
        for title in _visible_titles(img):
            if title in seen:
                continue
            seen.add(title)
            titles.append(title)
            added += 1
        if expect and len(titles) >= expect:
            break
        if added == 0:
            stagnant += 1
            if stagnant >= 2:
                break
        else:
            stagnant = 0
        _swipe_list(phone, img)
    log(f"小图标题采集完成，共 {len(titles)} 个")
    for index, title in enumerate(titles, start=1):
        log(f"标题 {index} {title}")
    return titles


def _scroll_list_up(phone: Phone, img: Image.Image) -> None:
    w, h = img.size
    phone.swipe(int(w * 0.5), int(h * 0.42), int(w * 0.5), int(h * 0.74), 320, img)
    time.sleep(0.6)


def _title_matches(text: str, title: str) -> bool:
    text = clean_title(text)
    title = clean_title(title)
    if not text or not title:
        return False
    if text in title or title in text or title[:6] in text or text[:6] in title:
        return True
    return any(len(key) >= 4 and (key in text or text in key) for key in _title_keys(title))


_SECTION_NAMES = ("颜色分类", "包装规格", "规格", "款式", "型号", "尺码", "口味", "颜色", "容量", "总容量")


def _section_header(items: list[OcrItem]) -> OcrItem | None:
    """规格区标题：「颜色分类」「包装规格」「规格（11）」「款式（3）」。只认面板左边的那一块。"""
    width = max((it.x2 for it in items), default=0)
    for it in sorted(items, key=lambda item: item.y1):
        if width and it.x1 > width * 0.2:
            continue
        text = clean_title(it.text)
        if "颜色分类" in text or "包装规格" in text:
            return it
        if SECTION_COUNT_RE.match(text) or text in _SECTION_NAMES:
            return it
        # 「口味分类（7）」「套餐类型(3)」这类商家自定义的名字
        if section_title_count(text) is not None:
            return it
    return None


def _section_header_y(items: list[OcrItem]) -> int | None:
    header = _section_header(items)
    return header.y1 if header else None


def _nothing_selected(items: list[OcrItem], height: int) -> bool:
    """底部按钮写着「请选择规格」= 一个规格都没选。选中后会变成「请填写地址」「立即购买」等。"""
    return any("请选择规格" in clean_title(it.text) and it.y1 > height * 0.75 for it in items)


def _row_selected(img: Image.Image, row: OcrItem) -> bool:
    """选中的规格行底色偏粉，没选中的偏灰。取文字正上方、行框以内的一条底色看红绿差。"""
    import numpy as np

    y1, y2 = max(0, row.y1 - 10), max(1, row.y1 - 3)
    band = np.asarray(img.convert("RGB").crop((row.x1, y1, row.x2, y2))).astype(np.int16)
    if band.size == 0:
        return False
    return float(band[..., 0].mean() - band[..., 1].mean()) > 5


def _title_row(items: list[OcrItem], title: str) -> OcrItem | None:
    return _match_row(items, title, _section_header_y(items) or 0)


PRICE_HINTS = ("券后价", "实付价", "到手价", "售价", "新人价", "活动价", "大促价", "¥", "￥")
# 面板顶部商品卡的价格行才带这些字，规格行只有「¥21.90」
CARD_PRICE_HINTS = ("券后价", "实付价", "到手价", "售价", "新人价", "活动价", "大促价")
ADDRESS_HINTS = ("新建地址", "收货人", "详细地址", "粘贴并识别")


def _price_anchor(items: list[OcrItem], header_y: int, hints: tuple[str, ...] = PRICE_HINTS) -> OcrItem | None:
    """面板顶部的价格行，大图就在它左边。"""
    for it in sorted(items, key=lambda item: item.y1):
        if it.y1 >= header_y:
            break
        if it.cx < 200:
            continue
        if any(k in it.text for k in hints):
            return it
    return None


def _preview_point(img: Image.Image, items: list[OcrItem]) -> tuple[int, int] | None:
    """面板左上角当前选中的大图，和价格同一行，在面板最左边。
    颜色分类标题正上方是发货、地址条，点到会打开新建地址。"""
    import numpy as np

    w, h = img.size
    header_y = _section_header_y(items)
    if header_y is None:
        # 规格区标题被滚出屏幕时，顶部商品卡还在，按「券后价/实付价」找
        header_y = int(h * 0.4)
        anchor = _price_anchor(items, header_y, CARD_PRICE_HINTS)
    else:
        anchor = _price_anchor(items, header_y)
    if anchor is None:
        return None
    half = int(h * 0.06)
    y1 = max(0, anchor.cy - half)
    y2 = min(header_y, anchor.cy + half)
    x1 = int(w * 0.02)
    x2 = min(int(w * 0.26), max(x1 + 20, anchor.x1 - 8))
    arr = np.array(img.convert("RGB")).astype(np.int16)
    band = arr[y1:y2, x1:x2]
    fallback = ((x1 + x2) // 2, anchor.cy)
    if band.size == 0:
        return fallback
    # 白底以外的像素就是商品图，银色、白色手机壳也比面板白底暗。
    mask = (band.std(axis=2) > 12) | (band.mean(axis=2) < 235)
    ys, xs = np.nonzero(mask)
    if ys.size < 200:
        return fallback
    cx = x1 + (int(xs.min()) + int(xs.max())) // 2
    cy = y1 + (int(ys.min()) + int(ys.max())) // 2
    return cx, cy


def _on_address_form(shot: Image.Image) -> bool:
    return _matches_any(_joined_text(recognize(shot)), ADDRESS_HINTS)


def _card_zoom_point(img: Image.Image, items: list[OcrItem], title: str) -> tuple[int, int] | None:
    """大图卡片：标题在图下方，放大按钮在图左上角。"""
    header_y = _section_header_y(items)
    if header_y is None:
        # 找不到规格区就不猜，往上推一个卡片高度会落到地址栏
        return None
    for it in items:
        if it.cy <= header_y or not _title_matches(clean_title(it.text), title):
            continue
        card_w = int(img.width * 0.28)
        left = max(0, it.cx - card_w // 2)
        top = it.y1 - card_w - 20
        if top <= header_y:
            return None
        return left + int(card_w * 0.12), top + int(card_w * 0.12)
    return None


def _viewer_points(img: Image.Image, items: list[OcrItem], title: str) -> list[tuple[str, tuple[int, int]]]:
    """能点开大图的位置，按成功率排：面板左上角当前选中规格的大图最稳。"""
    points: list[tuple[str, tuple[int, int]]] = []
    preview = _preview_point(img, items)
    if preview:
        points.append(("左上角大图", preview))
    zoom = _card_zoom_point(img, items, title)
    if zoom:
        points.append(("放大按钮", zoom))
    toggle = mode_toggle(items, img.width)
    if toggle and toggle[0] == "big":
        # 小图列表：点这一行左边的缩略图也能进大图
        thumb = _row_point(img, items, title, -1, -1)
        if thumb:
            points.append(("规格缩略图", thumb))
    return points


def _near_any(point: tuple[int, int], tried: list[tuple[int, int]], radius: int = 40) -> bool:
    return any(abs(point[0] - x) <= radius and abs(point[1] - y) <= radius for x, y in tried)


def _open_first_viewer(phone: Phone, first_title: str, log) -> Image.Image | None:
    tried: list[tuple[int, int]] = []
    switched = False
    row_clicked = False
    for attempt in range(8):
        img = phone.screenshot()
        items = recognize(img)
        if _in_image_viewer(items, img.height):
            return _settled_shot(phone, img)
        # 已选中的那一行不要再点：再点一下会取消选中，左上角变回通用商品图，点了进不去大图。
        # 选没选中看这一行自己有没有高亮；底部按钮靠不住，还有「适应机型」这类第二组规格没选时它一直写「请选择规格」
        row = _title_row(items, first_title)
        if row is None:
            if _nothing_selected(items, img.height):
                log(f"还没看到第一个标题，向上翻列表 {attempt + 1}")
                _scroll_list_up(phone, img)
                continue
        elif not row_clicked and not _row_selected(img, row):
            # 只点一次，点完不管选没选上都往下走：点规格缩略图不用先选中也能进大图
            row_clicked = True
            phone.click(row.cx, row.cy, img)
            time.sleep(0.6)
            img = phone.screenshot()
            items = recognize(img)
            if _in_image_viewer(items, img.height):
                return _settled_shot(phone, img)
            row = _title_row(items, first_title)
            if row is not None and not _row_selected(img, row):
                log(f"点了 {first_title} 看不出选中，直接点大图试试")
        time.sleep(0.3)
        # 点过没反应的位置不再点，换下一个
        fresh = [(name, p) for name, p in _viewer_points(img, items, first_title) if not _near_any(p, tried)]
        if not fresh and not switched:
            toggle = mode_toggle(items, img.width)
            if toggle and toggle[0] == "big":
                log("小图列表里的位置都点不开，切到大图卡片，改点放大按钮")
                phone.click(toggle[1], toggle[2], img)
                switched = True
                time.sleep(0.9)
                continue
        if not fresh:
            log("能点的位置都试过了，还是打不开大图")
            return None
        name, point = fresh[0]
        tried.append(point)
        log(f"点{name}打开大图 ({point[0]},{point[1]})")
        phone.click(point[0], point[1], img)
        time.sleep(0.8)
        shot = _settled_shot(phone)
        if _on_address_form(shot):
            log("点到了地址栏，返回规格面板")
            phone.back()
            time.sleep(0.6)
            if _on_address_form(phone.screenshot()):
                phone.back()
                time.sleep(0.6)
            _back_to_panel(phone)
            continue
        if _on_product_page(shot):
            log(f"点{name}时关掉了面板，重新打开")
            open_sku_panel(phone)
            if not switched:
                ensure_small_list(phone, log)
            continue
        if not _still_on_list(shot):
            return shot
        log(f"点了{name}，列表还在，换个位置")
    return None


def _swipe_gallery(phone: Phone, shot: Image.Image, finger_left: bool) -> None:
    y = int(shot.height * 0.45)
    width = shot.width
    if finger_left:
        phone.swipe(int(width * 0.78), y, int(width * 0.22), y, 460, shot)
    else:
        phone.swipe(int(width * 0.22), y, int(width * 0.78), y, 460, shot)


def capture_detail_skus(phone: Phone, expect: int | None, log) -> list[SkuCrop]:
    ensure_small_list(phone, log)
    titles = _collect_titles(phone, expect, log)
    if not titles:
        log("小图列表没有识别到规格标题")
        return []
    shot = _open_first_viewer(phone, titles[0], log)
    if shot is None:
        log("没能点开第一个大图")
        return []
    # 不回第 1 页：从当前页先往一个方向滑到头，再反方向滑到头，按底部名字采集
    collected: list[SkuCrop] = []
    seen_names: set[str] = set()
    # 商品页写的「共 N 款」最准；小图列表常漏一两行或混进乱码
    want = expect or len(titles)

    def take(img: Image.Image) -> tuple[int | None, int | None]:
        page, total, name = _read_caption(img)
        title = _match_saved_title(name, titles)
        log(f"大图 {page or '?'}/{total or '?'} {title or name or '未识别到底部名字'}")
        # 小图标题已经认全，对不上的名字是大图里混进来的商品通用图（「雀巢咖啡268ML*3瓶」），不算一款
        if title and title not in titles and len(titles) >= want:
            log(f"{title} 不在规格列表里，跳过")
            return page, total
        # 不同规格常共用同一张图，只按名字去重
        if title and not any(_same_spec(title, seen) for seen in seen_names):
            seen_names.add(title)
            collected.append(_collect_open_viewer(title, img))
            log(f"已采集大图 {title}")
        return page, total

    shot = _settled_shot(phone, shot)
    _page, total = take(shot)
    if total == 1:
        # 大图只有 1/1 一张、滑不动：商家没给每款单独传图，所有规格都用这张
        log(f"大图只有一张，{len(titles)} 个规格都用这张图")
        image = crop_viewer_image(shot)
        phone.back()
        time.sleep(0.5)
        return [SkuCrop(name=t, image=image, box=(0, 0, image.width, image.height)) for t in titles]
    limit = max(len(titles) + 3, (expect or 0) + 3, 8)
    for finger_left in (True, False):
        same = 0
        for _ in range(limit):
            if len(collected) >= want:
                break
            before = _image_digest(shot)
            _swipe_gallery(phone, shot, finger_left)
            shot = _settled_shot(phone)
            if _image_digest(shot) == before:
                same += 1
                if same >= 2:
                    break
                continue
            same = 0
            page, total = take(shot)
            if page and total and (page >= total or page <= 1):
                # 到头了，换方向
                break
        if len(collected) >= want:
            break
        log("这一头滑到底了，换方向继续")
    phone.back()
    time.sleep(0.5)
    return collected


def _save_crops(task_id: int, crops: list[SkuCrop]) -> list[tuple[str, str, int]]:
    rows: list[tuple[str, str, int]] = []
    folder = MEDIA_DIR / "skus" / str(task_id)
    folder.mkdir(parents=True, exist_ok=True)
    for i, crop in enumerate(crops):
        rel = f"skus/{task_id}/{i:02d}.png"
        crop.image.save(MEDIA_DIR / rel, "PNG")
        rows.append((crop.name, rel, i))
    return rows


def run_task(task_id: int) -> None:
    # 手机采集已停用，全部交给抖悟空；下面的手机流程留着备查，稳定后再删
    from app.dwk import run_task as dwk_run_task

    return dwk_run_task(task_id)


def _phone_run_task(task_id: int) -> None:
    session = SessionLocal()
    page_box: dict = {}
    web_thread: threading.Thread | None = None
    try:
        task = session.get(Task, task_id)
        if not task:
            return
        task.status = "running"
        task.started_at = utcnow()
        task.error_message = None
        session.commit()

        _log(session, task, "电脑打开商品网页")

        source_url = task.source_url

        def _scrape_web() -> None:
            page_box["result"] = scrape_product_page(source_url, task_id)

        web_thread = threading.Thread(target=_scrape_web, daemon=True)
        web_thread.start()

        _log(session, task, "连接手机")
        try:
            phone = Phone.connect()
        except Exception as exc:  # noqa: BLE001
            _fail(session, task, str(exc))
            return

        _log(session, task, f"设备 {phone.serial}")
        phone.wake()
        time.sleep(0.4)

        log = lambda msg: _log(session, task, msg)  # noqa: E731
        named: list[SkuCrop] = []
        prices: dict | None = None
        for attempt in range(NETWORK_RETRIES + 1):
            try:
                error = _phone_capture(phone, task.source_url, log)
            except NetworkError as exc:
                error = str(exc)
            else:
                if isinstance(error, tuple):
                    named, prices = error
                    break
                # 失败画面上如果是网络提示，也按网络异常处理
                shot = phone.last_screenshot or phone.screenshot()
                if not _matches_any(_joined_text(recognize(shot)), NETWORK_ERROR_HINTS):
                    _save_debug(phone, task, session)
                    _fail(session, task, error)
                    return
                error = "抖音提示网络异常"
            if attempt >= NETWORK_RETRIES:
                _save_debug(phone, task, session)
                _fail(session, task, f"{error}，重启抖音 {NETWORK_RETRIES} 次后仍失败")
                return
            recover_douyin(phone, log)

        rows = _save_crops(task.id, named)
        task.skus.clear()
        session.flush()
        for name, rel, order in rows:
            session.add(Sku(task_id=task.id, name=name, image_path=rel, sort_order=order))
        task.sku_count = len(rows)
        task.prices_json = json.dumps(prices, ensure_ascii=False) if prices else None
        task.status = "success"
        task.finished_at = utcnow()
        task.error_message = None
        _log(session, task, f"完成，回传 {len(rows)} 个型号")
        session.commit()
    except Exception as exc:  # noqa: BLE001
        task = session.get(Task, task_id)
        if task:
            _fail(session, task, f"采集异常：{exc}\n{traceback.format_exc()}")
        else:
            raise
    finally:
        if web_thread is not None:
            web_thread.join(timeout=120)
        task = session.get(Task, task_id)
        result = page_box.get("result")
        if task and result:
            task.title = result.title or None
            task.params_json = json.dumps(result.params, ensure_ascii=False) if result.params else None
            task.page_images.clear()
            session.flush()
            for order, (kind, rel) in enumerate(result.files):
                session.add(
                    PageImage(
                        task_id=task.id,
                        kind=kind,
                        image_path=rel,
                        sort_order=order,
                    )
                )
            if result.note:
                _log(session, task, result.note)
            session.commit()
        session.close()


def _phone_capture(phone: Phone, url: str, log) -> tuple[list[SkuCrop], dict | None] | str:
    """手机端一轮采集。成功返回 (规格列表, 价格)，失败返回原因；网络异常抛 NetworkError。"""
    log(f"打开链接 {url}")
    try:
        phone.open_url(url)
    except Exception as exc:  # noqa: BLE001
        return f"打开链接失败：{exc}"

    log("等待抖音商城商品页")
    time.sleep(1.5)
    if not wait_product_page(phone):
        return "未进入抖音商城商品页（可能打开了视频页，或页面加载超时）"

    img = phone.last_screenshot or phone.screenshot()
    expect = expected_sku_count(recognize(img))
    if expect:
        log(f"商品页显示共 {expect} 款")

    log("打开规格面板")
    if not open_sku_panel(phone, log=log):
        return "未找到规格面板"

    log("切换小图，逐个点开采集")
    named = [c for c in capture_detail_skus(phone, expect, log) if c.name]
    if not named:
        return "没能点进规格图，未采集到大图和完整标题"
    # 价格采集出错不影响规格图，照样回传
    from app.phone.sku_price import capture_prices

    log("逐个组合点选，采集价格")
    try:
        prices = capture_prices(phone, [c.name for c in named], log)
    except Exception as exc:  # noqa: BLE001
        log(f"价格采集出错：{exc}")
        prices = None
    return named, prices


def _fail(session, task: Task, message: str) -> None:
    task.status = "failed"
    task.error_message = message
    task.finished_at = utcnow()
    _log(session, task, f"失败：{message}")
    session.commit()
