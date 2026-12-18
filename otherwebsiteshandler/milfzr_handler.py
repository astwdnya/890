"""
milfzr_handler.py
─────────────────
هندلر اختصاصی Milfzr (milfzr.com) — ریورس‌انجینیر شده (🆕)

معماری سایت (RE):
  • صفحه‌ی ویدیو (https://milfzr.com/<slug>) خودش فایل ویدیو رو داخل تگ
    <video><source src="/media/imported/YYYY/MM/DD/<slug>.mp4" type="video/mp4">
    داره (URL نسبی روی همون دامنه؛ FluidPlayer مستقیم همون رو پخش می‌کنه).
  • اگه لینک /media/ بدون هدرِ درست باز بشه، سرور به صفحه‌ی تبلیغاتی
    ریدایرکت می‌کنه — برای همین هندلر generic می‌گرفت
    «Got HTML page instead of file (redirected to ad)».
    دانلود با Referer https://milfzr.com/ + UA مرورگر مستقیم و درست کار می‌کنه.
  • پس: مستقیم از HTML صفحه استخراج می‌کنیم (بدون yt-dlp) و با Referer
    دانلود می‌کنیم. fallback ها هم داره.

ساختار URL: https://milfzr.com/<slug>
"""

import logging
import re
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp
from aiohttp import ClientTimeout

from ._common import (
    ProgressCallback,
    cleanup_file,
    default_user_agent as _default_user_agent,
    download_direct as _download_direct_impl,
    download_direct_multi as _download_direct_multi_impl,
    download_m3u8 as _download_m3u8_impl,
    download_with_ytdlp,
    fetch_html,
)

logger = logging.getLogger("MilfzrHandler")

HOMEPAGE = "https://milfzr.com/"

# استخراج ویدیو از صفحه — اول تگ <source>، بعد مسیر /media/، بعد هر mp4/m3u8 داخلی
_SOURCE_RE = re.compile(r'<source[^>]+src="([^"]+\.(?:mp4|m3u8))"', re.I)
_MEDIA_RE = re.compile(r'(?:src|href|data-src)="([^"]*/media/[^"]+\.(?:mp4|m3u8))"', re.I)
_GENERIC_RE = re.compile(r'(https?://(?:www\.)?milfzr\.com/[^"\'\s<>]+\.(?:mp4|m3u8))', re.I)
_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]*)"', re.I)
_TITLE_FALLBACK_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)


def is_milfzr_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ("milfzr.com", "www.milfzr.com")


def _absolutize(u: str) -> str:
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    if not u.startswith("/"):
        u = "/" + u
    return "https://milfzr.com" + u


async def extract_milfzr_qualities(url: str) -> Tuple[List[dict], str]:
    """استخراج ویدیو از صفحه‌ی milfzr — مستقیم از HTML (بدون yt-dlp)."""
    html, status = await fetch_html(url, referer=HOMEPAGE, visit_homepage_first=HOMEPAGE)
    if not html or status != 200:
        return [], f"failed to fetch page (HTTP {status})"

    video_url = None
    for pat in (_SOURCE_RE, _MEDIA_RE, _GENERIC_RE):
        m = pat.search(html)
        if m:
            video_url = _absolutize(m.group(1))
            break
    if not video_url:
        return [], "no <source> video tag found in page HTML"

    title = ""
    m = _TITLE_RE.search(html)
    if m:
        title = m.group(1).strip()
    if not title:
        m = _TITLE_FALLBACK_RE.search(html)
        if m:
            title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
    title = (title or "milfzr_video")[:120]

    ext = "m3u8" if ".m3u8" in video_url.lower() else "mp4"

    height, size_mb = 0, 0
    if ext == "mp4":
        height, size_mb = await _probe_mp4_info(video_url)

    # milfzr فقط «یک کیفیت» (mp4 اصلی آپلود) داره — لیبل واقعی رزولوشن + حجم
    if height:
        label = f"🎥 {height}p"
        if size_mb:
            label += f" • {size_mb}MB"
        label += " (کیفیت اصلی سایت)"
    elif size_mb:
        label = f"🎥 Video • {size_mb}MB (کیفیت اصلی سایت)"
    else:
        label = "🎥 Video (کیفیت اصلی سایت)"

    qualities = [
        {
            "label": label,
            "format_id": "best",
            "method": "direct" if ext == "mp4" else "m3u8",
            "url": video_url,
            "ext": ext,
            "height": height or 0,
        }
    ]
    return qualities, title


