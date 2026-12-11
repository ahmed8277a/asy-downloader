"""A.S.Y DOWNLOADER — yt-dlp web app sized for a 512 MB / 0.1 CPU free instance.

Serves the Arabic RTL page from ./web and exposes:
  GET /api/info?url=...            -> title, duration, thumbnail, site
  GET /api/download?url=&mode=...  -> streams the file (720 / 360 / audio)

Deliberate limits for the free plan: one download at a time, 20 minute
videos, 720p max, 150 MB max file, no cookies and no login of any kind.
"""

import os
import shutil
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

FORMATS = {
    "720": "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]/b",
    "360": "b[height<=360][ext=mp4]/b[height<=360]/b",
    "audio": "ba[ext=m4a]/ba",
}

MESSAGES = {
    "bad_url": "اللينك مش صح. الصق لينك كامل بيبدأ بـ http.",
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
RATE_LOCK = threading.Lock()
RATE_HITS = {}


class JobError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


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


def rate_ok(ip):
    now = time.time()
    with RATE_LOCK:
        hits = [t for t in RATE_HITS.get(ip, []) if now - t < 600]
        if len(hits) >= RATE_LIMIT_PER_10_MIN:
            RATE_HITS[ip] = hits
            return False
        hits.append(now)
        RATE_HITS[ip] = hits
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
    url = clean_url(request.args.get("url"))
    if not url:
        return error_response("bad_url", 400)
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True}) as ydl:
            info = first_video(ydl.extract_info(url, download=False))
    except Exception as exc:  # noqa: BLE001 - yt-dlp raises many types
        app.logger.warning("info failed: %s", exc)
        return error_response(classify(exc))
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
    url = clean_url(request.args.get("url"))
    if not url:
        return error_response("bad_url", 400)
    if not rate_ok(request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()):
        return error_response("rate", 429)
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
    except Exception as exc:  # noqa: BLE001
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
