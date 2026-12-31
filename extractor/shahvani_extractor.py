"""
extractor/shahvani_extractor.py
───────────────────────────────
اکسترکتور shahvani.com — کراول عمیق آرشیو عکس‌ها (RE شده)

معماری سایت (RE):
  • بخش عکس‌ها: https://shahvani.com/photos — لیست SPA با infinite-scroll.
  • صفحه‌بندی واقعی از داخل JS (photos-lit/timeline-*.js) بیرون کشیده شد:
        GET /photos/fragment?page=N
        پاسخ JSON: {"html": "<div data-photo-id=...>...", "hasMore": bool,
                    "nextPage": int|null}
    هر fragment ~۱۲-۳۰ پست عکس داره؛ آرشیو کامل ~۵۹۰۰ صفحه (~۷۵هزار پست)
    تا اولین روز ساخت سایت. page=N+1 پست‌های قدیمی‌تر رو می‌ده.
  • داخل هر بلاک:
        <div data-photo-id="N">
          <a href="/photo/<slug>" class="photos-link ...">عنوان</a>
          <div class="photos-meta">نویسنده · زمان</div>
          <a href="/media/photos/sent/<uid>/<hash>.jpg" class="photo-media-trigger">…</a>
  • مدیا مستقیم روی خود دامنه‌ست (/media/...) — gif و عکس.
  • تگ/سرچ اختصاصی وجود نداره → عنوان پست + متن بلاک با کیوورد match می‌شه.

خروجی: async generator آیتم‌های {kind, url, title, post_url}
"""

import asyncio
import logging
import os
import re
from typing import AsyncGenerator, Callable, Optional
from urllib.parse import urljoin

import aiohttp
from aiohttp import ClientTimeout

from .base import clean_text, detect_media_kind, kind_allowed, matches_any, normalize_host, parse_keywords

logger = logging.getLogger("Extractor.Shahvani")

HOSTS = {"shahvani.com"}
HOMEPAGE = "https://shahvani.com/"
FRAGMENT_URL = "https://shahvani.com/photos/fragment?page={page}"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

# ── گاردهای ایمنی کراول (علیه حلقه‌ی بی‌نهایت) ──
# اگه سایت شروع کنه به بلاک/محدودکردن (403/429) یا fragment همیشه hasMore=true برگردونه،
# حلقه‌ی قبلی تا ابد می‌چرخید: نه آیتمی می‌داد، نه تموم می‌شد → اکسترکت «گیر کرده» و
# task_running برای همیشه True می‌موند و /extract بعدی جواب نمی‌داد.
try:
    MAX_PAGES = int(os.environ.get("SHAHVANI_MAX_PAGES", "7000"))
    MAX_DEAD_BATCHES = int(os.environ.get("SHAHVANI_MAX_DEAD_BATCHES", "3"))
except ValueError:
    MAX_PAGES, MAX_DEAD_BATCHES = 7000, 3

_BLOCK_RE = re.compile(r'<div data-photo-id="(\d+)">(.*?)(?=<div data-photo-id="|\Z)', re.S)
_TITLE_RE = re.compile(r'<a href="(/photo/[^"]+)"[^>]*>([^<]+)</a>')
_META_RE = re.compile(r'<div class="photos-meta">\s*<span>([^<]+)</span>')
_MEDIA_RE = re.compile(r'<a href="(/media/[^"]+\.(?:jpg|jpeg|png|webp|gif|mp4|webm|mov))"', re.I)
_ALT_RE = re.compile(r'alt="([^"]+)"')


def is_shahvani_url(url: str) -> bool:
    return normalize_host(url) in HOSTS


async def _fetch_fragment(session: aiohttp.ClientSession, page: int, retries: int = 3):
    """یک fragment صفحه رو می‌گیره؛ (html, has_more, next_page) یا None."""
    for attempt in range(retries):
        try:
            async with session.get(
                FRAGMENT_URL.format(page=page),
                timeout=ClientTimeout(total=30),
                headers={"User-Agent": USER_AGENT, "Referer": HOMEPAGE},
            ) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                data = await r.json(content_type=None)
                html = data.get("html") or ""
                has_more = bool(data.get("hasMore"))
                next_page = data.get("nextPage") or 0
                return html, has_more, (int(next_page) if next_page else None)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("fragment page=%s attempt=%s failed: %s", page, attempt + 1, e)
            if attempt < retries - 1:
                await asyncio.sleep(1.5 * (attempt + 1))
    return None


def _parse_blocks(html: str):
    """بلاک‌های عکس رو از HTML fragment درمیاره."""
    out = []
    for m in _BLOCK_RE.finditer(html):
        pid, block = m.group(1), m.group(2)
        tm = _TITLE_RE.search(block)
        if not tm:
            continue
        slug = tm.group(1)
        title = clean_text(tm.group(2))
        alt_m = _ALT_RE.search(block)
        meta_m = _META_RE.search(block)
        author = clean_text(meta_m.group(1)) if meta_m else ""
        media = []
        seen = set()
        for mm in _MEDIA_RE.finditer(block):
            u = urljoin(HOMEPAGE, mm.group(1))
            if u not in seen:
                seen.add(u)
                media.append(u)
        out.append(
            {
                "photo_id": pid,
                "title": title,
                "alt": clean_text(alt_m.group(1)) if alt_m else "",
                "slug": slug,
                "author": author,
                "post_url": urljoin(HOMEPAGE, slug),
                "media": media,
                "block_text": clean_text(re.sub(r"<[^>]+>", " ", block)).lower(),
            }
        )
    return out


