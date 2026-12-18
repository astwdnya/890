import asyncio
import json
import logging
import os
import re
import time
from typing import Dict, List, Optional, Tuple

import aiohttp
from aiohttp import ClientTimeout
from urllib.parse import urljoin

from otherwebsiteshandler.video_thumb import pick_best_thumb_url

logger = logging.getLogger("YtdlpHandler")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

ytdlp_sessions: Dict[str, dict] = {}


def is_xhamster_url(url: str) -> bool:
    return "xhamster.com" in url.lower() or "xhamster.desi" in url.lower()


def is_xvideos_url(url: str) -> bool:
    return "xvideos.com" in url.lower()


def is_pornhub_url(url: str) -> bool:
    return "pornhub.com" in url.lower()


def is_inxxx_url(url: str) -> bool:
    return "inxxx.com" in url.lower() or "inxxx.eu" in url.lower()


def is_hentaiheaven_url(url: str) -> bool:
    return "hentaiheaven.com" in url.lower()


def is_tube8_url(url: str) -> bool:
    return "tube8.com" in url.lower()


def is_pornhat_url(url: str) -> bool:
    return "pornhat.com" in url.lower()


def is_ytdlp_site_url(url: str) -> bool:
    return any(
        [
            is_xhamster_url(url),
            is_inxxx_url(url),
            is_hentaiheaven_url(url),
            is_tube8_url(url),
            is_pornhat_url(url),
        ]
    )


def get_site_name(url: str) -> str:
    if is_xhamster_url(url):
        return "xhamster"
    if is_inxxx_url(url):
        return "inxxx"
    if is_hentaiheaven_url(url):
        return "hentaiheaven"
    if is_tube8_url(url):
        return "tube8"
    if is_pornhat_url(url):
        return "pornhat"
    return "video"


# ══════════════ 🆕 XHamster RE extractor (2026-12) ══════════════
# xhamster آدرس‌های پخش رو با hex/base64 مبهم‌سازی کرده و yt-dlp فعلی
# (حتی 2026.12.06) نمی‌تونه decipher کنه ("No video formats found").
# ولی خود صفحه‌ی HTML لینک master m3u8 رو مستقیم به‌صورت
# <link rel="preload" href="https://video-nss-*.xhcdn.com/...m3u8">
# داره — پس بدون هیچ decipher ای مستقیم از HTML بیرونش می‌کشیم.
XH_MASTER_RE = re.compile(r'https://video-nss[^"\'\s<>]+?\.m3u8', re.IGNORECASE)
# پترن عمومی‌تر: هر m3u8 دیگه‌ای روی CDN های xh (اگه هاست عوض شد)
XH_MASTER_FALLBACK_RE = re.compile(r'https://[^"\'\s<>]*xhcdn[^"\'\s<>]*\.m3u8', re.IGNORECASE)


def _xh_pick_master(matches):
    """از بین matchهای HTML: ترجیح با _TPL_، بعد video-nss، بعد هر m3u8 دیگه."""
    if not matches:
        return None
    tpl = [u for u in matches if "_TPL_" in u]
    if tpl:
        return tpl[0]
    nss = [u for u in matches if "video-nss" in u]
    if nss:
        return nss[0]
    return matches[0]


async def _xh_fetch(url: str) -> str:
    """Fetch a page/manifest with browser-like headers."""
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": "https://xhamster.com/",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    timeout = ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as s:
        async with s.get(url, ssl=False) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            return await r.text(errors="replace")


async def _xh_resolve_master_async(url: str) -> Optional[str]:
    """Find the master m3u8 (with _TPL_ placeholder) inside the page HTML."""
    html = await _xh_fetch(url)
    matches = XH_MASTER_RE.findall(html) or XH_MASTER_FALLBACK_RE.findall(html)
    return _xh_pick_master(matches)


def _xh_parse_master(master_text: str, master_url: str) -> List[dict]:
    """Parse HLS master playlist -> [{'height', 'width', 'url'}]"""
    variants = []
    lines = master_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            res_m = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            j = i + 1
            while j < len(lines) and lines[j].strip().startswith("#"):
                j += 1
            if j < len(lines) and res_m:
                w, h = int(res_m.group(1)), int(res_m.group(2))
                vurl = urljoin(master_url, lines[j].strip())
                variants.append({"width": w, "height": h, "url": vurl})
        i += 1
    return variants


