"""Validate an MP4 container before publishing a downloaded local material."""
from pathlib import Path

MAX_VIDEO_BYTES = 512 * 1024 * 1024


def validate_video(path):
    path = Path(path)
    total = path.stat().st_size
    if total > MAX_VIDEO_BYTES:
        raise ValueError('视频超过 512 MB，请联系维护人员')
    boxes = set()
    with path.open('rb') as stream:
        offset = 0
        while offset < total:
            stream.seek(offset)
            header = stream.read(8)
            if len(header) != 8:
                raise ValueError('视频文件不完整，请重试下载')
            size, kind = int.from_bytes(header[:4], 'big'), header[4:]
            minimum = 8
            if size == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    raise ValueError('视频文件不完整，请重试下载')
                size, minimum = int.from_bytes(extended, 'big'), 16
            elif size == 0:
                size = total - offset
            if size < minimum or offset + size > total:
                raise ValueError('视频格式无效或下载不完整，请重试下载')
            if kind == b'ftyp' and size < minimum + 8:
                raise ValueError('视频格式无效，请重试下载')
            if kind != b'mdat' or size > minimum:
                boxes.add(kind)
            offset += size
    if not {b'ftyp', b'moov', b'mdat'} <= boxes:
        raise ValueError('未获取到完整 MP4 视频，请重试下载')
