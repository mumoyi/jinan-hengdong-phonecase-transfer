"""规格面板里逐个组合点选，读顶部价格。顶部有两个价格（「¥98」「券后价¥80」）时取大的。"""

from __future__ import annotations

import itertools
import re
import time
from dataclasses import dataclass, field

from PIL import Image

from app.phone.adb import Phone
from app.phone.douyin import _SECTION_NAMES, _image_digest, _match_saved_title, _norm_title, _same_spec
from app.phone.mimo import read_price
from app.phone.ocr import OcrItem, recognize
from app.phone.sku_capture import (
    NOT_SECTION_WORDS,
    PRICE_RE,
    _merge_wrapped_lines,
    clean_title,
    is_section_title,
    section_title_count,
)

MAX_COMBOS = 200
TIME_LIMIT = 12 * 60
PRICE_NUM_RE = re.compile(r"[¥￥]\s*(\d+(?:\.\d+)?)")
# 面板底部按钮；选中缺货组合时按钮变成「到货通知」
FOOTER_WORDS = ("到货通知", "立即购买", "加入购物车", "请选择规格", "领券", "下单", "抢购", "确定", "马上抢")
OUT_OF_STOCK_WORDS = ("到货通知", "已售罄", "暂时缺货")
# 区标题那一行右边可能有的按钮
HEADER_BUTTONS = ("大图", "小图", "尺码", "图")
NOT_OPTION_WORDS = ("填写地址", "配送", "送至", "大图", "小图", "已选")


@dataclass
class Option:
    key: str  # 屏幕上的原文，找位置用
    name: str  # 回传的名字，第一区对回小图列表的完整标题


@dataclass
class Section:
    name: str
    options: list[Option] = field(default_factory=list)


def _raw(it: OcrItem) -> str:
    return re.sub(r"\s+", "", it.text or "")


def _is_price_text(text: str) -> bool:
    if text.startswith(("¥", "￥")) or PRICE_RE.match(text):
        return True
    # 格子右边的小价格常被认歪：「¥58」成了「85夫」「89共」
    return len(text) <= 4 and bool(re.search(r"\d", text)) and not re.search(r"[A-Za-z]", text)


def _is_tag(it: OcrItem, items: list[OcrItem]) -> bool:
    """规格右上角的「缺货」「补货」角标。认歪了也是两三个字、紧贴在下一行文字上面。"""
    text = clean_title(it.text)
    if len(text) > 3:
        return False
    if "货" in text or "罄" in text:
        return True
    line_h = max(8, it.y2 - it.y1)
    for other in items:
        if other is it:
            continue
        gap = other.y1 - it.y2
        overlap = min(it.x2, other.x2) - max(it.x1, other.x1)
        if -4 <= gap <= line_h * 0.5 and overlap > 0:
            return True
    return False


def _is_header(it: OcrItem, items: list[OcrItem], width: int) -> bool:
    if it.x1 > width * 0.15:
        return False
    text = clean_title(it.text)
    if not text or text.startswith("请") or any(k in text for k in NOT_SECTION_WORDS):
        return False
    if is_section_title(text) or section_title_count(text) is not None or text in _SECTION_NAMES:
        return True
    # 「适应机型」这类商家自定义的区名：一行只有它，右边最多一个「大图」「尺码表」按钮
    if not re.fullmatch(r"[一-鿿]{2,8}(?:[（(]\d{1,3}[）)])?", text) or "货" in text:
        return False
    line_h = max(8, it.y2 - it.y1)
    for other in items:
        if other is it or abs(other.cy - it.cy) > line_h:
            continue
        if other.x1 > width * 0.6 and any(k in _raw(other) for k in HEADER_BUTTONS):
            continue
        return False
    return True


def _footer_y(items: list[OcrItem], height: int) -> int:
    footer = int(height * 0.9)
    for it in items:
        if it.y1 > height * 0.7 and any(k in _raw(it) for k in FOOTER_WORDS):
            footer = min(footer, it.y1)
    return footer


def _card_bottom(items: list[OcrItem], height: int) -> int:
    """面板顶部商品卡（图、价格）的下沿：第一个区标题或「请先填写地址」那一行。"""
    width = max((it.x2 for it in items), default=0)
    bottom = int(height * 0.32)
    for it in sorted(items, key=lambda item: item.y1):
        if it.y1 < height * 0.12:
            continue
        if "地址" in _raw(it) or _is_header(it, items, width):
            bottom = it.y1 - 4
            break
    return max(int(height * 0.15), min(bottom, int(height * 0.45)))


def _card_title(items: list[OcrItem]) -> str:
    texts = [clean_title(it.text) for it in items if not PRICE_NUM_RE.search(it.text or "")]
    return max(texts, key=len, default="")


def _card_price(img: Image.Image, bottom: int) -> str:
    crop = img.crop((0, 0, img.width, bottom))
    values: list[float] = []
    for it in recognize(crop):
        raw = _raw(it)
        # 单价「¥1.10/瓶」、划线原价不算
        if "/" in raw or "原价" in raw:
            continue
        values += [float(v) for v in PRICE_NUM_RE.findall(raw)]
    if not values:
        return ""
    return _fmt(max(values))


