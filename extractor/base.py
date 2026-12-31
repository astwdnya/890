"""
extractor/base.py
─────────────────
رجیستری اکسترکتورها + ابزارهای مشترک.

هر سایت اکسترکتور خودش رو توی فایل جدا داره و اینجا ثبت می‌شه.
extract_fn امضای مشترک داره:

    async def extract_fn(url, keyword, kind, *, on_progress, should_stop, max_media)

    - url: لینک سایت/صفحه‌ای که کاربر داده
    - keyword: کیوورد جستجو
    - kind: "gif_photo" | "video" | "all"
    - on_progress(stats_dict): callback async — هر چند صفحه صدا زده می‌شه
    - should_stop(): callable — True یعنی کاربر توقف زده
    - max_media: سقف تعداد مدیا برای محافظت از ربات

    yield: {"kind": "photo"|"gif"|"video", "url": ..., "title": ..., "post_url": ...}
"""

import re
from typing import Callable, Dict, Optional
from urllib.parse import urlparse

# host → extract_fn
EXTRACTORS: Dict[str, Callable] = {}

MEDIA_EXT_PHOTO = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
MEDIA_EXT_GIF = (".gif",)
MEDIA_EXT_VIDEO = (".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v")


def normalize_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def is_extractable_url(url: str) -> bool:
    return normalize_host(url) in EXTRACTORS


def get_extractor_for_url(url: str) -> Optional[Callable]:
    return EXTRACTORS.get(normalize_host(url))


def detect_media_kind(url: str) -> str:
    """تشخیص نوع مدیا از روی پسوند."""
    low = (url or "").lower().split("?")[0]
    for e in MEDIA_EXT_GIF:
        if low.endswith(e):
            return "gif"
    for e in MEDIA_EXT_VIDEO:
        if low.endswith(e):
            return "video"
    return "photo"


def kind_allowed(item_kind: str, wanted: str) -> bool:
    """آیا این نوع مدیا با انتخاب کاربر (gif_photo/video/all) جور درمیاد؟"""
    if wanted == "all":
        return True
    if wanted == "gif_photo":
        return item_kind in ("photo", "gif")
    if wanted == "video":
        return item_kind == "video"
    return True


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()
