"""
extractor/
─────────
ماژول اکسترکتور ربات — کراول عمیق سایت‌ها برای پیدا کردن عکس/گیف/ویدیو
بر اساس کیوورد، از اولین صفحه‌ی آرشیو سایت تا آخرین صفحه‌ی فعلی.

سایت‌های پشتیبانی‌شده:
  - shahvani.com  (شاهوانی — آرشیو کامل بخش عکس‌ها با fragment pagination)

هر سایت یه فایل اختصاصی داره و توی base.py ثبت می‌شه:
  EXTRACTORS = {host: extract_fn}
"""

from .base import (
    EXTRACTORS,
    get_extractor_for_url,
    is_extractable_url,
)
from .shahvani_extractor import (
    is_shahvani_url,
    extract_shahvani,
)

__all__ = [
    "EXTRACTORS",
    "get_extractor_for_url",
    "is_extractable_url",
    "is_shahvani_url",
    "extract_shahvani",
]
