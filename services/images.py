"""图片文件校验：确认文件是真正的图片，避免把错误页当图片发给 QQ。"""

from __future__ import annotations

from pathlib import Path

SIGNATURES = (
    b"\xff\xd8\xff",          # jpeg
    b"\x89PNG\r\n\x1a\n",     # png
    b"GIF87a",
    b"GIF89a",
)


def is_valid_image(path: str | Path) -> bool:
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if len(head) < 8:
        return False
    if head.startswith(SIGNATURES):
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return False