def _matches(item: dict, keywords: list) -> bool:
    """OR-match: هر کدوم از کیووردها در عنوان/slug/alt/متن بلاک — لیست خالی یعنی همه."""
    hay = " ".join(
        [item["title"], item["title"], item["slug"], item["alt"], item["block_text"]]
    )
    return matches_any(hay, keywords)


async def extract_shahvani(
    url: str,
    keyword,
    kind: str,
    *,
    on_progress: Optional[Callable] = None,
    should_stop: Optional[Callable] = None,
    max_media: int = 400,
    batch_size: int = 15,
) -> AsyncGenerator[dict, None]:
    """کراول کامل آرشیو عکس‌های shahvani — از صفحه ۱ تا آخر آرشیو یا توقف.

    keyword: یه رشته‌ی چندکیووردی («اجی استپ-سیس خواهر») یا لیست — منطق OR:
    هر پستی که «هر کدوم» از کیووردها رو داشته باشه مچ می‌شه (نه همه‌شون).

    🆕 صفحات به‌صورت دسته‌ای موازی گرفته می‌شن (batch_size صفحه هم‌زمان) —
    کراول کامل آرشیو از ~۱۰۰ دقیقه به ~۱۰-۱۵ دقیقه می‌رسه."""
    kws = parse_keywords(keyword) if isinstance(keyword, str) else [k.lower() for k in (keyword or [])]
    seen_urls: set = set()
    seen_photo_ids: set = set()
    failed_pages = 0
    dead_batches = 0
    matched_media = 0
    pages_done = 0
    posts_seen = 0
    page = 1

    headers = {"User-Agent": USER_AGENT, "Referer": HOMEPAGE}
    async with aiohttp.ClientSession(headers=headers) as session:
        while True:
            if should_stop and should_stop():
                logger.info("[Shahvani] stop requested at page %s", page)
                return
            if matched_media >= max_media:
                logger.info("[Shahvani] max_media reached (%s)", max_media)
                return
            if page > MAX_PAGES:
                logger.warning("[Shahvani] MAX_PAGES=%s reached — stopping crawl", MAX_PAGES)
                return

            # ── دسته‌ی موازی از صفحات ──
            batch_pages = list(range(page, page + batch_size))
            results = await asyncio.gather(
                *[_fetch_fragment(session, p) for p in batch_pages],
                return_exceptions=True,
            )

            archive_end = False
            batch_failed = 0
            batch_new_posts = 0
            for p_idx, frag in zip(batch_pages, results):
                if should_stop and should_stop():
                    return
                if isinstance(frag, BaseException) or frag is None:
                    logger.warning("[Shahvani] fragment page=%s failed — skipping", p_idx)
                    batch_failed += 1
                    failed_pages += 1
                    continue
                html, has_more, next_page = frag
                blocks = _parse_blocks(html)
                pages_done += 1

                if not blocks:
                    if not has_more:
                        archive_end = True
                    continue

                batch_new_posts += sum(1 for b in blocks if b["photo_id"] not in seen_photo_ids)
                seen_photo_ids.update(b["photo_id"] for b in blocks)
                posts_seen += len(blocks)
                for item in blocks:
                    if should_stop and should_stop():
                        return
                    if not _matches(item, kws):
                        continue
                    for media_url in item["media"]:
                        if should_stop and should_stop():
                            return
                        if media_url in seen_urls:
                            continue
                        seen_urls.add(media_url)
                        mkind = detect_media_kind(media_url)
                        if not kind_allowed(mkind, kind):
                            continue
                        matched_media += 1
                        yield {
                            "kind": mkind,
                            "url": media_url,
                            "title": item["title"],
                            "post_url": item["post_url"],
                            "author": item["author"],
                        }
                        if matched_media >= max_media:
                            logger.info("[Shahvani] max_media reached mid-batch")
                            return

                if not has_more or not next_page:
                    archive_end = True

            # ── گارد حلقه‌ی بی‌نهایت ──
            # کل دسته شکست خورده باشه (سایت بلاک/محدود کرده) یا هیچ پست جدیدی نیاورده باشه
            # (wrap-around)، «دسته‌ی مرده» حساب می‌شه؛ چند دسته‌ی پشت‌سرهمِ مرده = قطع کراول.
            if not archive_end and (batch_failed == len(batch_pages) or batch_new_posts == 0):
                dead_batches += 1
                if dead_batches >= MAX_DEAD_BATCHES:
                    logger.warning(
                        "[Shahvani] %s dead batches in a row (failed=%s, new_posts=0) — aborting crawl at page %s",
                        dead_batches, batch_failed, page,
                    )
                    archive_end = True
            else:
                dead_batches = 0

            pages_in_batch = len(batch_pages)
            if on_progress:
                try:
                    await on_progress(
                        {
                            "page": page + pages_in_batch - 1,
                            "pages_done": pages_done,
                            "posts_seen": posts_seen,
                            "matched_media": matched_media,
                            "failed_pages": failed_pages,
                            "has_more": not archive_end,
                        }
                    )
                except Exception:
                    pass

            if archive_end:
                logger.info("[Shahvani] archive end after page %s", page + pages_in_batch - 1)
                break
            page += pages_in_batch


async def extract_site(url: str, keyword: str, kind: str, **kw) -> AsyncGenerator[dict, None]:
    """ورودی عمومی — لینک سایت/صفحه رو به اکسترکتور مناسب وصل می‌کنه."""
    if is_shahvani_url(url):
        async for item in extract_shahvani(url, keyword, kind, **kw):
            yield item
    else:
        return
