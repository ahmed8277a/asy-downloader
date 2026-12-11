"""A.S.Y DOWNLOADER — yt-dlp web app sized for a 512 MB / 0.1 CPU free instance.

Serves the Arabic RTL page from ./web and exposes:
  GET /api/info?url=...            -> title, duration, thumbnail, site
  GET /api/download?url=&mode=...  -> streams the file (720 / 360 / audio)

Deliberate limits for the free plan: one download at a time, 20 minute
videos, 720p max, 150 MB max file, no cookies and no login of any kind.
"""

import ipaddress
import os
import shutil
import socket
import tempfile
import threading
import time
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, abort, jsonify, request, send_file, send_from_directory

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = APP_DIR
STATIC_FILES = {"index.html", "style.css", "app.js"}

MAX_DURATION = int(os.environ.get("MAX_DURATION_SECONDS", "1200"))
MAX_FILESIZE = int(os.environ.get("MAX_FILESIZE_MB", "150")) * 1024 * 1024
MAX_URL_LENGTH = 2048
RATE_LIMIT_PER_10_MIN = 8
INFO_RATE_LIMIT_PER_10_MIN = int(os.environ.get("INFO_RATE_LIMIT_PER_10_MIN", "20"))
MAX_INFO_CONCURRENCY = max(1, int(os.environ.get("MAX_INFO_CONCURRENCY", "2")))
ALLOWED_PORTS = {80, 443, 8080, 8443}

FORMATS = {
    "720": "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]/b",
    "360": "b[height<=360][ext=mp4]/b[height<=360]/b",
    "audio": "ba[ext=m4a]/ba",
}

MESSAGES = {
    "bad_url": "اللينك مش صح. الصق لينك كامل بيبدأ بـ http.",
    "blocked": "اللينك ده بيشاور على عنوان داخلي أو محجوز، والموقع مش بيسمح بيه.",
    "bot_challenge": "يوتيوب رفض الطلب من السيرفر (طلب تحقق إنك مش بوت). جرب منصة تانية.",
    "login_required": "الفيديو ده محتاج تسجيل دخول، والسيرفر مش بيسجل دخول.",
    "private": "الفيديو خاص أو مش متاح للعامة.",
    "unavailable": "الفيديو مش متاح أو اتحذف.",
    "unsupported": "الموقع ده مش مدعوم.",
    "too_long": "الفيديو أطول من الحد المسموح (20 دقيقة).",
    "too_big": "حجم الملف أكبر من الحد المسموح (150 ميجا).",
    "timeout": "الموقع اتأخر في الرد. جرب تاني.",
    "busy": "السيرفر بيحمّل فيديو تاني دلوقتي، استنى شوية وجرب تاني.",
    "rate": "طلبات كتير في وقت قصير. استنى شوية وجرب تاني.",
    "no_format": "الجودة دي مش متاحة للفيديو ده. جرب جودة تانية.",
    "failed": "حصلت مشكلة وأنا بجيب الفيديو. جرب لينك تاني.",
}

app = Flask(__name__, static_folder=None)
DOWNLOAD_SLOT = threading.Semaphore(1)
INFO_SLOTS = threading.Semaphore(MAX_INFO_CONCURRENCY)
RATE_LOCK = threading.Lock()
RATE_HITS = {}


class JobError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------------
# Destination checks (SSRF guard)
# ---------------------------------------------------------------------------

BLOCKED_MARKER = "asy-blocked-destination"

# Ranges the standard library does not already treat as private or reserved.
EXTRA_BLOCKED_NETS = [
    ipaddress.ip_network(net)
    for net in (
        "100.64.0.0/10",   # carrier-grade NAT / shared address space
        "192.0.0.0/24",    # IETF protocol assignments
        "192.88.99.0/24",  # 6to4 relay anycast
        "64:ff9b::/96",    # NAT64, can embed a private IPv4
        "2001::/32",       # Teredo
        "2002::/16",       # 6to4, can embed a private IPv4
    )
]

_LOCAL = threading.local()
_BLOCK_LOCK = threading.Lock()
_BLOCK_COUNT = [0]


