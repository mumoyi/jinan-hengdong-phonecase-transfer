#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""朝杨网络素材重命名：两类主图、详情图和SKU图；预览确认后处理。

SKU 始终按款号、序号、颜色和备注命名；转换开关只控制SKU格式转换。
主图和详情图转为JPG，GIF保留；已规范的SKU名称可重复处理。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


MAIN_FOLDER_NAMES = ("页面展示主图", "1比1主图")
DETAIL_FOLDER_NAMES = ("详情图",)
SKU_FOLDER_NAMES = ("SKU图",)
STYLE_MARKERS = {name.casefold() for name in (*MAIN_FOLDER_NAMES, *DETAIL_FOLDER_NAMES, *SKU_FOLDER_NAMES, "主图视频", "白底图", "材质卖点图")}


# Pillow 常见图片插件覆盖的后缀。运行时会合并 Pillow 当前已注册的格式。
FALLBACK_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".jpe",
    ".jfif",
    ".png",
    ".apng",
    ".webp",
    ".bmp",
    ".dib",
    ".gif",
    ".tif",
    ".tiff",
    ".ico",
    ".cur",
    ".tga",
    ".pcx",
    ".ppm",
    ".pgm",
    ".pbm",
    ".pnm",
    ".jp2",
    ".j2k",
    ".j2c",
    ".jpx",
    ".jpf",
    ".avif",
    ".dds",
    ".qoi",
    ".psd",
    ".sgi",
    ".rgb",
    ".rgba",
    ".ras",
    ".xbm",
    ".xpm",
    ".wmf",
    ".emf",
}
NON_IMAGE_EXTENSIONS = {
    ".mpeg",
    ".mpg",
    ".mp4",
    ".avi",
    ".mov",
    ".mkv",
    ".pdf",
    ".eps",
    ".ps",
    ".h5",
    ".hdf",
    ".fit",
    ".fits",
    ".bufr",
    ".grib",
    ".flc",
    ".fli",
}
TEMP_FILE_PREFIXES = (
    ".rename_tmp_",
    ".convert_tmp_",
    ".convert_source_tmp_",
)


@lru_cache(maxsize=1)
def supported_image_extensions() -> frozenset[str]:
    extensions = set(FALLBACK_IMAGE_EXTENSIONS)
    try:
        from PIL import Image
    except Exception:
        return frozenset(extensions)

    for extension in Image.registered_extensions():
        normalized = extension.casefold()
        if normalized.startswith(".") and normalized not in NON_IMAGE_EXTENSIONS:
            extensions.add(normalized)
    return frozenset(extensions)


def natural_key(path: Path) -> tuple[tuple[int, object], ...]:
    """与之前脚本一致：文件名中的数字按数值排序。"""
    parts: list[tuple[int, object]] = []
    for part in re.split(r"(\d+)", path.stem.casefold()):
        if not part:
            continue
        parts.append((1, int(part)) if part.isdigit() else (2, part))
    # 名称结束标记排在后续文本前，例如 1.jpg 排在 1-1.jpg 前。
    parts.append((0, path.suffix.casefold()))
    return tuple(parts)


def path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def image_files(folder: Path) -> list[Path]:
    try:
        return sorted(
            (
                path
                for path in folder.iterdir()
                if path.is_file()
                and not path.name.startswith(TEMP_FILE_PREFIXES)
                and path.suffix.casefold() in supported_image_extensions()
            ),
            key=natural_key,
        )
    except Exception as exc:
        raise RuntimeError(
            f"读取图片目录失败：{folder}（{type(exc).__name__}: {exc}）"
        ) from exc


def find_named_folder(style_dir: Path, names: tuple[str, ...]) -> Path | None:
    expected = {name.casefold() for name in names}
    try:
        for path in style_dir.iterdir():
            if path.is_dir() and path.name.casefold() in expected:
                return path
    except Exception as exc:
        raise RuntimeError(
            f"读取款号目录失败：{style_dir}（{type(exc).__name__}: {exc}）"
        ) from exc
    return None


def looks_like_style_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        return any(
            (child.is_dir() and child.name.casefold() in STYLE_MARKERS)
            or (child.is_file() and child.name.casefold() == "标题.txt")
            for child in path.iterdir()
        )
    except OSError:
        return False