async def _probe_mp4_info(video_url: str) -> Tuple[int, int]:
    """پروب رزولوشن + حجم واقعی mp4 با درخواست Range (بدون دانلود کامل).

    Returns: (height, size_mb) — اگه نشد (0, 0)
    """
    import asyncio as _asyncio
    import tempfile as _tempfile
    import os as _os

    try:
        headers = {"User-Agent": _default_user_agent(), "Referer": HOMEPAGE}
        timeout = ClientTimeout(total=20)
        size_mb = 0
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.head(video_url, headers=headers, ssl=False, allow_redirects=True) as r:
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit():
                    size_mb = round(int(cl) / (1024 * 1024))

        height = 0
        tmp_path = ""
        try:
            fd, tmp_path = _tempfile.mkstemp(suffix=".mp4")
            _os.close(fd)
            async with aiohttp.ClientSession(timeout=ClientTimeout(total=30)) as s:
                async with s.get(
                    video_url,
                    headers={**headers, "Range": "bytes=0-2500000"},
                    ssl=False,
                    allow_redirects=True,
                ) as r:
                    data = await r.read()
            if len(data) > 100000:
                with open(tmp_path, "wb") as f:
                    f.write(data)
                proc = await _asyncio.create_subprocess_exec(
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=height", "-of", "csv=p=0", tmp_path,
                    stdout=_asyncio.subprocess.PIPE,
                    stderr=_asyncio.subprocess.DEVNULL,
                )
                out, _ = await _asyncio.wait_for(proc.communicate(), timeout=15)
                txt = out.decode(errors="replace").strip().splitlines()
                if txt and txt[0].strip().isdigit():
                    height = int(txt[0].strip())
        finally:
            if tmp_path and _os.path.exists(tmp_path):
                try:
                    _os.remove(tmp_path)
                except Exception:
                    pass
        return height, size_mb
    except Exception as e:
        logger.debug("milfzr probe failed: %s", e)
        return 0, 0


async def download_milfzr_direct(
    url: str, filepath: str, progress_cb: ProgressCallback
) -> Tuple[bool, str, int]:
    """دانلود مستقیم mp4 با Referer (بدون Referer → ریدایرکت تبلیغاتی).

    🆕 سرعت: بنچمارک نشون داد milfzr پهنای‌بند رو per-IP محدود می‌کنه
    (~1.9MB/s سقف — با ۸ و ۱۶ اتصال یکسانه، ۲۴ اتصال → Connection Reset).
    پس ۸ worker × chunkهای 10MB: همون سقف سرعت با اتصال‌های کمتر و پایدارتر.
    """
    # ۱) multi-segment (سریع)
    # 🆕 force_http11: هر worker اتصال TCP جداگانه می‌گیره — H2 multiplexing
    # روی سرور milfzr باعث «HTTP/2 stream error» و throttling مشترک می‌شد
    # 🆕 chunkهای 6MB: سرور بعد از ~200MB به‌ازای هر IP شروع به throttle می‌کنه؛
    # chunkهای کوچک‌تر = اتصال موازی بیشتر برای آخرین بخش (tail سریع‌تر)
    success, error, size = await _download_direct_multi_impl(
        url, filepath, progress_cb, referer=HOMEPAGE,
        num_workers=8, chunk_size=6 * 1024 * 1024, force_http11=True,
    )
    if success:
        return True, "", size
    cleanup_file(filepath)

    # ۲) single-stream
    success, error, size = await _download_direct_impl(
        url, filepath, progress_cb, referer=HOMEPAGE
    )
    if success:
        return True, "", size
    cleanup_file(filepath)

    # ۳) fallback: yt-dlp (URL مستقیم mp4 رو هم بلده)
    success, error, size = await download_with_ytdlp(
        url, filepath, progress_cb, referer=HOMEPAGE
    )
    if success:
        return True, "", size
    cleanup_file(filepath)
    return False, error, 0


async def download_milfzr_m3u8(
    url: str, filepath: str, progress_cb: ProgressCallback
) -> Tuple[bool, str, int]:
    success, error, size = await _download_m3u8_impl(
        url, filepath, progress_cb, referer=HOMEPAGE
    )
    if success:
        return True, "", size
    cleanup_file(filepath)
    return False, error, 0


# ─── Session store (برای _make_site_handler در bot.py) ──────
milfzr_sessions: dict = {}
