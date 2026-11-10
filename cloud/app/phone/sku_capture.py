"""从规格面板截图中切出「图 + 型号名」卡片。"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from app.phone.ocr import OcrItem, recognize

NAME_STOPWORDS = {
    "颜色分类",
    "总容量",
    "小图",
    "热销",
    "优惠合计",
    "已共减",
    "请填写地址",
    "填写地址",
    "规格",
    "型号",
    "颜色",
    "分类",
    "尺寸",
    "容量",
    "选择",
    "已选",
    "数量",
    "极速发货",
    "现在下单",
    "立即购买",
    "立即下单",
    "抖音旗舰",
    "官方正品",
}

ML_RE = re.compile(r"^\d+\s*ml$", re.I)
PRICE_RE = re.compile(r"^[¥￥]?\d+(\.\d+)?$")
JUAN_RE = re.compile(r"共\s*\d+\s*款")
DETAIL_TITLE_RE = re.compile(r"【[^】]{2,80}】")
SECTION_HEADER_RE = re.compile(r"^(?:颜色分类|包装规格|总容量|型号|尺码|款式|规格)(?:[（(]\d+[）)])?")
SECTION_COUNT_RE = re.compile(r"(?:颜色分类|包装规格|款式|型号|尺码|(?<!包装)规格)[（(]\s*(\d+)\s*[）)]")
# 商家自己起的规格区名字：「口味分类（7）」「套餐类型(3)」「极速发货(5)」。整行只有「几个汉字+（数字）」才算
NAMED_SECTION_RE = re.compile(r"^[一-鿿]{2,6}[（(]\s*(\d{1,2})\s*[）)]$")
NOT_SECTION_WORDS = ("评价", "问大家", "推荐", "回头客", "买家秀")


def section_title_count(text: str) -> int | None:
    """规格区标题里的款数；不是规格区标题返回 None。"""
    t = clean_title(text)
    match = SECTION_COUNT_RE.search(t)
    if not match:
        match = NAMED_SECTION_RE.match(t)
        if not match or any(k in t for k in NOT_SECTION_WORDS):
            return None
    count = int(match.group(1))
    return count if 1 <= count <= 80 else None


def is_section_title(text: str) -> bool:
    t = clean_title(text)
    return bool(SECTION_HEADER_RE.match(t)) or section_title_count(t) is not None
ROW_SKIP = (
    "颜色分类",
    "包装规格",
    "适应机型",
    "加入购物车",
    "请填写地址",
    "填写地址",
    "请输入",
    "请填写",
    "收货人",
    "手机号",
    "手机号码",
    "详细地址",
    "省市区",
    "门牌号",
    "领券购买",
    "大图",
    "小图",
    "热销",
    "热门复购",
    "限购",
    "优惠",
    "包邮",
    "无理由",
    "现在付款",
    "实付价",
    "活动价",
    "新款",
    "玻璃壳",
    "金属漆工艺",
    "时尚潮流",
    "防摔保护",
    "过亿人",
    "人都在用",
    "热门加购",
    "店铺补贴",
    "倒计时",
)


@dataclass
class SkuCrop:
    name: str
    image: Image.Image
    box: tuple[int, int, int, int]


def clean_title(text: str) -> str:
    text = re.sub(r"\s+", "", text or "")
    text = re.sub(r"[¥￥]\d+(?:\.\d+)?$", "", text)
    return text[:120]


def is_detail_title(text: str) -> bool:
    t = clean_title(text)
    if len(t) < 6 or t.startswith("已选"):
        return False
    if any(k in t for k in ("颜色分类", "包装规格", "适应机型", "加入购物车")):
        return False
    return DETAIL_TITLE_RE.search(t) is not None


def is_sku_row_text(text: str) -> bool:
    t = clean_title(text)
    if len(t) < 2 or t.startswith("已选") or t.startswith("¥") or t.startswith("￥"):
        return False
    if PRICE_RE.match(t) or re.fullmatch(r"[\d.¥￥]+", t) or is_section_title(t):
        return False
    if any(k in t for k in ROW_SKIP):
        return False
    # 价格下面的单价小字：「最低¥1/瓶」「¥1.10/瓶」
    if re.search(r"[¥￥]\s*[\d.]+\s*/", t) or t.startswith("最低"):
        return False
    if "【" not in t and len(t) < 6:
        return False
    if re.fullmatch(r"[A-Za-z0-9\-]+", t):
        return False
    return re.search(r"[\u4e00-\u9fffA-Za-z]", t) is not None


def spec_section_count(items: list[OcrItem]) -> int | None:
    for it in items:
        count = section_title_count(it.text)
        if count:
            return count
    return None


def color_section_count(items: list[OcrItem]) -> int | None:
    return spec_section_count(items)


def _section_band(items: list[OcrItem], img_h: int) -> tuple[int, int]:
    header_y = int(img_h * 0.28)
    footer_y = int(img_h * 0.92)
    found_header = False
    for it in sorted(items, key=lambda item: item.y1):
        text = clean_title(it.text)
        if is_section_title(text) and not text.startswith("请"):
            if found_header:
                # 「口味分类（7）」下面还有「规格」第二组：只取第一组，第二组标题当下边界
                footer_y = min(footer_y, it.y1)
                continue
            header_y = it.y2 + 6
            found_header = True
        if (
            text.startswith("请填写地址")
            or text.startswith("请选择规格")
            or text in ("加入购物车", "领券购买")
            or text.startswith("特惠")
            or "适应机型" in text
        ):
            footer_y = min(footer_y, it.y1)
    if not found_header:
        header_y = int(img_h * 0.34)
    return header_y, footer_y


def preview_box(img_w: int, img_h: int) -> tuple[int, int, int, int]:
    """规格面板左上角当前选中的商品图。"""
    x1 = int(img_w * 0.035)
    x2 = int(img_w * 0.27)
    y1 = int(img_h * 0.15)
    y2 = int(img_h * 0.29)
    y2 = max(y2, y1 + 40)
    return x1, y1, min(img_w - 2, x2), min(img_h - 2, y2)


def thumb_click_point(img: Image.Image, title_x1: int, title_y: int, title_h: int) -> tuple[int, int]:
    """点标题左侧彩色缩略图的中心，点文字只会选中、进不了大图。"""
    import numpy as np

    arr = np.array(img.convert("RGB"))
    height, width = arr.shape[:2]
    band_h = max(18, int(title_h * 1.8))
    y1 = max(0, int(title_y - band_h / 2))
    y2 = min(height, int(title_y + band_h / 2))
    x2 = max(10, int(title_x1 - 2))
    band = arr[y1:y2, :x2]
    if band.size == 0:
        return max(8, title_x1 - 28), int(title_y)
    color = band.std(axis=2)
    cols = (color > 12).mean(axis=0)
    xs = np.flatnonzero(cols > 0.3)
    if xs.size < 4:
        return max(8, title_x1 - max(24, width // 18)), int(title_y)
    left, right = int(xs[0]), int(xs[-1])
    return (left + right) // 2, int(title_y)


def _has_price_on_row(item: OcrItem, items: list[OcrItem], img_w: int) -> bool:
    for other in items:
        if abs(other.cy - item.cy) > 30 or other.x1 < img_w * 0.55:
            continue
        # clean_title 会把「¥4.90」整个删成空串，这里看原文
        text = re.sub(r"\s+", "", other.text or "")
        if text.startswith("¥") or text.startswith("￥") or PRICE_RE.match(text):
            return True
        # 价格偶尔被认歪，「¥9.90」成了「066夫」：最右边价格列里带数字也算
        if other.x1 >= img_w * 0.75 and re.search(r"\d", text):
            return True
    return False


def _merge_wrapped_lines(cands: list[OcrItem]) -> list[OcrItem]:
    """把同一规格被折成两行的标题拼回去，避免第二行被当成新规格。"""
    ordered = sorted(cands, key=lambda it: (it.y1, it.x1))
    merged: list[OcrItem] = []
    for it in ordered:
        if not merged:
            merged.append(it)
            continue
        prev = merged[-1]
        gap = it.y1 - prev.y2
        line_h = max(12, prev.y2 - prev.y1)
        same_col = abs(it.x1 - prev.x1) <= 28
        close = -6 <= gap <= max(10, int(line_h * 0.55))
        starts_new = clean_title(it.text).startswith("【")
        if close and same_col and not starts_new:
            merged[-1] = OcrItem(
                text=clean_title(prev.text) + clean_title(it.text),
                score=min(prev.score, it.score),
                x1=min(prev.x1, it.x1),
                y1=prev.y1,
                x2=max(prev.x2, it.x2),
                y2=max(prev.y2, it.y2),
            )
            continue
        merged.append(it)
    return merged


def list_title_rows(
    items: list[OcrItem], img_w: int, img_h: int = 0, img: Image.Image | None = None
) -> list[tuple[str, int, int]]:
    """小图列表：标题在缩略图右侧。返回 (标题, 点击x, 点击y)。"""
    if img_h <= 0:
        img_h = max((it.y2 for it in items), default=1)
    header_y, footer_y = _section_band(items, img_h)
    priced = 0
    for it in items:
        if not header_y < it.cy < footer_y:
            continue
        text = clean_title(it.text)
        if text.startswith("¥") or text.startswith("￥"):
            priced += 1
    require_price = priced >= 2
    band = [
        it
        for it in items
        if header_y < it.y1 < footer_y + 18 and it.x1 <= img_w * 0.82 and is_sku_row_text(clean_title(it.text))
    ]
    rows: list[tuple[str, int, int, int]] = []
    seen: set[str] = set()
    for it in _merge_wrapped_lines(band):
        if not header_y < it.y1 < footer_y + 18:
            continue
        title = clean_title(it.text)
        if not is_sku_row_text(title) or title in seen:
            continue
        if it.x1 > img_w * 0.82:
            continue
        own_price = "¥" in it.text or "￥" in it.text
        if require_price and not own_price and not _has_price_on_row(it, items, img_w):
            continue
        seen.add(title)
        if img is not None:
            click_x, click_y = thumb_click_point(img, it.x1, it.cy, max(12, it.y2 - it.y1))
        else:
            click_x = max(8, it.x1 - int(img_w * 0.045))
            click_y = it.cy
        rows.append((title, click_x, click_y, it.y1))
    rows.sort(key=lambda row: row[3])
    return [(title, x, y) for title, x, y, _ in rows]


def mode_toggle(items: list[OcrItem], img_w: int) -> tuple[str, int, int] | None:
    """右上角切换按钮。small=按钮写着小图（当前是大图），big=按钮写着大图（当前是小图）。"""
    found: tuple[str, int, int] | None = None
    for it in items:
        if it.cx < img_w * 0.62:
            continue
        t = clean_title(it.text)
        if t.endswith("小图"):
            found = ("small", it.cx, it.cy)
        elif t.endswith("大图"):
            found = ("big", it.cx, it.cy)
    return found


def _longest_run(mask, min_len: int) -> tuple[int, int] | None:
    best: tuple[int, int] | None = None
    start: int | None = None
    for index, on in enumerate(mask):
        if on and start is None:
            start = index
        elif not on and start is not None:
            if index - start >= min_len and (best is None or index - start > best[1] - best[0]):
                best = (start, index - 1)
            start = None
    if start is not None and len(mask) - start >= min_len:
        if best is None or len(mask) - start > best[1] - best[0]:
            best = (start, len(mask) - 1)
    return best


def crop_viewer_image(img: Image.Image) -> Image.Image:
    """按上下黑边取中间整张商品图，不按亮度把深色包装裁断。"""
    import numpy as np

    arr = np.array(img.convert("RGB"))
    height, width = arr.shape[:2]
    gray = arr.mean(axis=2)
    row_mean = gray.mean(axis=1)
    # 黑边、页码、底部规格条都接近纯黑；商品图即使是深色图案，行均值也更高。
    row_run = _longest_run(row_mean > 24, max(40, height // 8))
    if row_run is None or row_run[1] - row_run[0] > height * 0.85:
        bright_rows = np.flatnonzero((gray > 40).mean(axis=1) > 0.12)
        bright_rows = bright_rows[(bright_rows > height * 0.08) & (bright_rows < height * 0.82)]
        if bright_rows.size < 20:
            return img
        top, bottom = int(bright_rows[0]), int(bright_rows[-1])
    else:
        top, bottom = row_run
    band = gray[top : bottom + 1]
    col_mean = band.mean(axis=0)
    col_run = _longest_run(col_mean > 24, max(40, width // 8))
    left, right = 0, width - 1
    if col_run and col_run[1] - col_run[0] > width * 0.7:
        left, right = col_run
    cropped = img.crop((left, top, right + 1, bottom + 1))
    return _cut_promo_banner(cropped)


def _cut_promo_banner(img: Image.Image) -> Image.Image:
    """去掉商品图底部的红底店铺宣传条。"""
    import numpy as np

    arr = np.array(img.convert("RGB"))
    height, width = arr.shape[:2]
    if height < 80:
        return img
    red = (arr[:, :, 0] > 170) & (arr[:, :, 1] < 90) & (arr[:, :, 2] < 90)
    row_red = red.mean(axis=1)
    start = int(height * 0.55)
    hits = np.flatnonzero(row_red[start:] > 0.45)
    if hits.size < 8:
        return img
    cut = start + int(hits[0])
    if cut < height * 0.5:
        return img
    return img.crop((0, 0, width, cut))


def expected_sku_count(items: list[OcrItem]) -> int | None:
    for it in items:
        m = re.search(r"共\s*(\d+)\s*款", it.text)
        if m:
            n = int(m.group(1))
            if 1 <= n <= 80:
                return n
    return None


def find_grid_band(items: list[OcrItem], img_w: int, img_h: int) -> tuple[int, int]:
    y_top = int(img_h * 0.32)
    y_bot = int(img_h * 0.92)
    for it in items:
        t = it.text.replace(" ", "")
        if "颜色" in t and ("分" in t or "类" in t):
            y_top = max(y_top, it.y2 + 8)
        if "总容量" in t or "请填写地址" in t or t == "容量":
            y_bot = min(y_bot, it.y1 - 8)
    if y_bot - y_top < img_h * 0.18:
        y_top, y_bot = int(img_h * 0.38), int(img_h * 0.88)
    return y_top, y_bot


def _looks_like_name(text: str) -> bool:
    t = text.strip().replace(" ", "")
    if not t or t in NAME_STOPWORDS:
        return False
    if ML_RE.match(t) or PRICE_RE.match(t):
        return False
    if JUAN_RE.search(t):
        return False
    if re.fullmatch(r"\d+", t):
        return False
    if len(t) > 12:
        return False
    if "¥" in t or "￥" in t:
        return False
    if any(k in t for k in ("颜色", "分类", "合计", "共减", "优惠", "地址", "小图")):
        return False
    # 至少有一个汉字
    if not re.search(r"[\u4e00-\u9fff]", t):
        return False
    return True


def _ocr_name_from_crop(crop: Image.Image) -> str:
    w, h = crop.size
    band = crop.crop((0, int(h * 0.72), w, h))
    items = recognize(band)
    names = [it.text.strip().replace(" ", "") for it in items if _looks_like_name(it.text)]
    if names:
        # 底部条带里通常只有型号名
        names.sort(key=len, reverse=True)
        return names[0]
    # 整张再试一次，取最靠下的汉字
    items = recognize(crop)
    cand = [it for it in items if _looks_like_name(it.text)]
    if not cand:
        return ""
    cand.sort(key=lambda it: it.y1)
    return cand[-1].text.strip().replace(" ", "")


def _from_blobs(img: Image.Image, y_top: int, y_bot: int) -> list[tuple[int, int, int, int]]:
    try:
        import cv2
        import numpy as np
    except ImportError:
        return []

    arr = np.array(img.convert("RGB"))
    h, w = arr.shape[:2]
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    roi = gray.copy()
    roi[: max(0, y_top), :] = 255
    roi[min(h, y_bot) :, :] = 255

    mask = (roi < 232).astype("uint8") * 255
    kw = max(9, w // 80)
    kh = max(9, h // 140)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kw, kh))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    boxes: list[tuple[int, int, int, int]] = []
    min_area = w * h * 0.012
    max_area = w * h * 0.18
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        area = bw * bh
        if area < min_area or area > max_area:
            continue
        if y + bh < y_top or y > y_bot:
            continue
        aspect = bw / max(bh, 1)
        if aspect < 0.55 or aspect > 2.4:
            continue
        boxes.append((x, y, x + bw, y + bh))
    boxes = _nms(boxes, 0.45)
    if len(boxes) >= 3:
        areas = sorted((b[2] - b[0]) * (b[3] - b[1]) for b in boxes)
        med = max(areas[len(areas) // 2], 1)
        boxes = [
            b
            for b in boxes
            if 0.45 * med <= (b[2] - b[0]) * (b[3] - b[1]) <= 2.2 * med
        ]
    boxes.sort(key=lambda b: (b[1] // max(40, h // 30), b[0]))
    return boxes


def _nms(boxes: list[tuple[int, int, int, int]], iou_thr: float) -> list[tuple[int, int, int, int]]:
    if not boxes:
        return []
    boxes = sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    keep: list[tuple[int, int, int, int]] = []
    while boxes:
        cur = boxes.pop(0)
        keep.append(cur)
        rest = []
        for b in boxes:
            if _iou(cur, b) < iou_thr:
                rest.append(b)
        boxes = rest
    return keep


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if inter <= 0:
        return 0.0
    aa = (a[2] - a[0]) * (a[3] - a[1])
    ba = (b[2] - b[0]) * (b[3] - b[1])
    return inter / max(aa + ba - inter, 1)


def _expand_blob_to_card(
    img: Image.Image, box: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = box
    bw = x2 - x1
    bh = y2 - y1
    pad = int(bw * 0.08)
    name_h = max(int(bh * 0.32), 28)
    return (
        max(0, x1 - pad),
        max(0, y1 - pad),
        min(img.width, x2 + pad),
        min(img.height, y2 + name_h),
    )


def _from_ocr_names(
    img: Image.Image, items: list[OcrItem], y_top: int, y_bot: int
) -> list[tuple[int, int, int, int, str]]:
    names = [
        it
        for it in items
        if _looks_like_name(it.text) and y_top <= it.cy <= y_bot
    ]
    if not names:
        return []
    # 三列网格：用名称中心 x 估算列宽
    xs = sorted(it.cx for it in names)
    if len(xs) >= 2:
        gaps = [xs[i + 1] - xs[i] for i in range(len(xs) - 1) if xs[i + 1] - xs[i] > 40]
        col_w = int(sorted(gaps)[len(gaps) // 2]) if gaps else img.width // 3
    else:
        col_w = img.width // 3
    col_w = max(col_w, 80)
    cards: list[tuple[int, int, int, int, str]] = []
    for it in names:
        cw = int(col_w * 0.92)
        ch_img = int(cw * 0.9)
        x1 = max(0, it.cx - cw // 2)
        x2 = min(img.width, it.cx + cw // 2)
        y2 = min(img.height, it.y2 + 10)
        y1 = max(y_top, it.y1 - ch_img)
        name = it.text.strip().replace(" ", "")
        cards.append((x1, y1, x2, y2, name))
    cards.sort(key=lambda c: (c[1] // 50, c[0]))
    return cards


def extract_skus_from_image(img: Image.Image) -> list[SkuCrop]:
    items = recognize(img)
    y_top, y_bot = find_grid_band(items, img.width, img.height)

    crops: list[SkuCrop] = []
    blobs = _from_blobs(img, y_top, y_bot)
    seen: set[str] = set()
    if blobs:
        for box in blobs:
            card = _expand_blob_to_card(img, box)
            crop = img.crop(card)
            name = _ocr_name_from_crop(crop)
            key = name or f"blob-{box}"
            if name and name in seen:
                continue
            if name:
                seen.add(name)
            crops.append(SkuCrop(name=name or "未识别", image=crop, box=card))
        named = [c for c in crops if c.name and c.name != "未识别"]
        if named:
            return named

    ocr_cards = _from_ocr_names(img, items, y_top, y_bot)
    crops = []
    seen = set()
    for x1, y1, x2, y2, name in ocr_cards:
        if name in seen:
            continue
        seen.add(name)
        box = (x1, y1, x2, y2)
        crops.append(SkuCrop(name=name, image=img.crop(box), box=box))
    return crops


def merge_skus(existing: list[SkuCrop], incoming: list[SkuCrop]) -> list[SkuCrop]:
    seen = {s.name for s in existing if s.name and s.name != "未识别"}
    out = list(existing)
    for s in incoming:
        if not s.name or s.name == "未识别" or s.name in seen:
            continue
        seen.add(s.name)
        out.append(s)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="从截图切 SKU 卡片（调试用）")
    parser.add_argument("--image", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    img = Image.open(args.image).convert("RGB")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    crops = extract_skus_from_image(img)
    print(f"engine 切出 {len(crops)} 张")
    for i, c in enumerate(crops):
        path = out_dir / f"{i:02d}_{c.name or 'unknown'}.png"
        c.image.save(path)
        print(f"  {path.name}  box={c.box}")


if __name__ == "__main__":
    main()