def resolve_style_dirs(root: Path) -> list[Path]:
    """所选目录本身有素材目录时按单个款号处理，否则遍历其直接子目录。"""
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise RuntimeError(f"目录不存在或不是文件夹：{root}")
    if looks_like_style_dir(root):
        return [root]
    try:
        styles = sorted(
            (
                path
                for path in root.iterdir()
                if not path.name.startswith(".") and looks_like_style_dir(path)
            ),
            key=lambda path: natural_key(path),
        )
    except Exception as exc:
        raise RuntimeError(
            f"遍历款号目录失败：{root}（{type(exc).__name__}: {exc}）"
        ) from exc
    if not styles:
        raise RuntimeError(
            f"没有找到款号目录：{root}\n"
            "请选择包含 页面展示主图、1比1主图、详情图 或 SKU图 的款号目录，"
            "或者选择它们的父目录。"
        )
    return styles


def inspect_image_format(source: Path) -> tuple[str | None, str | None]:
    try:
        from PIL import Image
    except Exception as exc:
        return None, f"缺少图片处理环境 Pillow：{type(exc).__name__}: {exc}"
    try:
        with Image.open(source) as image:
            actual_format = (image.format or "").upper()
            image.verify()
    except Exception as exc:
        return None, (
            f"图片无法识别或验证失败：{source}"
            f"（{type(exc).__name__}: {exc}）"
        )
    if not actual_format:
        return None, f"无法读取图片实际格式：{source}"
    return actual_format, None


def target_suffix(actual_format: str) -> str:
    # GIF 明确保留原格式；其他图片最终统一为 .jpg。
    return ".gif" if actual_format == "GIF" else ".jpg"


@dataclass(frozen=True)
class RenameAction:
    source: Path
    target: Path
    category: str
    actual_format: str
    convert_to_jpg: bool
    source_size: int
    source_mtime_ns: int


@dataclass
class StyleResult:
    style_dir: Path
    actions: list[RenameAction] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def make_action(
    source: Path,
    target: Path,
    category: str,
    actual_format: str,
    convert_images: bool = True,
) -> RenameAction | None:
    try:
        stat = source.stat()
    except OSError as exc:
        raise RuntimeError(
            f"读取图片状态失败：{source}（{type(exc).__name__}: {exc}）"
        ) from exc

    convert_to_jpg = convert_images and actual_format not in {"JPEG", "GIF"}
    if source.name == target.name and not convert_to_jpg:
        return None
    return RenameAction(
        source=source,
        target=target,
        category=category,
        actual_format=actual_format,
        convert_to_jpg=convert_to_jpg,
        source_size=stat.st_size,
        source_mtime_ns=stat.st_mtime_ns,
    )


def collect_folder_actions(
    folder: Path,
    category: str,
    target_name_for_index,
    preserve_stems: tuple[str, ...] = (),
) -> tuple[list[RenameAction], list[str], list[str]]:
    actions: list[RenameAction] = []
    warnings: list[str] = []
    errors: list[str] = []
    try:
        sources = image_files(folder)
        if not sources:
            warnings.append(f"{category} 文件夹没有可处理图片：{folder}")
            return actions, warnings, errors
        index = 0
        for source in sources:
            preserve_name = source.stem in preserve_stems
            if not preserve_name:
                index += 1
            actual_format, error = inspect_image_format(source)
            if error:
                errors.append(error)
                continue
            target = folder / (source.stem + target_suffix(actual_format) if preserve_name else
                               target_name_for_index(index, actual_format))
            try:
                action = make_action(source, target, category, actual_format)
            except Exception as exc:
                errors.append(str(exc))
                continue
            if action is not None:
                actions.append(action)
    except Exception as exc:
        errors.append(str(exc))
    return actions, warnings, errors


def clean_name_part(value: str) -> str:
    value = re.sub(r"\s+", " ", value.strip())
    for char in ("/", "\\", ":", "："):
        value = value.replace(char, "-")
    return value.strip(" -")


