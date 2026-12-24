"""Image descriptions supplied by a capture adapter's reader."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MIN_IMAGE_BYTES = 8 * 1024
KINDS = frozenset({"screenshot", "chart", "diagram", "photo", "document", "other"})


@dataclass(frozen=True)
class ImageRecord:
    kind: str
    visible_text: str
    summary: str
    uncertain: str


@dataclass(frozen=True)
class ImageResult:
    record: ImageRecord | None = None
    reason: str | None = None
    detail: str = ""


ImageReader = Callable[[bytes, str], ImageResult]


def image_suffix(name: str = "", filetype: str = "", mimetype: str = "") -> str:
    mime = mimetype.split(";", maxsplit=1)[0].strip().lower()
    mime_types = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/heic": ".heic",
    }
    extensions = {
        "png": ".png",
        "jpg": ".jpg",
        "jpeg": ".jpg",
        "gif": ".gif",
        "webp": ".webp",
        "heic": ".heic",
    }
    return mime_types.get(mime) or extensions.get(filetype.lower()) or extensions.get(Path(name).suffix[1:].lower(), "")


def parse_record(reply: str) -> ImageRecord:
    value = json.loads(reply)
    fields = {"kind", "visible_text", "summary", "uncertain"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("image reply must contain exactly the four requested fields")
    if not all(isinstance(value[key], str) for key in fields):
        raise ValueError("image reply fields must be strings")
    if value["kind"] not in KINDS or not value["summary"].strip():
        raise ValueError("image reply needs a known kind and a summary")
    return ImageRecord(**value)


def render_record(record: ImageRecord) -> str:
    text = record.summary + "\n\nVisible text:\n" + record.visible_text
    if record.uncertain:
        text += "\n\nUncertain:\n" + record.uncertain
    return text
