"""用 MiMo 看懂规格面板截图。点击和裁图仍走原流程。"""

from __future__ import annotations

import base64
import json
import re
import urllib.request
from dataclasses import dataclass
from io import BytesIO

from PIL import Image

from app.config import MIMO_API_KEY, MIMO_BASE_URL, MIMO_MODEL
from app.phone.sku_capture import thumb_click_point

_PROMPT = """你在看一张手机截图。只输出 JSON，不要解释。
{"screen":"list","skus":[{"title":"完整规格名","click_x":0,"click_y":0}]}
screen 只能是 list、viewer、other。
list 是规格列表。viewer 是点开后的大图页，常见页码如 1/7，或底部一条规格名。other 是商品页、弹窗或其它画面。
只列出当前屏幕上真实可见的规格，不要编造。左右两列都要列出，贴着底部按钮的最后一行也要列出。两行标题合并成一个完整标题。标题必须逐字抄屏幕上的字，不要缩写。
不要价格、按钮、广告语、图片上的英文装饰字。
click_x 和 click_y 是该行左侧缩略图中心的像素坐标。
viewer 或 other 时 skus 必须是空数组。"""


@dataclass
class ScreenRead:
    screen: str
    skus: list[tuple[str, int, int]]


def enabled() -> bool:
    return bool(MIMO_API_KEY and MIMO_BASE_URL and MIMO_MODEL)


def read_screen(img: Image.Image) -> ScreenRead | None:
    if not enabled():
        return None
    try:
        return _read(img.convert("RGB"))
    except Exception:
        return None