def sku_target_stem(source: Path, style_code: str, fallback: int) -> str:
    # Existing SKU-code-sequence-specification names stay intact even if the folder uses an alias.
    if re.fullmatch(r"SKU-.+?-\d+-.+", source.stem):
        return source.stem
    match = re.match(r"SKU图_(\d+)_(.+)$", source.stem)
    if match:
        sequence, text = int(match[1]), match[2].strip()
    else:
        match = re.search(r"_(\d+)(?:_|$)", source.stem) or re.search(r"(\d+)", source.stem)
        sequence = int(match[1]) if match else fallback
        text = re.sub(r"^SKU图[_-]?", "", source.stem).strip()
    color, note = text, ""
    bracket = re.match(r"(.+?)【(.+?)】", text)
    if bracket:
        color, note = bracket[1], bracket[2]
    elif "：" in text:
        color, note = text.split("：", 1)
    elif ":" in text:
        color, note = text.split(":", 1)
    color, note = clean_name_part(color) or "未命名", clean_name_part(note)
    return f"SKU-{style_code}-{sequence:02d}-{color}" + (f"-{note}" if note else "")


def collect_sku_actions(folder: Path, convert_sku_to_jpg: bool) -> tuple[list[RenameAction], list[str], list[str]]:
    actions, errors = [], []
    try:
        for index, source in enumerate(image_files(folder), 1):
            actual_format, error = inspect_image_format(source)
            if error:
                errors.append(error)
                continue
            suffix = target_suffix(actual_format) if convert_sku_to_jpg else source.suffix
            target = folder / (sku_target_stem(source, folder.parent.name, index) + suffix)
            action = make_action(source, target, "SKU图", actual_format, convert_sku_to_jpg)
            if action is not None:
                actions.append(action)
    except Exception as exc:
        errors.append(str(exc))
    return actions, [], errors


def build_actions_for_style(style_dir: Path, convert_sku_to_jpg: bool = False, app_id: str = "") -> StyleResult:
    result = StyleResult(style_dir=style_dir)
    for name in (*MAIN_FOLDER_NAMES, *DETAIL_FOLDER_NAMES, *SKU_FOLDER_NAMES):
        try:
            folder = find_named_folder(style_dir, (name,))
            if folder is None:
                result.warnings.append(f"缺少文件夹：{style_dir / name}")
                continue
            if name in SKU_FOLDER_NAMES:
                actions, warnings, errors = collect_sku_actions(folder, convert_sku_to_jpg)
            else:
                prefix = "页面展示主图" if app_id == "p4" and name == "页面展示主图" else "主图"
                naming = (lambda index, actual: f"{prefix} ({index}){target_suffix(actual)}") if name in MAIN_FOLDER_NAMES else (
                    lambda index, actual: f"详情页_{index:02d}{target_suffix(actual)}")
                preserve_stems = ("白底图", "材质卖点图") if app_id == "p2" and name in MAIN_FOLDER_NAMES else ()
                actions, warnings, errors = collect_folder_actions(folder, name, naming, preserve_stems)
            result.actions.extend(actions)
            result.warnings.extend(warnings)
            result.errors.extend(errors)
        except Exception as exc:
            result.errors.append(str(exc))
    return result

def validate_actions(actions: list[RenameAction], check_state: bool = True) -> list[str]:
    errors: list[str] = []
    target_to_sources: dict[str, list[Path]] = {}
    source_keys = {path_key(action.source) for action in actions}

    for action in actions:
        source_key = path_key(action.source)
        target_key = path_key(action.target)
        if not action.source.is_file():
            errors.append(f"源文件不存在：{action.source}")
            continue

        if check_state:
            try:
                stat = action.source.stat()
            except OSError as exc:
                errors.append(
                    f"读取源文件状态失败：{action.source}"
                    f"（{type(exc).__name__}: {exc}）"
                )
            else:
                if (
                    stat.st_size != action.source_size
                    or stat.st_mtime_ns != action.source_mtime_ns
                ):
                    errors.append(
                        f"源文件在预览后发生变化：{action.source}"
                    )
            actual_format, error = inspect_image_format(action.source)
            if error:
                errors.append(error)
            elif actual_format != action.actual_format:
                errors.append(
                    f"源文件实际格式在预览后发生变化：{action.source}"
                    f"（预览为 {action.actual_format}，当前为 {actual_format}）"
                )

        expected_suffix = (action.source.suffix.casefold() if action.category == "SKU图" and not action.convert_to_jpg
                           else target_suffix(action.actual_format))
        if action.target.suffix.casefold() != expected_suffix and not (
            action.category == "SKU图" and action.actual_format in {"JPEG", "GIF"}
            and action.target.suffix.casefold() == target_suffix(action.actual_format)
        ):
            errors.append(
                f"目标扩展名不符合实际格式：{action.target}"
                f"（应为 {expected_suffix}）"
            )
        target_to_sources.setdefault(target_key, []).append(action.source)

        # 变量仅用于让检查意图清晰，同时避免 Windows 大小写路径混淆。
        if source_key == target_key and action.actual_format == "GIF":
            continue

    for target, sources in target_to_sources.items():
        if len(sources) > 1:
            errors.append(
                f"多个源文件对应同一个目标：{target} <= "
                + "；".join(str(source) for source in sources)
            )
        elif Path(target).exists() and target not in source_keys:
            errors.append(f"目标文件已存在，不能覆盖：{Path(target)}")

    return list(dict.fromkeys(errors))