async def _extract_xhamster_hls(url: str) -> Tuple[List[dict], str, "Optional[str]"]:
    """Extract qualities directly from the page's embedded master m3u8."""
    html = await _xh_fetch(url)
    matches = XH_MASTER_RE.findall(html) or XH_MASTER_FALLBACK_RE.findall(html)
    if not matches:
        return [], "no m3u8 preload link in page", None
    master_url = _xh_pick_master(matches)
    master_text = await _xh_fetch(master_url)
    variants = _xh_parse_master(master_text, master_url)
    if not variants:
        return [], "master playlist has no variants", None

    title = ""
    tm = re.search(r'<meta property="og:title" content="([^"]*)"', html)
    if tm:
        title = tm.group(1)
    if not title:
        tm = re.search(r"<title>([^<]*)</title>", html)
        title = tm.group(1) if tm else ""
    import html as _html_mod
    title = re.sub(r"\s*\|\s*xHamster.*$", "", title, flags=re.IGNORECASE).strip()
    title = _html_mod.unescape(title)

    thumb = None
    tm = re.search(r'<meta property="og:image" content="([^"]*)"', html)
    if tm:
        thumb = tm.group(1)

    variants.sort(key=lambda v: v["height"], reverse=True)
    qualities = []
    for v in variants:
        qualities.append(
            {
                "label": f"🎥 {v['height']}p",
                "format_id": f"xh_{v['height']}",
                "method": "ytdlp",
                "ext": "mp4",
                "height": v["height"],
            }
        )
    return qualities, title, thumb


async def _xh_pick_variant(url: str, height: int) -> Optional[str]:
    """Re-resolve master (fresh signature) and pick the variant closest to height."""
    master_url = await _xh_resolve_master_async(url)
    if not master_url:
        return None
    master_text = await _xh_fetch(master_url)
    variants = _xh_parse_master(master_text, master_url)
    if not variants:
        return None
    if height:
        variants.sort(key=lambda v: abs(v["height"] - height))
    else:
        variants.sort(key=lambda v: v["height"], reverse=True)
    return variants[0]["url"]


async def _download_xhamster_hls(
    url: str, filepath: str, progress_cb, height: int
) -> Tuple[bool, str, int]:
    """Download the chosen xh variant m3u8 with yt-dlp native HLS."""
    await progress_cb("📥 **در حال دانلود با yt-dlp (32x Multi-Segment)...**")
    try:
        variant_url = await _xh_pick_variant(url, height)
        if not variant_url:
            return False, "xhamster m3u8 resolve failed", 0
        cmd = [
            "yt-dlp",
            "--no-warnings",
            "--quiet",
            "--progress",
            "--newline",
            "-N",
            "32",
            "--concurrent-fragments",
            "32",
            "-f",
            "best",
            "--add-header",
            f"User-Agent:{USER_AGENT}",
            "--add-header",
            "Referer:https://xhamster.com/",
            "-o",
            filepath,
            variant_url,
        ]
        return await _run_ytdlp_process(cmd, filepath, progress_cb)
    except Exception as e:
        return False, str(e)[:150], 0