def _fmt(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _out_of_stock(img: Image.Image) -> bool:
    crop = img.crop((0, int(img.height * 0.75), img.width, img.height))
    blob = "".join(_raw(it) for it in recognize(crop))
    return any(k in blob for k in OUT_OF_STOCK_WORDS)


def _text_red(img: Image.Image, it: OcrItem) -> bool:
    """选中的规格文字是红色，没选中的是黑色，不能选的是浅灰。"""
    import numpy as np

    box = np.asarray(img.convert("RGB").crop((it.x1, it.y1, it.x2, it.y2))).astype(np.int16)
    if box.size == 0:
        return False
    pixels = box.reshape(-1, 3)
    lum = pixels.mean(axis=1)
    # 文字笔画取最暗的一成；选中的缺货规格是浅粉字，和底色差得不多，不能按对比度筛
    ink = pixels[lum <= np.percentile(lum, 10)]
    if len(ink) < 4:
        return False
    return float(ink[:, 0].mean() - ink[:, 1].mean()) > 18


def _option_items(items: list[OcrItem], top: int, bottom: int, width: int) -> list[OcrItem]:
    band = [it for it in items if top <= it.y1 and it.y2 <= bottom]
    keep = []
    for it in band:
        text = clean_title(it.text)
        if not text or _is_price_text(_raw(it)) or _is_header(it, band, width) or _is_tag(it, band):
            continue
        if any(k in text for k in NOT_OPTION_WORDS):
            continue
        keep.append(it)
    return _merge_wrapped_lines(keep)


def _reading_order(items: list[OcrItem]) -> list[OcrItem]:
    """先按行、行内从左到右。两列格子同一行的字上下差一两个像素，不能直接按 y 排。"""
    rows: list[list[OcrItem]] = []
    for it in sorted(items, key=lambda item: item.cy):
        if rows and abs(it.cy - rows[-1][0].cy) <= max(6, (rows[-1][0].y2 - rows[-1][0].y1) * 0.6):
            rows[-1].append(it)
        else:
            rows.append([it])
    return [it for row in rows for it in sorted(row, key=lambda item: item.x1)]


def _same_option(text: str, key: str) -> bool:
    a, b = _norm_title(text), _norm_title(key)
    if not a or not b:
        return False
    if a == b:
        return True
    # 只有列表里的长标题才会被截断（「…持久透」）；格子里「iPhone18」和「iPhone18air」是两款
    if min(len(a), len(b)) < 12:
        return False
    return _same_spec(a, b) or a.startswith(b) or b.startswith(a)


def _swipe(phone: Phone, img: Image.Image, down: bool) -> None:
    w, h = img.size
    if down:
        phone.swipe(int(w * 0.5), int(h * 0.72), int(w * 0.5), int(h * 0.50), 360, img)
    else:
        phone.swipe(int(w * 0.5), int(h * 0.45), int(w * 0.5), int(h * 0.70), 360, img)
    time.sleep(0.6)


def _scroll_top(phone: Phone) -> Image.Image:
    img = phone.screenshot()
    for _ in range(8):
        before = _image_digest(img)
        _swipe(phone, img, down=False)
        img = phone.screenshot()
        if _image_digest(img) == before:
            break
    return img


def _discover(phone: Phone, titles: list[str]) -> tuple[list[Section], int, bool]:
    """从顶部往下滑一遍，认出所有规格区和选项。返回 (规格区, 商品卡下沿, 商品卡是否固定在顶部)。"""
    img = _scroll_top(phone)
    items = recognize(img)
    bottom = _card_bottom(items, img.height)
    title = _card_title([it for it in items if it.y2 <= bottom])
    sections: list[Section] = []
    current: Section | None = None
    sticky = True
    idle = 0
    for screen in range(15):
        if screen:
            card = [it for it in items if it.y2 <= bottom]
            if title and len(title) >= 6 and not any(title[:6] in clean_title(it.text) for it in card):
                sticky = False
        added = 0
        footer = _footer_y(items, img.height)
        band = [it for it in items if it.y1 >= bottom and it.y2 <= footer]
        headers = [it for it in band if _is_header(it, band, img.width)]
        options = _option_items(items, bottom, footer, img.width)
        for it in _reading_order(headers + options):
            if any(it is h for h in headers):
                name = clean_title(it.text)
                name = re.sub(r"[（(]\d+[）)]$", "", name) or name
                found = next((s for s in sections if s.name == name), None)
                if found is None:
                    found = Section(name=name)
                    sections.append(found)
                    added += 1
                current = found
                continue
            if current is None:
                continue
            key = clean_title(it.text)
            if any(_same_option(key, o.key) for o in current.options):
                continue
            # clean_title 会去掉所有空格，「iPhone 18 Pro Max」回传时要保留
            name = " ".join((it.text or "").split()) or key
            if current is sections[0] and titles:
                name = _match_saved_title(key, titles) or key
            current.options.append(Option(key=key, name=name))
            added += 1
        idle = 0 if added else idle + 1
        if idle >= 2:
            break
        before = _image_digest(img)
        _swipe(phone, img, down=True)
        img = phone.screenshot()
        if _image_digest(img) == before:
            break
        items = recognize(img)
    return [s for s in sections if s.options], bottom, sticky


def _locate(
    items: list[OcrItem], img: Image.Image, sections: list[Section], bottom: int
) -> list[tuple[int, int, OcrItem]]:
    """屏幕上能看到的选项：(区序号, 选项序号, 文字框)。有区标题时按标题归区，同名选项不串区。"""
    footer = _footer_y(items, img.height)
    band = [it for it in items if it.y1 >= bottom and it.y2 <= footer]
    headers = sorted(
        ((it.y1, clean_title(it.text)) for it in band if _is_header(it, band, img.width)), key=lambda h: h[0]
    )
    found: list[tuple[int, int, OcrItem]] = []
    for it in _option_items(items, bottom, footer, img.width):
        above = [name for y, name in headers if y < it.y1]
        for si, section in enumerate(sections):
            if above and not above[-1].startswith(section.name):
                continue
            oi = next((i for i, o in enumerate(section.options) if _same_option(clean_title(it.text), o.key)), None)
            if oi is not None:
                found.append((si, oi, it))
                break
    return found


def _select(phone: Phone, sections: list[Section], si: int, oi: int, bottom: int) -> bool:
    """选中第 si 区第 oi 个选项。已经选中的不再点，再点会取消选中。"""
    clicked = 0
    for _ in range(10):
        img = phone.screenshot()
        items = recognize(img)
        visible = _locate(items, img, sections, bottom)
        hit = next((it for s, o, it in visible if s == si and o == oi), None)
        if hit is not None:
            if _text_red(img, hit):
                return True
            if clicked >= 2:
                return False
            box = (hit.x1, hit.y1, hit.x2, hit.y2)
            look = _image_digest(img.crop(box))
            phone.click(hit.cx, hit.cy, img)
            clicked += 1
            time.sleep(0.45)
            # 选中后颜色没认成红色也不能再点，再点会取消选中：这一格样子变了就当选上了
            after = phone.screenshot()
            if _image_digest(after.crop(box)) != look:
                return True
            continue
        target = (si, oi)
        positions = [(s, o) for s, o, _ in visible]
        down = not positions or max(positions) < target
        if positions and min(positions) > target:
            down = False
        _swipe(phone, img, down=down)
    return False


def capture_prices(phone: Phone, titles: list[str], log) -> dict | None:
    """在已打开的规格面板里逐个组合点选。返回 {"dims": [...], "rows": [{"specs", "price", "stock"}]}。"""
    started = time.monotonic()
    sections, bottom, sticky = _discover(phone, titles)
    if not sections:
        log("价格：没认出规格区，跳过")
        return None
    log("价格：规格区 " + "，".join(f"{s.name} {len(s.options)} 项" for s in sections))
    if not sticky:
        log("价格：顶部价格会跟着列表滑走，每次读价格前先滑回顶部")
    combos = list(itertools.islice(itertools.product(*(range(len(s.options)) for s in sections)), MAX_COMBOS + 1))
    if len(combos) > MAX_COMBOS:
        log(f"价格：组合超过 {MAX_COMBOS} 个，只采前 {MAX_COMBOS} 个")
        combos = combos[:MAX_COMBOS]
    rows: list[dict] = []
    current: list[int | None] = [None] * len(sections)
    for combo in combos:
        if time.monotonic() - started > TIME_LIMIT:
            log(f"价格：超过 {TIME_LIMIT // 60} 分钟，停在第 {len(rows)} 个组合")
            break
        specs = [sections[si].options[oi].name for si, oi in enumerate(combo)]
        ok = True
        for si, oi in enumerate(combo):
            if current[si] == oi:
                continue
            if not _select(phone, sections, si, oi, bottom):
                ok = False
                current[si] = None
                break
            current[si] = oi
        if not ok:
            log(f"价格：{' / '.join(specs)} 没能选中，跳过")
            rows.append({"specs": specs, "price": "", "stock": ""})
            continue
        if not sticky:
            _scroll_top(phone)
        price, img = _stable_price(phone, bottom)
        stock = "缺货" if _out_of_stock(img) else ""
        rows.append({"specs": specs, "price": price, "stock": stock})
        log(f"价格 {' / '.join(specs)} {'¥' + price if price else '未读到'}{' 缺货' if stock else ''}")
    if not rows:
        return None
    return {"dims": [s.name for s in sections], "rows": rows}


def _stable_price(phone: Phone, bottom: int) -> tuple[str, Image.Image]:
    """点完连拍，连续两次读数一样才算，免得读到上一个组合的价格。"""
    last = None
    img = phone.screenshot()
    for _ in range(6):
        price = _card_price(img, bottom)
        if price and price == last:
            return price, img
        last = price
        time.sleep(0.3)
        img = phone.screenshot()
    if not last:
        last = read_price(img.crop((0, 0, img.width, bottom)))
    return last or "", img