def convert_image_to_jpg(source: Path, target: Path) -> None:
    try:
        from PIL import Image, ImageOps
    except Exception as exc:
        raise RuntimeError(
            f"缺少图片转换环境 Pillow：{type(exc).__name__}: {exc}"
        ) from exc

    with Image.open(source) as opened:
        icc_profile = opened.info.get("icc_profile")
        image = ImageOps.exif_transpose(opened)
        has_transparency = "A" in image.getbands() or "transparency" in image.info
        if has_transparency:
            rgba = image.convert("RGBA")
            output = Image.new("RGB", rgba.size, (255, 255, 255))
            output.paste(rgba, mask=rgba.getchannel("A"))
            rgba.close()
        else:
            output = image.convert("RGB")

        save_options: dict[str, object] = {
            "format": "JPEG",
            "quality": 95,
            "subsampling": 0,
            "optimize": True,
        }
        if icc_profile:
            save_options["icc_profile"] = icc_profile
        try:
            output.save(target, **save_options)
        finally:
            output.close()
            if output is not image:
                image.close()


def _temporary_path(folder: Path, prefix: str, suffix: str) -> Path:
    return folder / f".{prefix}_{uuid.uuid4().hex}{suffix}"


def apply_actions(actions: list[RenameAction]) -> None:
    validation_errors = validate_actions(actions)
    if validation_errors:
        raise RuntimeError("执行前检查失败：\n" + "\n".join(validation_errors))

    conversion_temps: list[tuple[RenameAction, Path]] = []
    staged: list[tuple[RenameAction, Path]] = []
    committed: list[tuple[RenameAction, Path]] = []
    try:
        # 先转出临时 JPG。此时原文件还未移动，转换失败不会破坏源文件。
        for action in actions:
            if not action.convert_to_jpg:
                continue
            temp = _temporary_path(action.source.parent, "convert_tmp", ".jpg")
            conversion_temps.append((action, temp))
            convert_image_to_jpg(action.source, temp)

        # 所有源文件先移到临时名，解决目标名互相占用的问题。
        for action in actions:
            suffix = action.source.suffix.casefold() or ".tmp"
            temp = _temporary_path(action.source.parent, "rename_tmp", suffix)
            action.source.rename(temp)
            staged.append((action, temp))

        conversion_by_source = {
            path_key(action.source): temp for action, temp in conversion_temps
        }
        for action, staged_source in staged:
            if action.convert_to_jpg:
                conversion_by_source[path_key(action.source)].rename(action.target)
            else:
                staged_source.rename(action.target)
            committed.append((action, staged_source))
    except Exception as exc:
        rollback_errors: list[str] = []

        # 已提交的纯改名目标移回临时名；已提交的转码目标直接删除，
        # 原始内容仍在 staged_source 中。
        for action, staged_source in reversed(committed):
            try:
                if action.convert_to_jpg:
                    if action.target.exists():
                        action.target.unlink()
                elif action.target.exists() and not staged_source.exists():
                    action.target.rename(staged_source)
            except Exception as rollback_exc:
                rollback_errors.append(
                    f"恢复目标失败：{action.target}"
                    f"（{type(rollback_exc).__name__}: {rollback_exc}）"
                )

        # 恢复所有已经进入临时名的源文件。
        for action, staged_source in reversed(staged):
            try:
                if staged_source.exists() and not action.source.exists():
                    staged_source.rename(action.source)
            except Exception as rollback_exc:
                rollback_errors.append(
                    f"恢复原文件名失败：{action.source}"
                    f"（{type(rollback_exc).__name__}: {rollback_exc}）"
                )

        for _, temp in conversion_temps:
            try:
                if temp.exists():
                    temp.unlink()
            except Exception as cleanup_exc:
                rollback_errors.append(
                    f"删除转码临时文件失败：{temp}"
                    f"（{type(cleanup_exc).__name__}: {cleanup_exc}）"
                )

        message = f"处理失败：{type(exc).__name__}: {exc}"
        if rollback_errors:
            message += "\n回滚时仍有错误：\n" + "\n".join(rollback_errors)
        raise RuntimeError(message) from exc

    cleanup_errors: list[str] = []
    # 转换动作的 staged_source 是原始非 JPG 文件，成功提交后删除它；
    # 纯改名动作的 staged_source 已经移动到目标名，不会残留。
    for action, staged_source in staged:
        if action.convert_to_jpg and staged_source.exists():
            try:
                staged_source.unlink()
            except Exception as exc:
                cleanup_errors.append(
                    f"删除原始非 JPG 文件失败：{staged_source}（{exc}）"
                )
    for _, temp in conversion_temps:
        if temp.exists():
            try:
                temp.unlink()
            except Exception as exc:
                cleanup_errors.append(f"删除转码临时文件失败：{temp}（{exc}）")
    if cleanup_errors:
        raise RuntimeError("文件已处理，但清理临时文件失败：\n" + "\n".join(cleanup_errors))