async def extract_qualities_ytdlp(url: str) -> Tuple[List[dict], str, "Optional[str]"]:
    """
    Extract available qualities using yt-dlp --dump-json.
    Returns:
        (qualities, title, best_thumb_url)
        qualities: list of dict with keys: label, format_id, method, ext, height
        title: video title
    """
    # 🆕 XHamster: اول مسیر RE مستقیم (master m3u8 از HTML)، بعد fallback به yt-dlp
    if is_xhamster_url(url):
        try:
            q, t, th = await _extract_xhamster_hls(url)
            if q:
                return q, t, th
        except Exception as e:
            logger.warning(f"XHamster HLS extraction failed, falling back to yt-dlp: {e}")
    try:
        process = await asyncio.create_subprocess_exec(
            "yt-dlp",
            "--no-warnings",
            "--dump-json",
            "--skip-download",
            "--add-header",
            f"User-Agent:{USER_AGENT}",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        except asyncio.TimeoutError:
            try:
                process.kill()
                await process.wait()
            except Exception:
                pass
            return [], "yt-dlp timed out (30s)", None
        if process.returncode != 0:
            stderr_text = stderr.decode(errors="replace")[:300]
            return [], f"yt-dlp error: {stderr_text}", None

        try:
            data = json.loads(stdout.decode(errors="replace"))
        except json.JSONDecodeError:
            stderr_text = stderr.decode(errors="replace")[:300]
            return [], f"Failed to parse yt-dlp output: {stderr_text}", None
    except FileNotFoundError:
        return [], "yt-dlp not found on server", None
    except Exception as e:
        return [], str(e)[:120], None

    title = data.get("title", "") or ""
    if title:
        title = re.sub(
            r"\s*[-|]\s*(xhamster|inxxx|hentaihaven|tube8|pornhat)\.?(com|eu|xxx)?\s*$",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip()

    qualities = []
    seen_formats = set()

    formats = data.get("formats", [])
    if not formats:
        direct_url = data.get("url", "")
        if direct_url:
            qualities.append(
                {
                    "label": "🎥 Video (best)",
                    "format_id": "best",
                    "method": "ytdlp",
                    "ext": "mp4",
                    "height": 0,
                }
            )
            return qualities, title if title else "video", pick_best_thumb_url(data)
        return [], "No formats found", None

    formats.sort(
        key=lambda f: (f.get("height", 0) or 0, f.get("tbr", 0) or 0), reverse=True
    )

    for f in formats:
        vcodec = f.get("vcodec") or ""
        height = f.get("height", 0) or 0

        if not vcodec and height == 0:
            continue

        format_id = f.get("format_id", "")
        ext = f.get("ext", "mp4")
        tbr = f.get("tbr", 0) or 0
        filesize = f.get("filesize") or f.get("filesize_approx") or 0
        fps = f.get("fps", 0) or 0

        res_key = height or format_id
        if res_key in seen_formats:
            continue
        seen_formats.add(res_key)

        if height:
            label = f"🎥 {height}p"
        elif tbr:
            label = f"🎥 ~{int(tbr)}kbps"
        else:
            label = f"🎥 {format_id}"

        if fps > 30:
            label += f" {int(fps)}fps"
        if ext and ext not in ("mp4", "webm"):
            label += f" ({ext})"
        if filesize > 0:
            label += f" [{filesize // 1024 // 1024}MB]"

        qualities.append(
            {
                "label": label,
                "format_id": format_id,
                "method": "ytdlp",
                "ext": ext if ext else "mp4",
                "height": height,
            }
        )

    return qualities, title, pick_best_thumb_url(data)


def _parse_ytdlp_progress_msg(text: str) -> str:
    pct_m = re.search(r"(\d+\.?\d*)%", text)
    if not pct_m:
        return ""
    pct_str = pct_m.group(1)
    try:
        pct_num = float(pct_str)
        filled = int(pct_num / 5)
        bar = "█" * filled + "░" * (20 - filled)
    except (ValueError, TypeError):
        bar = "░" * 20

    size_m = re.search(r"of\s+~?\s*([\d\.]+\s*[KMGT]?i?B)", text, re.I)
    size_str = size_m.group(1) if size_m else ""

    speed_m = re.search(r"at\s+([\d\.]+\s*[KMGT]?i?B/s)", text, re.I)
    speed_str = speed_m.group(1) if speed_m else ""

    eta_m = re.search(r"ETA\s+([\d:]+)", text, re.I)
    eta_str = eta_m.group(1) if eta_m else ""

    line2 = []
    if size_str: line2.append(f"💾 {size_str}")
    if speed_str: line2.append(f"⚡ {speed_str}")
    line2_str = f"\n{'  •  '.join(line2)}" if line2 else ""

    line3_str = f"\n📊 {pct_str}%"
    if eta_str: line3_str += f"  •  ⏱ ETA: {eta_str}"

    return f"📥 **Downloading (via yt-dlp ⚡ 32x)...**\n`[{bar}]`{line2_str}{line3_str}"


async def _run_ytdlp_process(cmd, filepath: str, progress_cb) -> Tuple[bool, str, int]:
    """Run a yt-dlp subprocess, stream progress, validate output file."""
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    last_update = 0.0
    while True:
        line = await process.stdout.readline()
        if not line:
            break
        text = line.decode(errors="replace").strip()
        now = time.time()
        if now - last_update >= 2.0 and text:
            last_update = now
            parsed = _parse_ytdlp_progress_msg(text)
            if parsed:
                await progress_cb(parsed)
            else:
                await progress_cb(f"📥 **Downloading (via yt-dlp ⚡ 32x)...**\n`{text[:80]}`")

    remaining_stderr = await process.stderr.read()
    stderr_text = remaining_stderr.decode(errors="replace")

    await process.wait()
    if process.returncode != 0:
        return False, stderr_text[:300], 0

    if not os.path.exists(filepath):
        for ext in [".mp4", ".mkv", ".webm"]:
            alt = (
                filepath.replace(".mp4", ext)
                if ".mp4" in filepath
                else filepath + ext
            )
            if os.path.exists(alt):
                os.rename(alt, filepath)
                break

    if not os.path.exists(filepath):
        return False, "Output file not found", 0

    size = os.path.getsize(filepath)
    if size < 1024:
        return False, f"File too small ({size}B)", 0
    return True, "", size


async def download_with_ytdlp(
    url: str,
    format_id: str,
    filepath: str,
    progress_cb,
    height: int = 0,
) -> Tuple[bool, str, int]:
    """Download video using yt-dlp with the selected format.

    height: اگه مشخص باشه، انتخاب فرمت height-محور انجام می‌شه. format_idهای
    بعضی سایت‌ها (مثل XHamster) از tbr ساخته می‌شن و در هر درخواست عوض می‌شن،
    پس مچ‌کردن id قابل اعتماد نیست. ضمناً bestaudio وقتی هیچ فرمت audio-only
    وجود نداره مچ نمی‌شه و عبارت کامل به /best (بالاترین کیفیت) برمی‌گرده —
    همون باگی که باعث می‌شد فارغ از انتخاب کاربر، بالاترین کیفیت دانلود بشه.
    """
    # 🆕 XHamster: دانلود مستقیم variant m3u8 (سیگنچر فِرش موقع دانلود)
    if is_xhamster_url(url) and (format_id or "").startswith("xh_"):
        return await _download_xhamster_hls(url, filepath, progress_cb, height)
    await progress_cb("📥 **در حال دانلود با yt-dlp (32x Multi-Segment)...**")
    try:
        if height:
            # انتخاب height-محور: پایدارترین معیار بین درخواست‌ها؛
            # bestvideo اگه فرمت video-only + صدا موجود باشه merge می‌شه،
            # وگرنه best (ترجیحاً muxed با صدا) در همون height انتخاب می‌شه.
            format_spec = (
                f"bestvideo[height<={height}]+bestaudio/"
                f"best[height<={height}]/"
                f"bestvideo+bestaudio/best"
            )
        else:
            # مسیر قدیمی + exact-id قبل از best (به‌جای پرش مستقیم به بالاترین)
            format_spec = f"{format_id}+bestaudio/{format_id}/best"
        cmd = [
            "yt-dlp",
            "--no-warnings",
            "--quiet",
            "--progress",
            "--newline",
            "-N",
            "32",
            "--concurrent-fragments",
            "32",
            "-f",
            format_spec,
            "--add-header",
            f"User-Agent:{USER_AGENT}",
            "--add-header",
            f"Referer:{url}",
            "-o",
            filepath,
            url,
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        last_update = 0.0
        stderr_lines = []
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            text = line.decode(errors="replace").strip()
            now = time.time()
            if now - last_update >= 2.0 and text:
                last_update = now
                parsed = _parse_ytdlp_progress_msg(text)
                if parsed:
                    await progress_cb(parsed)
                else:
                    await progress_cb(f"📥 **Downloading (via yt-dlp ⚡ 32x)...**\n`{text[:80]}`")

        # collect remaining stderr
        remaining_stderr = await process.stderr.read()
        stderr_text = remaining_stderr.decode(errors="replace")

        await process.wait()
        if process.returncode != 0:
            return False, stderr_text[:300], 0

        if not os.path.exists(filepath):
            for ext in [".mp4", ".mkv", ".webm"]:
                alt = (
                    filepath.replace(".mp4", ext)
                    if ".mp4" in filepath
                    else filepath + ext
                )
                if os.path.exists(alt):
                    os.rename(alt, filepath)
                    break

        if not os.path.exists(filepath):
            return False, "Output file not found", 0

        size = os.path.getsize(filepath)
        if size < 1024:
            return False, f"File too small ({size}B)", 0
        return True, "", size
    except Exception as e:
        return False, str(e)[:150], 0