def _read(img: Image.Image) -> ScreenRead:
    small, scale = _shrink(img, 768)
    payload = {
        "model": MIMO_MODEL,
        "temperature": 0,
        "max_tokens": 1200,
        "thinking": {"type": "disabled"},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _PROMPT},
                    {"type": "image_url", "image_url": {"url": _data_url(small)}},
                ],
            }
        ],
    }
    request = urllib.request.Request(
        f"{MIMO_BASE_URL}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {MIMO_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        data = json.loads(response.read().decode("utf-8"))
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    parsed = _parse_json(content)
    screen = str(parsed.get("screen") or "other")
    if screen not in ("list", "viewer", "other"):
        screen = "other"
    skus: list[tuple[str, int, int]] = []
    seen: set[str] = set()
    for row in parsed.get("skus") or []:
        if not isinstance(row, dict):
            continue
        title = re.sub(r"\s+", "", str(row.get("title") or ""))[:120]
        if len(title) < 2 or title in seen:
            continue
        try:
            x = int(float(row.get("click_x")))
            y = int(float(row.get("click_y")))
        except (TypeError, ValueError):
            continue
        x = int(x / scale)
        y = int(y / scale)
        x, y = _snap_click(img, x, y)
        if not (0 <= x < img.width and 0 <= y < img.height):
            continue
        seen.add(title)
        skus.append((title, x, y))
    if screen != "list":
        skus = []
    return ScreenRead(screen=screen, skus=skus)


def read_viewer_caption(img: Image.Image) -> tuple[int | None, int | None, str]:
    """读大图顶部页码和底部当前规格名。失败时页码为空、名字为空字符串。"""
    if not enabled():
        return None, None, ""
    try:
        return _caption(img.convert("RGB"))
    except Exception:
        return None, None, ""


def _caption(img: Image.Image) -> tuple[int | None, int | None, str]:
    small, _scale = _shrink(img, 768)
    prompt = (
        "你在看商品大图预览。只输出 JSON，不要解释。\n"
        "page 是顶部页码的当前页，total 是总页数。看不到页码就填 0。\n"
        "name 是底部黑色条中间当前选中的完整规格名，两行拼成一行。"
        "不要抄右边只露出一角的下一个名字，不要抄商品图上的广告字。\n"
        '{"page":1,"total":7,"name":""}'
    )
    payload = {
        "model": MIMO_MODEL,
        "temperature": 0,
        "max_tokens": 200,
        "thinking": {"type": "disabled"},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": _data_url(small)}},
                ],
            }
        ],
    }
    request = urllib.request.Request(
        f"{MIMO_BASE_URL}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {MIMO_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        data = json.loads(response.read().decode("utf-8"))
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    parsed = _parse_json(content)
    page = int(parsed.get("page") or 0) or None
    total = int(parsed.get("total") or 0) or None
    name = re.sub(r"\s+", "", str(parsed.get("name") or ""))
    return page, total, name


def read_price(img: Image.Image) -> str:
    """读规格面板顶部商品卡上的价格，有两个价格时取大的。读不到返回空字符串。"""
    if not enabled():
        return ""
    try:
        return _price(img.convert("RGB"))
    except Exception:
        return ""


def _price(img: Image.Image) -> str:
    small, _scale = _shrink(img, 768)
    prompt = (
        "你在看商品规格面板顶部的商品卡。只输出 JSON，不要解释。\n"
        "prices 是卡片上所有带 ¥ 的售价数字（例如「¥98」「券后价¥80」就是 [98, 80]）。"
        "不要单价（¥1.1/瓶）、不要满减券面额。看不到价格就填空数组。\n"
        '{"prices":[98,80]}'
    )
    payload = {
        "model": MIMO_MODEL,
        "temperature": 0,
        "max_tokens": 100,
        "thinking": {"type": "disabled"},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": _data_url(small)}},
                ],
            }
        ],
    }
    request = urllib.request.Request(
        f"{MIMO_BASE_URL}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {MIMO_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        data = json.loads(response.read().decode("utf-8"))
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    values = [float(v) for v in _parse_json(content).get("prices") or [] if str(v).replace(".", "", 1).isdigit()]
    if not values:
        return ""
    return f"{max(values):.2f}".rstrip("0").rstrip(".")


def locate_thumb(img: Image.Image, title: str) -> tuple[int, int] | None:
    """让 MiMo 看当前画面，返回这一行缩略图中心。看不到时返回 None。"""
    if not enabled():
        return None
    try:
        return _locate(img.convert("RGB"), title)
    except Exception:
        return None


def _locate(img: Image.Image, title: str) -> tuple[int, int] | None:
    small, scale = _shrink(img, 768)
    prompt = (
        "你在看规格列表截图。只输出 JSON，不要解释。\n"
        f"目标规格：{title}\n"
        "找到列表里这一行左侧彩色小缩略图的中心。不要点标题文字，不要点价格，不要点底部购买按钮，"
        "也不要点顶部已经选中的大预览图。\n"
        "如果这一行被底部按钮挡住或当前画面看不到，visible 设为 false。\n"
        '{"visible":true,"click_x":0,"click_y":0}'
    )
    payload = {
        "model": MIMO_MODEL,
        "temperature": 0,
        "max_tokens": 200,
        "thinking": {"type": "disabled"},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": _data_url(small)}},
                ],
            }
        ],
    }
    request = urllib.request.Request(
        f"{MIMO_BASE_URL}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {MIMO_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        data = json.loads(response.read().decode("utf-8"))
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    parsed = _parse_json(content)
    if not parsed.get("visible"):
        return None
    x = int(float(parsed.get("click_x")))
    y = int(float(parsed.get("click_y")))
    x = int(x / scale)
    y = int(y / scale)
    if not (0 <= x < img.width and 0 <= y < img.height):
        return None
    if y < img.height * 0.32 or y > img.height * 0.82:
        return None
    return _snap_click(img, x, y)


def _snap_click(img: Image.Image, x: int, y: int) -> tuple[int, int]:
    """模型常点在文字上，改点到左侧缩略图。"""
    if x < img.width * 0.16:
        return x, y
    return thumb_click_point(img, x, y, 18)


def _shrink(img: Image.Image, max_width: int) -> tuple[Image.Image, float]:
    if img.width <= max_width:
        return img, 1.0
    scale = max_width / img.width
    resized = img.resize((max_width, max(1, int(img.height * scale))), Image.Resampling.LANCZOS)
    return resized, scale


def _data_url(img: Image.Image) -> str:
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=70)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _parse_json(text: str) -> dict:
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?", "", raw).strip()
        raw = re.sub(r"```$", "", raw).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no json")
    data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("json is not an object")
    return data
