"""
diskwala_handler.py
──────────────────
هندلر اختصاصی DiskWala (diskwala.com) — ریورس‌انجینیر شده (🆕)

معماری سایت (RE — کل فرآیند مهندسی معکوس انجام شد):
  • diskwala.com یک SPA ری‌اکت است؛ صفحه‌ی /app/<24-hex-id> فقط متادیتا نشان
    می‌دهد و پلیر ندارد (ویدیو فقط در اپ موبایل/مینی‌اپ پخش می‌شود).
  • API وب:  https://udapi.diskwala.com/api/v1/
        POST /file/temp_info  {id}  → متادیتای فایل (نام سانسورشده، سایز، type)
  • API مصرف‌کننده (اپ موبایل):  https://api2.diskwala.net/api/diskwala/
        POST /download1  {link}     → شروع job
        GET  /status1?link=<enc>    → poll تا status=done → file.downloadUrl
        پاسخ‌ها ممکن است با AES-256-GCM رمز باشند: {_x:true, s:iv, h:tag, p:ct}
        کلید: e7109544dab612bd5b80b8a427ac474ba5541b9efff7a4ca1c8ef85df2489c23
  • auth مینی‌اپ: توکن = tgWebAppData (initData تلگرام) به‌صورت
    «Authorization: Bearer <initData>» + هدر «X-Bot-Id: diskwala».
    initData فقط از RequestAppWebViewRequest (متد user-only تلگرام) درمی‌آید؛
    ربات‌ها اجازه ندارد → به یک «Session کاربر تلگرام» نیاز است.
  • API دسکتاپ: https://ddudapidd.diskwala.com/api/v1/desktop/np_lelo
    با هدرهای Appicrypt (JWS-ES256 از WASM appicrypt-web) — کلیدهای AES پاسخ:
    «play_info» و «play_info+timeStamp+diskwalaapp». ⚠️ الان این مسیر روی سرور
    مرده است (404 برای همه، حتی اپ واقعی در مرورگر) — به‌عنوان fallback نگه داشته
    می‌شود.
  • کلیدهای رمزگشایی video-list دسکتاپ: «video_list» و «video_list+<id>+diskwalaapp»
    (CryptoJS passphrase → OpenSSL EVP_BytesToKey + AES-256-CBC)

این هندلر چه می‌کند:
  ۱) متادیتا را همیشه از temp_info می‌گیرد (بدون auth کار می‌کند).
  ۲) اگر متغیر محیطی DISKWALA_SESSION (Telethon StringSession یک «اکانت کاربر»)
     تنظیم شده باشد، مسیر کامل mini-app را اجرا می‌کند: توکن initData →
     download1 → poll status1 → دانلود مستقیم لینک S3.
  ۳) در غیر این صورت پیام راهنمای شفاف برمی‌گرداند.

ساختار URL: https://www.diskwala.com/app/<24-hex>
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import List, Optional, Tuple
from urllib.parse import quote, urlparse

from ._common import (
    ProgressCallback,
    cleanup_file,
    download_direct as _download_direct_impl,
    download_direct_multi as _download_direct_multi_impl,
    download_m3u8 as _download_m3u8_impl,
    download_with_ytdlp,
)

logger = logging.getLogger("DiskWalaHandler")

# ─── Site configuration ────────────────────────────────────

DISPLAY_NAME = "DiskWala"
DOMAIN = "diskwala.com"
HOMEPAGE = "https://www.diskwala.com/"

_URL_RE = re.compile(r"^https?://(?:www\.)?diskwala\.com/app/[a-fA-F0-9]{24}/?$", re.I)
_ID_RE = re.compile(r"[a-fA-F0-9]{24}")

ALLOWED_HOSTS = frozenset({"diskwala.com", "www.diskwala.com"})
# لینک نهایی روی S3/CDN خود دیسکوردای است — دامنه‌ها بعد از resolve چک می‌شوند
_DOWNLOAD_HOST_SUFFIXES = (
    ".diskwala.com",
    ".diskwala.net",
    ".revwala.com",
    "amazonaws.com",
    "cloudfront.net",
    "wasabisys.com",
    "backblazeb2.com",
)

# API endpoints
UDAPI_BASE = "https://udapi.diskwala.com/api/v1"
MINIAPP_API_BASE = "https://api2.diskwala.net/api/diskwala"
MINIAPP_DOWNLOAD = f"{MINIAPP_API_BASE}/download1"
MINIAPP_STATUS = f"{MINIAPP_API_BASE}/status1"
MINIAPP_BOT_USERNAME = os.environ.get("DISKWALA_BOT_USERNAME", "sky577bot")
MINIAPP_SHORT_NAME = os.environ.get("DISKWALA_APP_SHORT_NAME", "open")
MINIAPP_BOT_ID_HEADER = os.environ.get("DISKWALA_BOT_ID", "diskwala")

# 🆕 بک‌اند‌های عمومی resolver (سرویس‌های ثالث که AppiCrypt را دور می‌زنند)
# هر کدام ممکن است بالا/پایین باشند؛ زنجیره‌ای امتحان می‌شوند:
_DVD_RESOLVE_URL = os.environ.get(
    "DISKWALA_DVD_RESOLVE_URL", "https://diskwala-videodownloader.com/api/resolve"
)
_DISKWAALA_WREQUEST_URL = os.environ.get(
    "DISKWALA_WREQUEST_URL", "https://miniapp.diskwaala.com/api/wrequest"
)

# کلید AES-256-GCM پاسخ‌های رمز mینی‌اپ (از باندل JS استخراج شد)
_DISKWALA_AES_KEY_HEX = os.environ.get(
    "DISKWALA_AES_KEY_HEX",
    "e7109544dab612bd5b80b8a427ac474ba5541b9efff7a4ca1c8ef85df2489c23",
)

# ─── User session config (برای مسیر مینی‌اپ) ─────────────────
# DISKWALA_SESSION = Telethon StringSession از یک اکانت «کاربر» (نه ربات)
# DISKWALA_APP_ID / DISKWALA_API_HASH = api_id/api_hash همان اکانت
_USER_SESSION = os.environ.get("DISKWALA_SESSION", "")
_USER_APP_ID = int(os.environ.get("DISKWALA_APP_ID", "0"))
_USER_API_HASH = os.environ.get("DISKWALA_API_HASH", "")

_sanity_note = (
    "⚠️ دانلود مستقیم DiskWala به «Session اکانت کاربر تلگرام» نیاز دارد "
    "(ربات تلگرام اجازه‌ی باز کردن Mini App ندارد). "
    "متغیرهای DISKWALA_SESSION / DISKWALA_APP_ID / DISKWALA_API_HASH را تنظیم کن."
)


# ─── URL helpers ───────────────────────────────────────────


def is_diskwala_url(url: str) -> bool:
    """تشخیص URL صفحه‌ی اشتراک فایل DiskWala."""
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if host not in ALLOWED_HOSTS:
        return False
    return bool(_URL_RE.match(url.strip()))


def extract_file_id(url: str) -> Optional[str]:
    m = _ID_RE.search(url or "")
    return m.group(0) if m else None


# ─── Step 1: metadata (بدون auth) ───────────────────────────


async def fetch_temp_info(file_id: str) -> Tuple[Optional[dict], str]:
    """متادیتای فایل از udapi temp_info — بدون auth کار می‌کند."""
    import aiohttp

    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.post(
                f"{UDAPI_BASE}/file/temp_info",
                json={"id": file_id},
                headers={
                    "Content-Type": "application/json",
                    "Origin": HOMEPAGE.rstrip("/"),
                    "Referer": HOMEPAGE,
                    "User-Agent": "Mozilla/5.0",
                },
                timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                if resp.status != 200:
                    return None, f"temp_info HTTP {resp.status}"
                data = await resp.json(content_type=None)
                return data, ""
    except Exception as e:
        logger.warning("[DiskWala] temp_info error: %s", e)
        return None, str(e)


def _human_size(n: int) -> str:
    n = int(n or 0)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


# ─── Step 2: mini-app auth token (Telethon USER session) ────
# Telethon client روی event loop خودش lives → یک thread دائمی با loop مجزا

_auth_loop: Optional[asyncio.AbstractEventLoop] = None
_auth_loop_lock = threading.Lock()
_auth_loop_ready = threading.Event()
_telethon_client = None
_token_cache: dict = {"token": "", "fetched_at": 0.0}
_token_cache_lock = threading.Lock()
_TOKEN_TTL_SECONDS = 3000  # حدود ۵۰ دقیقه — محافظه‌کارانه


def _get_auth_loop() -> asyncio.AbstractEventLoop:
    global _auth_loop
    if _auth_loop is not None and _auth_loop.is_running():
        return _auth_loop
    with _auth_loop_lock:
        if _auth_loop is None or not _auth_loop.is_running():
            _auth_loop_ready.clear()

            def _run_forever():
                global _auth_loop
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                _auth_loop = loop
                _auth_loop_ready.set()
                loop.run_forever()

            t = threading.Thread(target=_run_forever, daemon=True, name="diskwala-auth")
            t.start()
            _auth_loop_ready.wait(timeout=5)
    return _auth_loop


def _get_telethon_client():
    """کلاینت Telethon کاربر (StringSession) — lazy."""
    global _telethon_client
    if _telethon_client is not None:
        return _telethon_client
    if not _USER_SESSION or not _USER_APP_ID or not _USER_API_HASH:
        raise RuntimeError("DISKWALA_SESSION/APP_ID/API_HASH not configured")
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    _telethon_client = TelegramClient(
        StringSession(_USER_SESSION), _USER_APP_ID, _USER_API_HASH
    )
    return _telethon_client


async def _get_init_data_token() -> str:
    """initData مینی‌اپ را با RequestAppWebViewRequest می‌گیرد (متد user-only)."""
    from telethon.tl.functions.messages import RequestAppWebViewRequest
    from telethon.tl.types import InputBotAppShortName, InputPeerSelf, DataJSON

    client = _get_telethon_client()
    if not client.is_connected():
        await client.connect()

    bot_entity = await client.get_input_entity(MINIAPP_BOT_USERNAME)
    result = await client(RequestAppWebViewRequest(
        peer=InputPeerSelf(),
        app=InputBotAppShortName(bot_id=bot_entity, short_name=MINIAPP_SHORT_NAME),
        platform="android",
        write_allowed=True,
        start_param="",
        theme_params=DataJSON("{}"),
    ))

    from urllib.parse import parse_qs, unquote, urlparse as _urlparse
    url = result.url
    frag = _urlparse(url).fragment
    qs = parse_qs(frag)
    if "tgWebAppData" in qs and qs["tgWebAppData"]:
        return qs["tgWebAppData"][0]
    if "tgWebAppData=" in frag:
        return unquote(frag.split("tgWebAppData=", 1)[1].split("&")[0])
    raise RuntimeError("Empty initData in mini app response")


async def get_auth_token() -> str:
    """توکن initData با کش TTL (thread-safe)."""
    now = time.monotonic()
    with _token_cache_lock:
        if _token_cache["token"] and (now - _token_cache["fetched_at"]) < _TOKEN_TTL_SECONDS:
            return _token_cache["token"]
    fut = asyncio.run_coroutine_threadsafe(_get_init_data_token(), _get_auth_loop())
    token = await asyncio.wrap_future(fut)
    with _token_cache_lock:
        _token_cache["token"] = token
        _token_cache["fetched_at"] = time.monotonic()
    return token


def invalidate_token_cache() -> None:
    with _token_cache_lock:
        _token_cache["token"] = ""
        _token_cache["fetched_at"] = 0.0


# ─── AES-GCM decryption (_x responses) ──────────────────────


def _decrypt_x(enc: dict) -> dict:
    """{_x:true, s:iv_hex, h:tag_hex, p:ct_hex} → dict اصلی."""
    if not enc.get("_x"):
        return enc
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = bytes.fromhex(_DISKWALA_AES_KEY_HEX)
    iv = bytes.fromhex(enc["s"])
    tag = bytes.fromhex(enc["h"])
    ct = bytes.fromhex(enc["p"])
    pt = AESGCM(key).decrypt(iv, ct + tag, None)
    return json.loads(pt.decode("utf-8"))


# ─── Step 3: resolve via mini-app API ───────────────────────


def _miniapp_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "X-Bot-Id": MINIAPP_BOT_ID_HEADER,
        "Origin": "https://miniapp.diskwala.net",
        "Referer": "https://miniapp.diskwala.net/",
        "Content-Type": "application/json",
        "Accept": "*/*",
        "User-Agent": "Mozilla/5.0",
    }


async def _miniapp_post(session, url, headers, payload):
    async with session.post(url, headers=headers, json=payload,
                            timeout=__import__("aiohttp").ClientTimeout(total=60)) as r:
        if r.status in (401, 403):
            invalidate_token_cache()
            raise PermissionError(f"DiskWala auth expired (HTTP {r.status})")
        data = await r.json(content_type=None)
        return data


async def resolve_via_miniapp(share_url: str) -> dict:
    """مسیر کامل مینی‌اپ: download1 → poll status1 → {name,size,downloadUrl}."""
    import aiohttp

    token = await get_auth_token()
    headers = _miniapp_headers(token)

    async with aiohttp.ClientSession() as sess:
        data = await _miniapp_post(sess, MINIAPP_DOWNLOAD, headers, {"link": share_url})
        if isinstance(data, dict) and data.get("_x"):
            data = _decrypt_x(data)
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "download1 ok=false"))

        # poll status1
        status_url = f"{MINIAPP_STATUS}?link={quote(share_url, safe='')}"
        deadline = time.monotonic() + 120
        interval = 1.0
        while time.monotonic() < deadline:
            async with sess.get(status_url, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=60)) as r:
                if r.status in (401, 403):
                    invalidate_token_cache()
                    raise PermissionError(f"auth expired while polling (HTTP {r.status})")
                sdata = await r.json(content_type=None)
            if isinstance(sdata, dict) and sdata.get("_x"):
                sdata = _decrypt_x(sdata)
            if not sdata.get("ok"):
                raise RuntimeError(sdata.get("error", "status1 ok=false"))
            st = str(sdata.get("status", "")).lower()
            if st == "done":
                file_obj = sdata.get("file") or {}
                if isinstance(file_obj, dict) and file_obj.get("_x"):
                    file_obj = _decrypt_x(file_obj)
                return file_obj
            if st == "error":
                raise RuntimeError(sdata.get("error", "DiskWala processing failed"))
            await asyncio.sleep(interval)
            interval = min(interval * 1.4, 3.0)
        raise TimeoutError("poll timeout (120s)")


# ─── 🆕 Step 2.5: public resolver backends (بدون auth) ──────


def _extract_dl_url(obj: dict) -> Optional[str]:
    """اولین URL دانلود معتبر از پاسخ بک‌اند‌های ثالث."""
    if not isinstance(obj, dict):
        return None
    for k in ("download_url", "downloadUrl", "stream_url", "streamUrl", "url", "dlink", "link"):
        v = obj.get(k)
        if isinstance(v, str) and v.startswith(("http://", "https://")):
            return v
    # تو در تو (مثلاً data / fileInfo)
    for v in obj.values():
        if isinstance(v, dict):
            found = _extract_dl_url(v)
            if found:
                return found
    return None


async def _resolve_via_dvd(url: str) -> Optional[dict]:
    """بک‌اند diskwala-videodownloader.com — POST /api/resolve."""
    import aiohttp

    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.post(
                _DVD_RESOLVE_URL,
                json={"url": url},
                headers={
                    "Content-Type": "application/json",
                    "Origin": "https://diskwala-videodownloader.com",
                    "Referer": "https://diskwala-videodownloader.com/",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                },
                timeout=aiohttp.ClientTimeout(total=45),
            ) as r:
                if r.status != 200:
                    logger.debug("[DiskWala] dvd backend HTTP %s", r.status)
                    return None
                data = await r.json(content_type=None)
        if isinstance(data, dict):
            durl = _extract_dl_url(data)
            if durl:
                return {
                    "url": durl,
                    "name": (data.get("title") or "").strip(),
                    "size": int(data.get("size") or 0),
                }
    except Exception as e:
        logger.debug("[DiskWala] dvd backend error: %s", e)
    return None


async def _resolve_via_diskwaala_miniapp(url: str) -> Optional[dict]:
    """بک‌اند miniapp.diskwaala.com (پل Telegram-side) — poll تا completed."""
    import aiohttp

    try:
        async with aiohttp.ClientSession() as sess:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                async with sess.post(
                    _DISKWAALA_WREQUEST_URL,
                    json={"url": url},
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Origin": "https://diskwaala.com",
                        "Referer": "https://diskwaala.com/video-player",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    },
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r:
                    if r.status != 200:
                        logger.debug("[DiskWala] diskwaala backend HTTP %s", r.status)
                        return None
                    data = await r.json(content_type=None)
                if not isinstance(data, dict):
                    return None
                st = str(data.get("status") or "").lower()
                if st == "processing":
                    await asyncio.sleep(2.0)
                    continue
                if st == "completed" or data.get("data"):
                    payload = data.get("data") or {}
                    durl = _extract_dl_url(payload)
                    if durl:
                        return {
                            "url": durl,
                            "name": (payload.get("name") or payload.get("title") or "").strip(),
                            "size": int(payload.get("size") or 0),
                        }
                return None
    except Exception as e:
        logger.debug("[DiskWala] diskwaala backend error: %s", e)
    return None


async def _resolve_via_public_backends(url: str) -> Optional[dict]:
    """زنجیره بک‌اند‌های عمومی — اولین URL معتبر را برمی‌گرداند."""
    for fn in (_resolve_via_dvd, _resolve_via_diskwaala_miniapp):
        try:
            result = await fn(url)
        except Exception as e:
            logger.debug("[DiskWala] backend %s crashed: %s", fn.__name__, e)
            result = None
        if result and result.get("url"):
            logger.info("[DiskWala] resolved via %s", fn.__name__)
            return result
    return None


# ─── Step 4: quality extraction (interface for bot.py) ──────


def _host_allowed_for_download(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith(s) for h, s in
               [(h, "") for h in ALLOWED_HOSTS] + [(s.lstrip("."), s) for s in _DOWNLOAD_HOST_SUFFIXES])


async def extract_diskwala_qualities(url: str) -> Tuple[List[dict], str]:
    """استخراج کیفیت از لینک DiskWala.

    Returns (qualities, title-or-error)."""
    fid = extract_file_id(url)
    if not fid:
        return [], "Invalid DiskWala URL"

    # ۱) متادیتا — همیشه
    info, err = await fetch_temp_info(fid)
    title = "DiskWala File"
    size = 0
    if info and isinstance(info.get("fileInfo"), dict):
        fi = info["fileInfo"]
        raw_name = fi.get("name") or ""
        # سانسورِ نام (حروف با * قاطی شده) — برای عنوان تمیز می‌شود ولی
        # اسم دقیق را نمی‌شود بازیابی کرد؛ اسپم نشود فقط زیباسازی می‌کنیم
        title = raw_name.replace("*", "").strip() or "DiskWala File"
        size = int(fi.get("size") or 0)
        ext = fi.get("extension") or "mp4"
        if not title.lower().endswith(ext.lower()):
            title = f"{title}.{ext}"
    else:
        logger.warning("[DiskWala] temp_info failed: %s", err)

    # ۲) بک‌اند‌های عمومی (بدون auth) — سریع‌ترین مسیر
    pub = await _resolve_via_public_backends(url)
    if pub and pub.get("url"):
        durl = pub["url"]
        if not _host_allowed_for_download(durl):
            logger.warning("[DiskWala] unexpected host: %s", (urlparse(durl).hostname or ""))
        name = pub.get("name") or title
        psize = int(pub.get("size") or 0) or size
        qualities: List[dict] = [{
            "label": f"📡 Original ({_human_size(psize)})" if psize else "📡 Original",
            "url": durl,
            "method": "direct",
            "headers": {"Referer": "https://www.diskwala.com/"},
        }]
        _SHARE_BY_DL[durl.split("?", 1)[0]] = url
        return qualities, (name[:80] or title)

    # ۳) مسیر کامل مینی‌اپ — فقط با user session
    if _USER_SESSION and _USER_APP_ID and _USER_API_HASH:
        try:
            file_obj = await resolve_via_miniapp(url)
            durl = None
            for k in ("downloadUrl", "download_url", "url", "link"):
                v = file_obj.get(k)
                if v:
                    durl = v
                    break
            name = file_obj.get("name") or file_obj.get("fileName") or title
            size = int(file_obj.get("size") or file_obj.get("fileSize") or size or 0)
            if not durl:
                return [], "no downloadUrl in miniapp response"
            if not _host_allowed_for_download(durl):
                logger.warning("[DiskWala] unexpected host: %s", (urlparse(durl).hostname or ""))
            qualities: List[dict] = [{
                "label": f"📡 Original ({_human_size(size)})" if size else "📡 Original",
                "url": durl,
                "method": "direct",
                "headers": {"Referer": "https://www.diskwala.com/"},
            }]
            logger.info("[DiskWala] resolved via miniapp: %s", name[:60])
            # نگه‌داشتن نقشه‌ی download-url → share-url برای re-resolve
            _SHARE_BY_DL[durl.split("?", 1)[0]] = url
            return qualities, name[:80] or title
        except PermissionError as e:
            logger.warning("[DiskWala] auth: %s", e)
            invalidate_token_cache()
            return [], f"⛔ {e} — { _sanity_note }"
        except Exception as e:
            logger.warning("[DiskWala] miniapp resolve failed: %s", e)
            return [], f"resolve failed: {e}"

    # ۴) بدون session و بدون بک‌اند زنده — پیام راهنمای صادقانه (≤150 کاراکتر)
    size_txt = f" ({_human_size(size)})" if size else ""
    return [], (
        f"{title}{size_txt} هست ولی DiskWala دانلود رو فقط از اپ رسمی‌ش "
        f"(با احراز device) میده؛ لینک رو به @DiskwaalaDownloaderBot هم بد"
    )


# ─── Step 5: download ───────────────────────────────────────


async def download_diskwala_direct(
    url: str, filepath: str, progress_cb: ProgressCallback
) -> Tuple[bool, str, int]:
    """دانلود مستقیم از لینک resolve شده (معمولاً S3/CDN).

    اگر لینک منقضی شده باشد، دوباره resolve می‌کنیم."""
    # ۱) دانلود مستقیم (multi-segment → single)
    success, error, size = await _download_direct_multi_impl(
        url, filepath, progress_cb, referer=HOMEPAGE
    )
    if success:
        return True, "", size
    cleanup_file(filepath)

    success, error, size = await _download_direct_impl(
        url, filepath, progress_cb, referer=HOMEPAGE
    )
    if success:
        return True, "", size
    cleanup_file(filepath)

    # ۲) re-resolve (لینک S3 ممکن است expiring باشد) و تلاش دوباره
    if _USER_SESSION and _USER_APP_ID and _USER_API_HASH:
        share = _SHARE_BY_DL.get(url.split("?", 1)[0])
        if share:
            try:
                file_obj = await resolve_via_miniapp(share)
                fresh = None
                for k in ("downloadUrl", "download_url", "url", "link"):
                    if file_obj.get(k):
                        fresh = file_obj[k]
                        break
                if fresh and fresh != url:
                    logger.info("[DiskWala] re-resolved fresh URL — retry")
                    success, error, size = await _download_direct_multi_impl(
                        fresh, filepath, progress_cb, referer=HOMEPAGE
                    )
                    if success:
                        return True, "", size
                    cleanup_file(filepath)
            except Exception as e:
                logger.warning("[DiskWala] re-resolve failed: %s", e)

    # ۳) fallback نهایی: yt-dlp
    success, error, size = await download_with_ytdlp(
        url, filepath, progress_cb, referer=HOMEPAGE
    )
    if success:
        return True, "", size
    cleanup_file(filepath)
    return False, error, 0


async def download_diskwala_m3u8(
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
diskwala_sessions: dict = {}

# نقشه‌ی download-url (بدون query) → share-url — برای re-resolve لینک‌های expiring
_SHARE_BY_DL: dict = {}