def collect_results(
    root: Path, convert_sku_to_jpg: bool = False, app_id: str = "",
) -> tuple[list[StyleResult], list[RenameAction], list[str]]:
    styles = resolve_style_dirs(root)
    results: list[StyleResult] = []
    for style_dir in styles:
        try:
            results.append(build_actions_for_style(style_dir, convert_sku_to_jpg, app_id))
        except Exception as exc:
            results.append(
                StyleResult(
                    style_dir=style_dir,
                    errors=[
                        f"款号预览失败：{style_dir}"
                        f"（{type(exc).__name__}: {exc}）"
                    ],
                )
            )

    actions = [action for result in results for action in result.actions]
    errors = [error for result in results for error in result.errors]
    errors.extend(validate_actions(actions, check_state=False))
    return results, actions, list(dict.fromkeys(errors))


def build_report(
    root: Path,
    results: list[StyleResult],
    actions: list[RenameAction],
    errors: list[str],
    apply: bool = False,
    convert_sku_to_jpg: bool = False,
) -> str:
    converted = sum(action.convert_to_jpg for action in actions)
    preserved_gif = sum(action.actual_format == "GIF" for action in actions)
    lines = [
        f"选择目录：{root}",
        f"款号数量：{len(results)}",
        f"待处理图片：{len(actions)}",
        f"其中实际转 JPG：{converted}",
        f"其中 GIF 保留格式：{preserved_gif}",
        f"模式：{'执行' if apply else '只读预览'}",
        "处理范围：页面展示主图、1比1主图、详情图、SKU图；视频、表格、标题文件不处理",
        "SKU 图片转为 JPG：" + ("是（GIF 保留）" if convert_sku_to_jpg else "否（仍按规则命名）"),
    ]

    for result in results:
        lines.append("")
        lines.append(f"[{result.style_dir.name}] {result.style_dir}")
        if not result.actions:
            lines.append("  无需处理图片")
        for action in result.actions:
            source = action.source.relative_to(result.style_dir)
            target = action.target.relative_to(result.style_dir)
            operation = "转JPG并改名" if action.convert_to_jpg else "改名"
            if action.actual_format == "GIF":
                operation = "保留GIF并改名"
            lines.append(
                f"  {action.category:<4} {operation:<10} "
                f"{source} -> {target}（实际格式：{action.actual_format}）"
            )
        for warning in result.warnings:
            lines.append(f"  WARN  {warning}")
        for error in result.errors:
            lines.append(f"  ERROR {error}")

    if errors:
        lines.append("")
        lines.append(f"发现 {len(errors)} 个错误，禁止执行。")
        for error in errors:
            lines.append(f"  ERROR {error}")
    elif not apply:
        lines.append("")
        lines.append("当前为只读预览，没有修改任何文件。")
    return "\n".join(lines)


def preview_root(root: Path, apply: bool = False, convert_sku_to_jpg: bool = False, app_id: str = "") -> tuple[str, list[RenameAction], list[str]]:
    root = root.expanduser().resolve()
    results, actions, errors = collect_results(root, convert_sku_to_jpg, app_id)
    return build_report(root, results, actions, errors, apply, convert_sku_to_jpg), actions, errors

