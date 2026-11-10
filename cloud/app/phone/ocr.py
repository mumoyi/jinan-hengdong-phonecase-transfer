"""中文 OCR：优先 RapidOCR，macOS 上可回退到系统 Vision。"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any

from PIL import Image


@dataclass
class OcrItem:
    text: str
    score: float
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def cx(self) -> int:
        return (self.x1 + self.x2) // 2

    @property
    def cy(self) -> int:
        return (self.y1 + self.y2) // 2

    @property
    def width(self) -> int:
        return self.x2 - self.x1

    @property
    def height(self) -> int:
        return self.y2 - self.y1


_engine: Any = None
_engine_name = ""


def engine_name() -> str:
    _ensure_engine()
    return _engine_name


def _onnxruntime_ok() -> bool:
    try:
        import onnxruntime  # noqa: F401

        return True
    except Exception:
        return False


def _ensure_engine() -> None:
    global _engine, _engine_name
    if _engine is not None:
        return
    err: list[str] = []
    # Python 3.14 目前没有 onnxruntime wheel；空 init 成功但推理会炸
    if not _onnxruntime_ok():
        err.append("未安装 onnxruntime")
    else:
        try:
            from rapidocr_onnxruntime import RapidOCR

            _engine = RapidOCR()
            _engine_name = "rapidocr"
            return
        except Exception as exc:  # noqa: BLE001
            err.append(f"rapidocr-onnx: {exc}")
        try:
            from rapidocr import RapidOCR

            _engine = RapidOCR()
            _engine_name = "rapidocr"
            return
        except Exception as exc:  # noqa: BLE001
            err.append(f"rapidocr: {exc}")
    if sys.platform == "darwin":
        try:
            import ocrmac  # noqa: F401

            _engine = "ocrmac"
            _engine_name = "ocrmac"
            return
        except Exception as exc:  # noqa: BLE001
            err.append(f"ocrmac: {exc}")
        try:
            import Vision  # noqa: F401
            from Foundation import NSData  # noqa: F401

            _engine = "vision"
            _engine_name = "macos-vision"
            return
        except Exception as exc:  # noqa: BLE001
            err.append(f"macos-vision: {exc}")
    raise RuntimeError("没有可用的 OCR 引擎：" + " | ".join(err))


def recognize(image: Image.Image) -> list[OcrItem]:
    _ensure_engine()
    if _engine_name == "macos-vision":
        return _recognize_vision(image)
    if _engine_name == "ocrmac":
        return _recognize_ocrmac(image)
    return _recognize_rapid(image)


def _box_from_pts(pts: list) -> tuple[int, int, int, int]:
    xs = [float(p[0]) for p in pts]
    ys = [float(p[1]) for p in pts]
    return int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))


def _as_seq(value):
    """NumPy 数组不能用 ``or`` / ``if`` 判断真假。"""
    if value is None:
        return []
    tolist = getattr(value, "tolist", None)
    if callable(tolist) and not isinstance(value, (str, bytes)):
        value = tolist()
    return list(value)


def _recognize_rapid(image: Image.Image) -> list[OcrItem]:
    import numpy as np

    arr = np.array(image.convert("RGB"))
    out = _engine(arr)
    raw = out
    if isinstance(out, tuple):
        raw = out[0]
    elif hasattr(out, "txts"):
        items: list[OcrItem] = []
        txts = _as_seq(getattr(out, "txts", None))
        boxes = _as_seq(getattr(out, "boxes", None))
        scores = _as_seq(getattr(out, "scores", None))
        for i, text in enumerate(txts):
            text = (str(text) if text is not None else "").strip()
            if not text:
                continue
            pts = boxes[i] if i < len(boxes) else [[0, 0], [1, 0], [1, 1], [0, 1]]
            score = float(scores[i]) if i < len(scores) else 1.0
            x1, y1, x2, y2 = _box_from_pts(pts)
            items.append(OcrItem(text=text, score=score, x1=x1, y1=y1, x2=x2, y2=y2))
        return items
    items = []
    raw_seq = _as_seq(raw)
    if not raw_seq:
        return items
    for row in raw_seq:
        row_seq = _as_seq(row)
        if len(row_seq) < 2:
            continue
        pts, text = row_seq[0], row_seq[1]
        score = float(row_seq[2]) if len(row_seq) > 2 else 1.0
        text = (text or "").strip()
        if not text:
            continue
        x1, y1, x2, y2 = _box_from_pts(pts)
        items.append(OcrItem(text=text, score=score, x1=x1, y1=y1, x2=x2, y2=y2))
    return items


def _recognize_ocrmac(image: Image.Image) -> list[OcrItem]:
    import tempfile
    from pathlib import Path

    from ocrmac import ocrmac

    w, h = image.size
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        path = Path(tmp.name)
        image.save(path, "PNG")
    try:
        rows = ocrmac.OCR(str(path), language_preference=["zh-Hans", "zh-Hant", "en-US"]).recognize()
    finally:
        path.unlink(missing_ok=True)
    items: list[OcrItem] = []
    for row in rows or []:
        text, score, box = row[0], float(row[1]), row[2]
        text = (text or "").strip()
        if not text:
            continue
        # ocrmac: origin bottom-left, normalized [x, y, w, h]
        x, y, bw, bh = box
        x1 = int(x * w)
        bw_px = int(bw * w)
        bh_px = int(bh * h)
        y2 = int((1.0 - y) * h)
        y1 = y2 - bh_px
        items.append(
            OcrItem(
                text=text,
                score=score,
                x1=max(0, x1),
                y1=max(0, y1),
                x2=min(w, x1 + bw_px),
                y2=min(h, y2),
            )
        )
    return items


def _recognize_vision(image: Image.Image) -> list[OcrItem]:
    """Apple Vision 框架，不依赖 onnxruntime。"""
    import io

    from Foundation import NSData
    from Quartz import CGImageSourceCreateWithData, CGImageSourceCreateImageAtIndex
    from Vision import VNImageRequestHandler, VNRecognizeTextRequest

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    ns_data = NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
    src = CGImageSourceCreateWithData(ns_data, None)
    cg_image = CGImageSourceCreateImageAtIndex(src, 0, None)
    w, h = image.size

    req = VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(0)  # accurate
    req.setUsesLanguageCorrection_(True)
    try:
        req.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
    except Exception:
        pass

    handler = VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
    ok = handler.performRequests_error_([req], None)
    if not ok:
        return []
    results = req.results() or []
    items: list[OcrItem] = []
    for obs in results:
        cands = obs.topCandidates_(1)
        if not cands:
            continue
        cand = cands[0]
        text = str(cand.string()).strip()
        if not text:
            continue
        score = float(cand.confidence())
        box = obs.boundingBox()
        # Vision: origin bottom-left, normalized
        x1 = int(box.origin.x * w)
        bw = int(box.size.width * w)
        bh = int(box.size.height * h)
        y1 = int((1.0 - box.origin.y - box.size.height) * h)
        items.append(
            OcrItem(
                text=text,
                score=score,
                x1=max(0, x1),
                y1=max(0, y1),
                x2=min(w, x1 + bw),
                y2=min(h, y1 + bh),
            )
        )
    return items
