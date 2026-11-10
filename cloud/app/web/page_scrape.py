"""用电脑打开商品链接，抓主图和详情页图。失败不阻断规格采集。"""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO
from urllib.request import Request, urlopen

from PIL import Image

from app.config import MEDIA_DIR

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36 Edg/141.0.0.0"
)
_SKIP_URL = ("avatar", "shop_icon", "pigeon_icon", "eden-cn", "74:74", "100:100")


@dataclass
class PageScrapeResult:
    title: str = ""
    files: list[tuple[str, str]] = field(default_factory=list)
    params: list[tuple[str, str]] = field(default_factory=list)
    note: str = ""


def scrape_product_page(source_url: str, task_id: int, log=None) -> PageScrapeResult:
    """按页面顺序：先主图，再下滑拿产品参数和详情图。"""
    say = log or (lambda _msg: None)
    result = PageScrapeResult()
    try:
        captured = _open_page(source_url, say)
    except Exception as exc:  # noqa: BLE001
        result.note = f"网页打开失败：{exc}"
        return result

    h5 = captured.get("h5") or {}
    detail = captured.get("detail") or {}
    result.title = _title(h5)
    if result.title:
        say(f"标题：{result.title}")

    mains = _main_urls(h5)
    result.files = _download(task_id, "main", mains)
    say(f"网页主图 {len(result.files)} 张")

    result.params = _params(detail)
    say(f"产品参数 {len(result.params)} 项")

    details = _download(task_id, "detail", _detail_urls(detail))
    result.files += details
    say(f"详情图 {len(details)} 张")

    parts = [
        "网页采集：标题" + ("已取到" if result.title else "未取到"),
        f"主图 {len(result.files) - len(details)} 张",
        f"参数 {len(result.params)} 项",
        f"详情图 {len(details)} 张",
    ]
    if not detail:
        parts.append("详情接口没有返回数据")
    result.note = "，".join(parts)
    return result


def _open_page(source_url: str, say) -> dict[str, dict]:
    from playwright.sync_api import sync_playwright

    captured: dict[str, dict] = {}

    def on_response(resp) -> None:
        url = resp.url
        if resp.status != 200 or "/promotion/pack/" not in url:
            return
        try:
            payload = resp.json()
        except Exception:
            return
        if "/pack/h5" in url:
            captured["h5"] = payload
        elif "/pack/detail" in url:
            captured["detail"] = payload

    with sync_playwright() as playwright:
        # 带自动化标记时，抖音不返回参数和详情，必须去掉。
        browser = playwright.chromium.launch(
            channel="msedge",
            headless=True,
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = browser.new_context(viewport={"width": 1280, "height": 900}, user_agent=_UA).new_page()
            page.on("response", on_response)
            page.goto(source_url, wait_until="domcontentloaded", timeout=45000)
            for _ in range(20):
                if "h5" in captured:
                    break
                page.wait_for_timeout(300)
            say("网页已打开，下滑到商品详情")
            for _ in range(15):
                page.mouse.wheel(0, 900)
                page.wait_for_timeout(400)
                if "detail" in captured:
                    break
            page.wait_for_timeout(800)
        finally:
            browser.close()
    return captured


def _main_urls(payload: dict) -> list[str]:
    promo = payload.get("promotion_h5") or {}
    media = ((promo.get("head_figure_data") or {}).get("media_list")) or []
    urls: list[str] = []
    for item in media:
        for content in item.get("content_list") or []:
            url = content.get("url") or ""
            if _keep_url(url):
                urls.append(url)
    return _dedupe(urls)


def _title(payload: dict) -> str:
    promo = payload.get("promotion_h5") or {}
    info = (promo.get("basic_info_data") or {}).get("title_info") or {}
    return (info.get("title") or "").strip()


def _params(payload: dict) -> list[tuple[str, str]]:
    info = payload.get("detail_info") or {}
    rows: list[tuple[str, str]] = []
    for group in info.get("product_format") or []:
        for item in group.get("format") or []:
            name = (item.get("name") or "").strip()
            value = "，".join(
                (m.get("desc") or "").strip() for m in item.get("message") or [] if (m.get("desc") or "").strip()
            )
            if name and value:
                rows.append((name, value))
    return rows


def _detail_urls(payload: dict) -> list[str]:
    info = payload.get("detail_info") or {}
    images = [
        entry.get("image") or {}
        for entry in info.get("detail_imgs_new") or []
        if (entry.get("pic_type") or "pic") == "pic"
    ]
    if not images:
        images = info.get("detail_imgs") or []
    urls: list[str] = []
    for image in images:
        for url in image.get("url_list") or []:
            if _keep_url(url):
                urls.append(url)
                break
    return _dedupe(urls)


def _keep_url(url: str) -> bool:
    if not url.startswith("http"):
        return False
    lower = url.lower()
    return not any(token in lower for token in _SKIP_URL)


def _dedupe(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        key = url.split("~")[0]
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def _download(task_id: int, kind: str, urls: list[str]) -> list[tuple[str, str]]:
    folder = MEDIA_DIR / "tasks" / str(task_id) / kind
    folder.mkdir(parents=True, exist_ok=True)
    saved: list[tuple[str, str]] = []
    for index, url in enumerate(urls):
        try:
            request = Request(url, headers={"User-Agent": _UA, "Referer": "https://haohuo.jinritemai.com/"})
            with urlopen(request, timeout=30) as response:
                raw = response.read()
            image = Image.open(BytesIO(raw)).convert("RGB")
        except Exception:
            continue
        rel = f"tasks/{task_id}/{kind}/{index:02d}.jpg"
        image.save(MEDIA_DIR / rel, "JPEG", quality=90)
        saved.append((kind, rel))
    return saved