class BlockedDestination(Exception):
    """A URL, or a redirect hop, pointed at a non-public address."""

    def __init__(self, host, ip):
        self.host = host
        self.ip = ip
        super().__init__("%s: %s -> %s" % (BLOCKED_MARKER, host or "?", ip or "?"))


def is_blocked_ip(raw):
    """True for loopback, private, link-local, multicast, reserved, CGNAT and
    cloud metadata addresses."""
    try:
        ip = ipaddress.ip_address(str(raw).split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return is_blocked_ip(ip.ipv4_mapped)
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    for net in EXTRA_BLOCKED_NETS:
        if ip.version == net.version and ip in net:
            return True
    return False


def _note_blocked(host, ip):
    _LOCAL.blocked = True
    with _BLOCK_LOCK:
        _BLOCK_COUNT[0] += 1
    app.logger.warning("refused non-public destination: %s -> %s", host, ip)


def _blocked_in_this_request():
    return bool(getattr(_LOCAL, "blocked", False))


def _reset_block_flag():
    _LOCAL.blocked = False


_real_getaddrinfo = socket.getaddrinfo


def guarded_getaddrinfo(host, port, *args, **kwargs):
    """Reject any DNS answer that contains a non-public address.

    Installed process-wide, so every connection yt-dlp opens is checked: the
    first URL, each redirect hop, and every downstream request. Resolving again
    on each connection also closes the DNS-rebinding gap.
    """
    infos = _real_getaddrinfo(host, port, *args, **kwargs)
    for info in infos:
        ip = info[4][0]
        if is_blocked_ip(ip):
            _note_blocked(str(host), ip)
            raise BlockedDestination(str(host), ip)
    return infos


def ensure_public_url(url):
    """Refuse a URL whose host is not public, before yt-dlp ever sees it."""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        raise BlockedDestination("", "")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise BlockedDestination(host, "bad port")
    if port not in ALLOWED_PORTS:
        raise BlockedDestination(host, "port %d" % port)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except BlockedDestination:
        raise
    except OSError:
        return url  # unknown host: let yt-dlp report it in its own words
    for info in infos:
        ip = info[4][0]
        if is_blocked_ip(ip):
            _note_blocked(host, ip)
            raise BlockedDestination(host, ip)
    return url


def clean_url(raw):
    url = (raw or "").strip()
    if not url or len(url) > MAX_URL_LENGTH:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


def classify(exc):
    text = str(exc).lower()
    if BLOCKED_MARKER in text or "blocked destination" in text:
        return "blocked"
    if "not a bot" in text or "sign in to confirm" in text or "confirm you" in text:
        return "bot_challenge"
    if "too many requests" in text or "http error 429" in text or "rate limit" in text:
        return "rate"
    if "login" in text or "logged" in text or "cookies" in text or "authentication" in text:
        return "login_required"
    if "private" in text:
        return "private"
    if "requested format is not available" in text:
        return "no_format"
    if "unsupported url" in text:
        return "unsupported"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if "larger than max" in text or "max-filesize" in text:
        return "too_big"
    if (
        "unavailable" in text
        or "not found" in text
        or "404" in text
        or "content isn" in text
        or "not available in your country" in text
        or "playback" in text
    ):
        return "unavailable"
    return "failed"


def error_response(code, status=422):
    return jsonify(error=code, message=MESSAGES.get(code, MESSAGES["failed"])), status


def client_ip():
    """Render appends the real client address to X-Forwarded-For, so the last
    entry is the one a caller cannot choose. The first entry is spoofable."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-1][:64]
    return (request.remote_addr or "?")[:64]


def rate_ok(bucket, ip, limit):
    now = time.time()
    key = (bucket, ip)
    with RATE_LOCK:
        hits = [t for t in RATE_HITS.get(key, []) if now - t < 600]
        if len(hits) >= limit:
            RATE_HITS[key] = hits
            return False
        hits.append(now)
        RATE_HITS[key] = hits
        if len(RATE_HITS) > 4096:
            for stale in [k for k, v in RATE_HITS.items() if not v or now - v[-1] >= 600]:
                RATE_HITS.pop(stale, None)
        return True


def base_opts():
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 1,
        "fragment_retries": 1,
        "concurrent_fragment_downloads": 1,
        "cachedir": False,
    }


def first_video(info):
    if info.get("_type") != "playlist":
        return info
    entries = [e for e in (info.get("entries") or []) if e]
    return entries[0] if entries else {}


@app.get("/api/info")
def api_info():
    _reset_block_flag()
    url = clean_url(request.args.get("url"))
    if not url:
        return error_response("bad_url", 400)
    if not rate_ok("info", client_ip(), INFO_RATE_LIMIT_PER_10_MIN):
        return error_response("rate", 429)
    if not INFO_SLOTS.acquire(blocking=False):
        return error_response("busy", 429)
    try:
        try:
            ensure_public_url(url)
            with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True}) as ydl:
                info = first_video(ydl.extract_info(url, download=False))
        except BlockedDestination:
            return error_response("blocked", 403)
        except Exception as exc:  # noqa: BLE001 - yt-dlp raises many types
            if _blocked_in_this_request():
                return error_response("blocked", 403)
            app.logger.warning("info failed: %s", exc)
            return error_response(classify(exc))
    finally:
        INFO_SLOTS.release()
    duration = int(info.get("duration") or 0)
    return jsonify(
        title=(info.get("title") or "فيديو")[:200],
        duration=duration,
        uploader=(info.get("uploader") or "")[:80],
        thumbnail=info.get("thumbnail") or "",
        site=info.get("extractor_key") or "",
        too_long=bool(duration and duration > MAX_DURATION),
        max_duration=MAX_DURATION,
    )


@app.get("/api/download")
def api_download():
    _reset_block_flag()
    url = clean_url(request.args.get("url"))
    if not url:
        return error_response("bad_url", 400)
    if not rate_ok("download", client_ip(), RATE_LIMIT_PER_10_MIN):
        return error_response("rate", 429)
    try:
        ensure_public_url(url)
    except BlockedDestination:
        return error_response("blocked", 403)
    mode = request.args.get("mode", "720")
    if mode not in FORMATS:
        mode = "720"
    if not DOWNLOAD_SLOT.acquire(blocking=False):
        return error_response("busy", 429)

    tmpdir = tempfile.mkdtemp(prefix="asy-")
    streaming = False
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True}) as ydl:
            info = first_video(ydl.extract_info(url, download=False))
        duration = int(info.get("duration") or 0)
        if duration and duration > MAX_DURATION:
            raise JobError("too_long")

        opts = {
            **base_opts(),
            "format": FORMATS[mode],
            "outtmpl": os.path.join(tmpdir, "%(title).80B.%(ext)s"),
            "max_filesize": MAX_FILESIZE,
        }
        if mode != "audio":
            opts["merge_output_format"] = "mp4"
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])

        files = [f for f in os.listdir(tmpdir) if not f.endswith((".part", ".ytdl"))]
        if not files:
            raise JobError("failed")
        path = os.path.join(tmpdir, files[0])
        if os.path.getsize(path) > MAX_FILESIZE:
            raise JobError("too_big")

        name = files[0]
        if mode != "audio" and not name.lower().endswith(".mp4"):
            name = os.path.splitext(name)[0] + ".mp4"
        response = send_file(path, as_attachment=True, download_name=name, conditional=False)
        streaming = True
        response.call_on_close(lambda: shutil.rmtree(tmpdir, ignore_errors=True))
        return response
    except JobError as exc:
        return error_response(exc.code)
    except BlockedDestination:
        return error_response("blocked", 403)
    except Exception as exc:  # noqa: BLE001
        if _blocked_in_this_request():
            return error_response("blocked", 403)
        app.logger.warning("download failed: %s", exc)
        return error_response(classify(exc))
    finally:
        if not streaming:
            shutil.rmtree(tmpdir, ignore_errors=True)
        DOWNLOAD_SLOT.release()


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.get("/<path:name>")
def static_file(name):
    if name not in STATIC_FILES:
        abort(404)
    return send_from_directory(WEB_DIR, name)


# Install the destination guard for the whole process. Every outbound socket
# yt-dlp opens goes through this, including redirect hops and CDN requests.
# The app must therefore run under a WSGI server that binds its listening
# socket before importing the app (gunicorn, as the Dockerfile does), not under
# the Flask dev server, which resolves its own bind address through here.
socket.getaddrinfo = guarded_getaddrinfo
