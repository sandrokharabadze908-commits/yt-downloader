"""YT downloader: add TikTok / Instagram Reels videos, get AI commentary scripts, export for Premiere Pro."""
import base64
import gc
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import credits
import discover
import premiere
import premiere_style
import voice

DATA = Path(os.environ.get("DATA_DIR", "./data")).resolve()
VIDEOS = DATA / "videos"
EXPORTS = DATA / "exports"
COOKIES = DATA / "cookies.txt"
DB = DATA / "library.json"
for d in (VIDEOS, EXPORTS):
    d.mkdir(parents=True, exist_ok=True)

# Sonnet 5.5: much funnier writing than Haiku, still quick at low effort and under a cent per clip.
# Set AI_MODEL to claude-haiku-5-5 (cheapest) or claude-opus-5-5 (strongest) to change it.
MODEL = os.environ.get("AI_MODEL", "claude-sonnet-5-5")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
MAX_FRAMES = int(os.environ.get("MAX_FRAMES", "24"))
# Fast, low-memory H.264 settings so encoding fits on a small free server.
# zerolatency = no lookahead / B-frame buffers: measured ~135 MB peak for a 1080x1920 clip vs ~320 MB before,
# so a conversion fits next to the app in the free plan's 512 MB. Files are a bit bigger; quality is the same.
# FFMPEG_THREADS: 1 on the small server; the Mac launcher sets 0 (= use every core) for much faster encodes.
THREADS = os.environ.get("FFMPEG_THREADS", "1")
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
        "-threads", THREADS]
DEC = ["-threads", THREADS]  # single-threaded decoding on the server: far fewer frame buffers in memory
WORK = threading.Lock()

lock = threading.Lock()
app = FastAPI(title="YT downloader")


@app.middleware("http")
async def password_gate(request: Request, call_next):
    """Whole site (page + API) behind one password. Any username works."""
    if APP_PASSWORD and request.url.path != "/healthz":
        ok = False
        h = request.headers.get("authorization", "")
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                ok = secrets.compare_digest(pw.encode(), APP_PASSWORD.encode())
            except Exception:  # noqa: BLE001
                ok = False
        if not ok:
            return Response("Password required", status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="YT downloader"'})
    return await call_next(request)


# ---------- tiny JSON "database" ----------
def load() -> dict:
    if DB.exists():
        return json.loads(DB.read_text())
    return {"order": [], "videos": {}}


def save(db: dict):
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=2))
    tmp.replace(DB)


def update(vid: str, **fields):
    with lock:
        db = load()
        if vid in db["videos"]:
            db["videos"][vid].update(fields)
            save(db)


def get(vid: str) -> dict:
    db = load()
    if vid not in db["videos"]:
        raise HTTPException(404, "Video not found")
    return db["videos"][vid]


def safe_name(s: str) -> str:
    s = re.sub(r"[^\w\- ]+", "", s).strip().replace(" ", "_")
    return (s or "video")[:60]


# ---------- helpers ----------
def run(cmd: list[str], timeout: float | None = None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("This step took too long on the free server and was stopped.") from e
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout)[-1500:])
    return r.stdout


def probe(path: Path) -> dict:
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)])
    info = json.loads(out)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), {})
    num, den = (v.get("r_frame_rate", "30/1").split("/") + ["1"])[:2]
    return {
        "duration": float(info["format"].get("duration", 0)),
        "width": int(v.get("width", 1920)),
        "height": int(v.get("height", 1080)),
        "fps": round(float(num) / float(den or 1), 3) if float(den or 1) else 30.0,
    }


def has_audio(p: Path) -> bool:
    return "audio" in run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(p)])


def friendly_error(msg: str) -> str:
    low = msg.lower()
    if "instagram" in low and any(k in low for k in ("login", "log in", "rate-limit", "rate limit", "empty media",
                                                       "not available", "cookies", "401", "403")):
        return ("Instagram blocked the download because this server isn't logged in. Fix: while logged in to "
                "instagram.com, export a cookies.txt file and upload it with the Site cookies button, then try again.")
    if "tiktok" in low and any(k in low for k in ("login", "log in", "cookies", "403", "blocked", "unable to extract")):
        return ("TikTok blocked the download from this server. Fix: export a cookies.txt from tiktok.com and upload it "
                "with the Site cookies button, then try again.")
    if "timed out" in low or "timeout" in low:
        return "The site took too long to answer. Please try again in a minute."
    if "private" in low:
        return "This video is private or was removed."
    return msg[-600:]


def ydl_opts(**extra) -> dict:
    # Short timeouts and few retries: a blocked site should fail in seconds, not hang the queue.
    opts = {"quiet": True, "noprogress": True, "noplaylist": True, "socket_timeout": 20,
            "retries": 2, "extractor_retries": 1, "fragment_retries": 2, **extra}
    if COOKIES.exists():
        opts["cookiefile"] = str(COOKIES)
    return opts


# ---------- links & embeds (adding a link is instant: nothing is downloaded yet) ----------
def allowed_link(url: str) -> bool:
    """Only TikTok videos and Instagram Reels are accepted."""
    if not re.match(r"^https?://", url, re.I):
        return False
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return True  # includes www., m., vm. and vt. short links
    if host in ("instagram.com", "www.instagram.com", "m.instagram.com"):
        return bool(re.match(r"^/(?:[\w.]+/)?(reel|reels|p|tv)/[\w-]+", u.path))
    return False


def resolve_short(url: str) -> str:
    """vm.tiktok.com / vt.tiktok.com links redirect to the full video URL."""
    host = (urlparse(url).hostname or "").lower()
    if host in ("vm.tiktok.com", "vt.tiktok.com") or "/t/" in urlparse(url).path:
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.geturl()
        except Exception:  # noqa: BLE001
            return url
    return url


def embed_url(url: str) -> str | None:
    m = re.search(r"tiktok\.com/.*?/video/(\d+)", url)
    if m:
        return f"https://www.tiktok.com/embed/v2/{m.group(1)}"
    m = re.search(r"instagram\.com/(?:[\w.]+/)?(reel|reels|p|tv)/([\w-]+)", url)
    if m:
        kind = "p" if m.group(1) == "p" else "reel"
        return f"https://www.instagram.com/{kind}/{m.group(2)}/embed/"
    return None


EXPORTING: list[str] = []  # running export jobs: previews wait while this isn't empty
# Previews are small 480p copies (a few MB each) and mostly wait on the network, so several download at once.
# Three keeps the free 512 MB server safe; set PREVIEW_PARALLEL on Render to change it.
PREVIEW_PARALLEL = max(1, int(os.environ.get("PREVIEW_PARALLEL", "3")))
PREVIEW = threading.Semaphore(PREVIEW_PARALLEL)
SHEET = threading.Lock()  # the 8-moment image is made one at a time: it is the CPU-heavy step


class _AllPreviewSlots:
    """A full download (prepare) takes every preview slot, so no preview runs beside it."""
    def __enter__(self):
        for _ in range(PREVIEW_PARALLEL):
            PREVIEW.acquire()

    def __exit__(self, *exc):
        for _ in range(PREVIEW_PARALLEL):
            PREVIEW.release()


ALL_PREVIEW_SLOTS = _AllPreviewSlots()
PREVIEW_THREADS: dict[str, threading.Thread] = {}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36"}


def _get(url: str, timeout: float = 8) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(8_000_000)


def image_type(b: bytes) -> str | None:
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:4] == b"GIF8":
        return "image/gif"
    return None


LOGIN_WALL = re.compile(r"^\s*(?:log\s*in|login|sign\s*up)\b.*instagram|^\s*instagram\s*$|^\s*(?:log\s*in|login)\s*$", re.I)


def is_login_wall(text: str | None) -> bool:
    """Instagram shows its login page instead of the post to servers it doesn't trust. Its title is useless."""
    return bool(text) and bool(LOGIN_WALL.search(text.strip()))


def html_is_login_wall(html: str) -> bool:
    return ("/accounts/login" in html and "EmbeddedMedia" not in html and "video_url" not in html) or \
        bool(re.search(r"<title>\s*(?:Login|Log in)\s*[•·|-]\s*Instagram", html, re.I))


def ig_code(url: str) -> str:
    m = re.search(r"instagram\.com/(?:[\w.]+/)?(?:reel|reels|p|tv)/([\w-]+)", url or "")
    return m.group(1) if m else ""


def fallback_title(v: dict) -> str:
    if "instagram.com" in v.get("url", ""):
        h = v.get("handle")
        return f"Instagram reel{' by @' + h if h else ''} · {ig_code(v['url'])}"
    return v.get("url", "")


def _save_cover(folder: Path, url: str, fields: dict) -> bool:
    try:
        b = _get(url)
    except Exception:  # noqa: BLE001
        return False
    if not image_type(b):
        return False
    (folder / "cover").write_bytes(b)
    fields["cover_type"] = image_type(b)
    return True


def apify_look(vid: str) -> bool:
    """Last resort (only if APIFY_TOKEN is set): Apify fetches the clip's cover and caption, about $0.003."""
    if not discover.token():
        return False
    v = get(vid)
    try:
        d = discover.lookup(v["url"])
    except Exception:  # noqa: BLE001
        return False
    if not d:
        return False
    fields = {}
    if d.get("caption"):
        fields["caption"] = d["caption"]
    if d.get("author") and not v.get("channel"):
        fields["channel"] = d["author"]
    if d.get("thumb"):
        _save_cover(VIDEOS / vid, d["thumb"], fields)
    if fields:
        update(vid, **fields)
    return bool((VIDEOS / vid / "cover").exists() or fields.get("caption"))


def handle_from_url(url: str) -> str:
    """The creator's username when the link itself names it (instagram.com/<user>/reel/..., tiktok.com/@<user>/...)."""
    m = re.search(r"tiktok\.com/@([\w.\-]+)", url or "")
    if m:
        return m.group(1)
    m = re.search(r"instagram\.com/([\w.]+)/(?:reel|reels|p|tv)/", url or "")
    if m and m.group(1).lower() not in ("reel", "reels", "p", "tv", "explore", "stories"):
        return m.group(1)
    return ""


def handle_from_info(url: str, info: dict) -> str:
    """yt-dlp details: Instagram keeps the username in 'channel', TikTok in 'uploader'."""
    key = "uploader" if "tiktok.com" in (url or "") else "channel"
    h = str(info.get(key) or "").strip().lstrip("@")
    return h if re.fullmatch(r"[\w.\-]{1,40}", h) else ""


def find_handle(vid: str) -> str:
    """The @handle to credit on the video. Uses what is known already; otherwise one quick public lookup (free)."""
    v = get(vid)
    if v.get("handle"):
        return v["handle"]
    h = handle_from_url(v["url"])
    if not h:
        try:
            if "tiktok.com" in v["url"]:
                d = json.loads(_get("https://www.tiktok.com/oembed?url=" + urllib.parse.quote(v["url"], safe="")))
                h = d.get("author_unique_id") or ""
            else:
                m = re.search(r"instagram\.com/(?:[\w.]+/)?(?:reel|reels|p|tv)/([\w-]+)", v["url"])
                if m:
                    html = _get(f"https://www.instagram.com/p/{m.group(1)}/embed/captioned/").decode("utf-8", "ignore")
                    u = re.search(r'class="UsernameText"[^>]*>([^<]+)<', html)
                    h = u.group(1).strip() if u else ""
        except Exception:  # noqa: BLE001
            h = ""
    if not h and re.fullmatch(r"[\w.\-]{1,40}", (v.get("channel") or "").lstrip("@")):
        h = v["channel"].lstrip("@")   # Discover and the embed page store the username here
    if h:
        update(vid, handle=h)
    return h


def quick_look(vid: str):
    """A couple of seconds, no yt-dlp: the clip's caption and cover image from the platform's public embed data.
    Used when the low-res copy is slow or blocked, so AI write never waits long."""
    v = get(vid)
    folder = VIDEOS / vid
    folder.mkdir(parents=True, exist_ok=True)
    fields, thumb_url = {}, v.get("cover_url")
    url = v["url"]
    if thumb_url and _save_cover(folder, thumb_url, fields):
        thumb_url = None
    try:
        if (folder / "cover").exists() and v.get("caption"):
            pass
        elif "tiktok.com" in url:
            d = json.loads(_get("https://www.tiktok.com/oembed?url=" + urllib.parse.quote(url, safe="")))
            fields = {"caption": d.get("title") or "", "channel": d.get("author_name") or "",
                      "handle": v.get("handle") or d.get("author_unique_id") or ""}
            thumb_url = d.get("thumbnail_url")
        else:
            m = re.search(r"instagram\.com/(?:[\w.]+/)?(?:reel|reels|p|tv)/([\w-]+)", url)
            if m:
                html = _get(f"https://www.instagram.com/p/{m.group(1)}/embed/captioned/").decode("utf-8", "ignore")
                if html_is_login_wall(html):
                    raise RuntimeError("login wall")
                img = re.search(r'class="EmbeddedMediaImage"[^>]*src="([^"]+)"', html) or \
                    re.search(r'<img[^>]+src="([^"]+)"[^>]*class="EmbeddedMediaImage"', html)
                thumb_url = img and img.group(1).replace("&amp;", "&")
                cap = re.search(r'<div class="Caption">(.*?)<div class="CaptionComments">', html, re.S)
                if cap:
                    fields["caption"] = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cap.group(1))).strip()[:1500]
                user = re.search(r'class="UsernameText"[^>]*>([^<]+)<', html)
                if user:
                    fields["channel"] = user.group(1)
                    if not v.get("handle"):
                        fields["handle"] = user.group(1).strip()
    except Exception:  # noqa: BLE001
        pass
    if thumb_url and not (folder / "cover").exists():
        _save_cover(folder, thumb_url, fields)
    if not (folder / "cover").exists() and "instagram.com" in url:
        # Instagram shows link previews (og:image / og:description) to link-preview bots without a login.
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "facebookexternalhit/1.1"})
            with urllib.request.urlopen(req, timeout=10) as r:
                html = r.read(2_000_000).decode("utf-8", "ignore")
            img = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)
            desc = re.search(r'<meta[^>]+property="og:(?:title|description)"[^>]+content="([^"]+)"', html)
            if html_is_login_wall(html) or (desc and is_login_wall(desc.group(1))):
                img = desc = None   # Instagram's login page, not the post: its logo and "Login • Instagram" are useless
            if img:
                _save_cover(folder, img.group(1).replace("&amp;", "&"), fields)
            if desc and not fields.get("caption"):
                import html as _h
                fields["caption"] = _h.unescape(desc.group(1))[:1500]
        except Exception:  # noqa: BLE001
            pass
    if is_login_wall(fields.get("caption")):
        fields.pop("caption")
    if fields.get("caption") and (v.get("title") in (None, "", url) or is_login_wall(v.get("title"))):
        fields["title"] = fields["caption"][:120]
    fields = {k: val for k, val in fields.items() if val}
    if fields:
        update(vid, **fields)


def instagram_video_url(url: str) -> str | None:
    """A direct link to the clip's mp4 without yt-dlp, for when Instagram blocks yt-dlp on this server.
    1) Instagram's public embed page (free; it is how the cover image already loads). 2) Apify, if APIFY_TOKEN is
    set (about $0.003, covered by Apify's free monthly credit)."""
    m = re.search(r"instagram\.com/(?:[\w.]+/)?(?:reel|reels|p|tv)/([\w-]+)", url)
    if not m:
        return None
    try:
        html = _get(f"https://www.instagram.com/p/{m.group(1)}/embed/captioned/", timeout=15).decode("utf-8", "ignore")
        v = re.search(r'video_url\\*"\s*:\s*\\*"(https?:.+?)\\*"', html)
        if v:
            raw = v.group(1)
            for _ in range(3):
                raw = raw.replace("\\\\", "\\")
            raw = raw.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
            if raw.startswith("http"):
                return raw
    except Exception:  # noqa: BLE001
        pass
    if discover.token():
        try:
            d = discover.lookup(url)
            if d and d.get("video"):
                return d["video"]
        except Exception:  # noqa: BLE001
            pass
    return None


def fetch_direct(url: str, dest: Path, limit: int = 300_000_000) -> bool:
    """Stream a direct video link to disk. True if it looks like a real video file."""
    req = urllib.request.Request(url, headers={**UA, "Referer": "https://www.instagram.com/"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        n = 0
        while chunk := r.read(1 << 16):
            n += len(chunk)
            if n > limit:
                break
            f.write(chunk)
    return dest.stat().st_size > 10_000


def instagram_fallback(url: str, dest: Path) -> bool:
    if "instagram.com" not in url:
        return False
    vurl = instagram_video_url(url)
    if not vurl:
        return False
    part = dest.with_suffix(".part")   # the player only sees the file once it is complete
    try:
        if fetch_direct(vurl, part):
            part.replace(dest)
            return True
    except Exception:  # noqa: BLE001
        pass
    part.unlink(missing_ok=True)
    return False


def ensure_preview(vid: str, wait: float = 0) -> bool:
    """Start the background preview (once) and wait up to `wait` seconds. True if the 8-moment sheet is ready."""
    sheet = VIDEOS / vid / "sheet.jpg"
    if sheet.exists():
        return True
    with lock:
        t = PREVIEW_THREADS.get(vid)
        if t is None or not t.is_alive():
            t = threading.Thread(target=prefetch, args=(vid,), daemon=True)
            PREVIEW_THREADS[vid] = t
            t.start()
    if wait:
        t.join(wait)
    return sheet.exists()


def fetch_preview(vid: str):
    """Right after a link is added: read its details and grab a tiny low-res copy (a few MB, no conversion),
    then make one contact-sheet image of 8 moments. That is all the AI needs, so "AI write" is quick later.
    Failure is fine here; the AI button will report it."""
    folder = VIDEOS / vid
    sheet = folder / "sheet.jpg"
    if sheet.exists():
        return
    update(vid, preview_state="queued")
    while True:
        while EXPORTING:   # an export is running: it goes first (one heavy job at a time on the free server)
            time.sleep(3)
        PREVIEW.acquire()
        if EXPORTING:      # an export started while we waited in line: let it go first
            PREVIEW.release()
            time.sleep(1)
            continue
        break
    try:
        if sheet.exists():
            return
        v = get(vid)
        update(vid, preview_state="downloading")
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob("preview.*"):
            old.unlink()
        insta = "instagram.com" in v["url"]
        # Instagram without cookies: yt-dlp is almost always blocked on cloud servers, so try the quick direct
        # route (Instagram's public embed data) first. It takes a few seconds and is free.
        direct = insta and not COOKIES.exists() and instagram_fallback(v["url"], folder / "preview.mp4")
        # Separate process with a hard time limit, so a stuck site can never hold up the queue (or an export).
        import sys
        cmd = [sys.executable, "-m", "yt_dlp", "-J", "--no-simulate", "--no-playlist", "--no-progress",
               "--no-warnings", "--socket-timeout", "15", "--retries", "1", "--extractor-retries", "1",
               "-o", str(folder / "preview.%(ext)s"), "-f", "b/bv*+ba", "-S", "+res:480,ext:mp4",
               "--merge-output-format", "mp4"]
        if COOKIES.exists():
            cmd += ["--cookies", str(COOKIES)]
        r, failed, why = None, False, ""
        if not direct:
            try:
                r = subprocess.run(cmd + [v["url"]], capture_output=True, text=True, timeout=45 if insta else 90)
                failed, why = r.returncode != 0, (r.stderr or r.stdout or "Couldn't fetch this clip.")
            except subprocess.TimeoutExpired:
                failed, why = True, "The site took too long to answer. Please try again in a minute."
        info = {}
        if failed:
            # Instagram often blocks yt-dlp on cloud servers: get the mp4 straight from Instagram instead.
            for old in folder.glob("preview.*"):
                old.unlink()
            if insta and COOKIES.exists() and instagram_fallback(v["url"], folder / "preview.mp4"):
                pass
            elif insta:
                raise RuntimeError(
                    "Instagram showed this server its login page instead of the reel, so the clip couldn't be "
                    "fetched. Free fix: while logged in to instagram.com in your browser, export cookies.txt "
                    "(e.g. with the 'Get cookies.txt LOCALLY' extension) and upload it with the Site cookies "
                    "button, then press Try again."
                    + (" Your uploaded cookies may have expired: export fresh ones." if COOKIES.exists() else ""))
            else:
                raise RuntimeError(friendly_error(why))
        elif r is not None:
            try:
                info = json.loads(r.stdout.strip().splitlines()[-1])
            except Exception:  # noqa: BLE001
                info = {}
        fields = {"channel": info.get("uploader") or "", "thumbnail": info.get("thumbnail"),
                  "description": info.get("description") or ""}
        if not v.get("handle") and handle_from_info(v["url"], info):
            fields["handle"] = handle_from_info(v["url"], info)
        new_title = info.get("title") or info.get("description") or ""
        if (v.get("title") in (None, "", v["url"]) or is_login_wall(v.get("title"))) and new_title \
                and not is_login_wall(new_title):
            fields["title"] = new_title[:120]
        if not v.get("embed") and info.get("webpage_url"):
            fields["embed"] = embed_url(info["webpage_url"])
        src = next((p for p in folder.glob("preview.*") if p.suffix in (".mp4", ".webm", ".mkv", ".mov")), None)
        if src is None:
            raise RuntimeError("Couldn't fetch this clip.")
        dur = probe(src)["duration"] or float(info.get("duration") or 0) or 10.0
        if not v.get("prepared"):
            fields["duration"] = dur
        # One ffmpeg pass: 8 evenly spaced frames, small, tiled 4x2 into a single image.
        # The playable preview is ready now: show it right away, then make the image the AI reads.
        update(vid, preview_error=None, preview_state="sheet", **{k: x for k, x in fields.items() if x})
        fields = {}
        with SHEET:
            run(["ffmpeg", "-y", "-loglevel", "error", "-threads", THREADS, "-i", str(src), "-vf",
                 f"fps=8/{max(dur, 1):.3f},scale=300:-2,tile=4x2", "-frames:v", "1", "-q:v", "5", str(sheet)])
        update(vid, preview_error=None, preview_state="ready", **{k: x for k, x in fields.items() if x})
    finally:
        PREVIEW.release()


def prefetch(vid: str):
    if not (VIDEOS / vid / "cover").exists():
        quick_look(vid)
    try:
        fetch_preview(vid)
    except Exception as e:  # noqa: BLE001
        update(vid, preview_error=str(e)[-600:], preview_state="error")


# ---------- preparing a video (download + Premiere-friendly files). Only runs when needed. ----------
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "240"))


def download(vid: str, url: str):
    """Full-quality download in a separate yt-dlp process, so a stuck download can be stopped after a time limit
    (and its memory is freed as soon as it ends)."""
    import sys

    folder = VIDEOS / vid
    folder.mkdir(exist_ok=True)
    for old in list(folder.glob("source.*")):
        old.unlink()
    cmd = [sys.executable, "-m", "yt_dlp", "-J", "--no-simulate", "--no-playlist", "--no-progress", "--no-warnings",
           "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "1", "--fragment-retries", "2",
           "-o", str(folder / "source.%(ext)s"),
           # Up to 1080p, H.264 first: it goes straight into Premiere with no re-encoding (which uses lots of memory).
           "-f", "bv*+ba/b", "-S", "vcodec:h264,res:1080,acodec:aac,ext:mp4:m4a", "--merge-output-format", "mp4",
           "--write-subs", "--write-auto-subs", "--sub-langs", "en.*,en", "--sub-format", "vtt"]
    if COOKIES.exists():
        cmd += ["--cookies", str(COOKIES)]
    try:
        r = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=DOWNLOAD_TIMEOUT)
    except subprocess.TimeoutExpired:
        if instagram_fallback(url, folder / "source.mp4"):
            return {}, folder / "source.mp4"
        raise RuntimeError(f"The download took longer than {DOWNLOAD_TIMEOUT // 60} minutes, so it was skipped. "
                           "The site may be slow or blocking this server. Try exporting again later.") from None
    if r.returncode != 0:
        for old in list(folder.glob("source.*")):
            old.unlink()
        if instagram_fallback(url, folder / "source.mp4"):   # Instagram blocked yt-dlp: fetch the mp4 directly
            return {}, folder / "source.mp4"
        raise RuntimeError((r.stderr or r.stdout or "Download failed")[-1500:])
    try:
        info = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        info = {}
    src = next((p for p in folder.glob("source.*") if p.suffix in (".mp4", ".mkv", ".webm", ".mov")), None)
    if src is None:
        raise RuntimeError("Couldn't fetch this clip.")
    return info, src


def prepare(vid: str, on_start=None):
    """Download the video and make the Premiere files, once. Safe to call repeatedly."""
    v = get(vid)
    folder = VIDEOS / vid
    final = folder / "video.mp4"
    if v.get("prepared") and final.exists() and (folder / "audio.wav").exists():
        return
    # One heavy job at a time, and no preview downloads meanwhile, keeps memory low on the small free server.
    with WORK, ALL_PREVIEW_SLOTS:
        if get(vid).get("prepared") and final.exists():
            return  # another action prepared it while we waited
        if on_start:
            on_start()
        update(vid, prep_status="downloading", prep_error=None)
        try:
            info, src = download(vid, v["url"])
            codecs = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(src)])
            if src.suffix == ".mp4" and "h264" in codecs and ("aac" in codecs or not has_audio(src)):
                src.replace(final)
            else:
                update(vid, prep_status="converting")
                run(["ffmpeg", "-y", "-loglevel", "error", *DEC, "-i", str(src), *X264, "-c:a", "aac", "-b:a", "192k",
                     "-movflags", "+faststart", str(final)], timeout=600)
                src.unlink(missing_ok=True)
            if has_audio(final):
                run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(final), "-vn", "-ac", "2", "-ar", "48000",
                     "-c:a", "pcm_s16le", str(folder / "audio.wav")])
            else:
                run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                     "-t", str(probe(final)["duration"]), "-c:a", "pcm_s16le", str(folder / "audio.wav")])
            p = probe(final)
            fields = dict(duration=p["duration"], width=p["width"], height=p["height"], fps=p["fps"],
                          transcript=vtt_to_text(folder), prepared=True, prep_status="ready")
            if info.get("title") and get(vid).get("title") in (None, "", v["url"]):
                fields["title"] = info["title"][:120]
            for k in ("thumbnail", "description"):
                if info.get(k) and not get(vid).get(k):
                    fields[k] = info[k]
            if not get(vid).get("handle") and handle_from_info(v["url"], info):
                fields["handle"] = handle_from_info(v["url"], info)
            update(vid, **fields)
        except Exception as e:
            msg = friendly_error(str(e))
            update(vid, prep_status="error", prep_error=msg)
            raise RuntimeError(msg) from e


def vtt_to_text(folder: Path) -> str:
    vtts = sorted(folder.glob("*.vtt"))
    if not vtts:
        return ""
    lines, last = [], None
    cur_time = None
    for line in vtts[0].read_text(errors="ignore").splitlines():
        m = re.match(r"(\d+):(\d+):(\d+)\.\d+ -->", line)
        if m:
            h, mi, s = map(int, m.groups())
            cur_time = h * 3600 + mi * 60 + s
            continue
        line = re.sub(r"<[^>]+>", "", line).strip()
        if not line or line == "WEBVTT" or line.startswith(("Kind:", "Language:")) or line == last:
            continue
        last = line
        lines.append(f"[{cur_time or 0}s] {line}")
    return "\n".join(lines)


def extract_frames(src: Path, duration: float, folder: Path) -> list[tuple[float, Path]]:
    fdir = folder / "frames"
    shutil.rmtree(fdir, ignore_errors=True)
    fdir.mkdir()
    n = max(4, min(MAX_FRAMES, int(duration // 3) or 4))
    step = duration / n
    frames = []
    for i in range(n):
        t = round(step * i + step / 2, 2)
        out = fdir / f"f{i:03d}.jpg"
        try:
            run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(t), "-i", str(src),
                 "-frames:v", "1", "-vf", "scale='min(512,iw)':-2", "-q:v", "4", str(out)])
            if out.exists():
                frames.append((t, out))
        except RuntimeError:
            pass
    return frames


MAX_WORDS = 30
MIN_WORDS = 20  # below this it rarely sums up the clip
SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {"commentary": {"type": "string"}},
    "required": ["commentary"],
    "additionalProperties": False,
}

SYSTEM = f"""You are the narrator of a viral YouTube compilation channel built from TikTok videos and Instagram Reels.
Each clip plays in full, then your line is read as a voiceover right after it, before the next clip.
Your job: make viewers laugh out loud and keep watching. You are a sharp, savage comedian with perfect timing:
a roast-battle champion who is also the smartest person in the room.

Write ONE line for the clip, built like a tight stand-up bit:
1. HOOK (first 3 to 6 words): a bold, quotable opener that grabs attention. A verdict, a fake headline, a mock
   award, a fake job title, a deadpan "breaking news". Never a flat description.
   Never start with "In this clip", "This video", "Here we see", "Watch as", "This guy", "So" or "Bro".
2. ROAST: go after the decision, the confidence, the plan, the outcome. Be specific to THIS clip: name the exact
   object, move or moment that makes it funny. Use clever angles: an absurd comparison, ironic understatement,
   a fake expert analysis, a mock job review, a consequences-of-your-actions twist.
3. PUNCHLINE: end on the sharpest, most unexpected line. Save the best word for last. No soft landing,
   no moral, no "we've all been there".

Savage but smart:
- Roast choices and situations, never looks, body, race, religion, gender, sexuality, disability or nationality.
  No slurs, no swearing, nothing sexual. Kids and animals get playful teasing, never cruelty.
- Clever beats crude: wordplay, irony and precise detail are funnier than insults.
- Avoid tired internet cliches ("Physics said no", "Nobody:", "it's giving", "main character energy",
  "the audacity", "not the X"). Every line should sound fresh and specific.
- Stay true to what actually happens in the clip. Exaggerate the reaction, not the facts.

Rules:
- {MIN_WORDS + 5} to {MAX_WORDS} words, in complete sentences. Short, rhythmic sentences that hit hard when read aloud.
- No emojis, hashtags, stage directions, timestamps or quotation marks around the whole line.
- ALWAYS write in natural English, even if the clip, caption, transcript or creator uses another language
  (for example Georgian or Russian).

Examples of the energy wanted (different clips):
- "Breaking news: local man loses a fight to a folding chair. The chair has no arms, no training, and somehow a perfect record."
- "He measured nothing, warned no one and lifted with his back. Honestly, a flawless plan, if the goal was a new spine."
- "Employee of the month right here. Forty minutes to stack three boxes, and the forklift still filed a formal complaint."
- "That cat didn't fall off the counter. It staged a hostile takeover of the floor, and the vase was just collateral damage."
"""

# "My channel style": learned from Sandro's reference compilations (style/commentary_style.md).
# To retrain, edit that file (or send new transcripts) and redeploy.
STYLE_FILE = Path(__file__).resolve().parent / "style" / "commentary_style.md"
STYLE_GUIDE = STYLE_FILE.read_text(encoding="utf-8") if STYLE_FILE.exists() else ""
CHANNEL_MIN, CHANNEL_MAX = 10, 30

CHANNEL_SYSTEM = f"""You are the narrator of a YouTube compilation channel built from TikTok videos and Instagram Reels
(mostly people getting caught: cheaters, liars, terrible excuses, public meltdowns). Each clip plays, then your line
is read as a voiceover right after it, before the next clip.

Write in EXACTLY the channel's established voice, described in the style guide below. Study the reference lines:
match their rhythm, length, slang and structure, but write a NEW line for this clip. Never copy a reference line.

<style_guide>
{STYLE_GUIDE}
</style_guide>

How to write the line:
- Find the single most absurd detail (the excuse, the hiding spot, the number, the quote, the reaction).
- Recap it in a few words, ideally echoing the person's own words back at them, then reframe it
  ("That's not X. That's Y.", ironic praise, excuse demolition) and land a short verdict or an audience question.
- If the transcript gives a name, use it ("Ben, that excuse never stood a chance.").
- Talk like the narrator in the examples: conversational, "bro", "my man", "sir", "ma'am", "buddy" are welcome.
- Ask the audience a question ("Would you buy that? Tell me below.") on roughly one clip in four, not every clip.
- If the clip is not a cheating/caught clip, keep the same voice and devices and roast whatever happened.

Rules:
- {CHANNEL_MIN} to {CHANNEL_MAX} words (sweet spot 14 to 25), complete sentences; short verdict fragments like
  "Busted." or "Cold." count as sentences.
- Stay true to what actually happens in the clip. Exaggerate the reaction, never invent facts.
- Roast choices and excuses, never looks, body, race, religion, gender, sexuality, disability or nationality.
  No slurs, no swearing, nothing sexual or graphic.
- No emojis, hashtags, stage directions, timestamps, or quotation marks around the whole line.
- ALWAYS write in natural English, even if the clip, caption or transcript uses another language.
"""

TONES = {
    "channel": "Tone: the channel's own trained style from the style guide (recap, reframe, verdict).",
    "savage": "Tone: savage and smart. Ruthless, clever roast of the situation and the choices made, with a "
              "punchline that stings (never about looks or identity).",
    "funny": "Tone: funny and playful, like a quick-witted comedian reacting, with a clever twist at the end.",
    "sarcastic": "Tone: dry and sarcastic, deadpan understatement, with a razor-sharp final line.",
    "hype": "Tone: hype sports-commentator energy, over-the-top play-by-play, like the final seconds of a championship.",
    "wholesome": "Tone: warm and wholesome, still genuinely funny, kind teasing, makes people smile.",
}


def word_count(text: str) -> int:
    return len((text or "").split())




def trim_to_sentences(text: str, limit: int = MAX_WORDS) -> str | None:
    """Keep only whole sentences that fit the limit. None if that would leave too little. Never cuts a sentence."""
    kept = ""
    for sent in re.split(r"(?<=[.!?])\s+", text.strip()):
        if word_count(kept + " " + sent) > limit:
            break
        kept = (kept + " " + sent).strip()
    return kept if word_count(kept) >= 15 and complete(kept) else None


def complete(text: str) -> bool:
    """Ends like a finished sentence (., !, ? or …, optionally followed by a closing quote/bracket)."""
    return bool(re.search(r"[.!?…][\"'”’)\]]*\s*$", text.strip()))


def word_range(tone: str) -> tuple[int, int, int]:
    """(hard minimum, asked-for minimum, maximum) words for a tone."""
    if tone == "channel":
        return CHANNEL_MIN, CHANNEL_MIN, CHANNEL_MAX
    return MIN_WORDS, MIN_WORDS + 5, MAX_WORDS


def problems_with(text: str, tone: str = "savage") -> list[str]:
    p = []
    if not is_english_script(text):
        p.append("It must be written in English.")
    n = word_count(text)
    lo, ask, hi = word_range(tone)
    if n > hi:
        p.append(f"It is {n} words; it must be {ask} to {hi} words.")
    elif n < lo:
        p.append(f"It is only {n} words; it must be {ask} to {hi} words.")
    if not complete(text):
        p.append("It must end with a complete sentence.")
    return p


def is_english_script(text: str) -> bool:
    """Rejects text that is mostly non-Latin letters (e.g. Georgian, Cyrillic)."""
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and sum(c.isascii() for c in letters) / len(letters) > 0.9


_FILLER = {"the", "that", "this", "a", "an", "he", "she", "they", "it", "his", "her", "their", "when", "and",
           "so", "i", "we", "you", "my", "our", "your", "one", "nobody", "somebody", "someone", "not"}
HOOK_STYLES = ["a fake breaking-news headline", "a mock award or trophy", "a deadpan one-word verdict",
               "a fake job performance review", "a fake expert or doctor's diagnosis", "a mock warning label",
               "a courtroom verdict", "a sports stat or scoreboard", "a fake movie or documentary title",
               "a rhetorical question", "a fake product review with a star rating", "a weather or traffic report",
               "a nature-documentary narrator line", "a fake historical record", "an insurance claim description"]
CHANNEL_DEVICES = ["a recap of the person's own excuse, then the fact that kills it",
                   "a direct address to the person ('Sir,', 'Ma'am,', 'Buddy,', or their name)",
                   "the key detail stated flatly, then a one-word verdict",
                   "ironic praise ('Honestly, best excuse I've heard all week.')",
                   "a rule-of-three recap of the absurd details",
                   "a 'That's not X. That's Y.' reframe",
                   "'Bro' or 'My man' and what he thought would happen",
                   "the exact moment it went wrong ('The second she said...')",
                   "a soul-left-the-body style exaggeration of the reaction"]
OPENER_LOCK = threading.Lock()
RESERVED_OPENERS: dict[str, str] = {}   # vid -> opener of a commentary just written (bulk runs write in parallel)


def opener(text: str) -> str:
    """The hook's key words: the first word, or the first two if the first is a filler like 'The' or 'He'."""
    ws = [w for w in re.sub(r"[^a-z' ]+", " ", (text or "").lower().replace("\u2019", "'")).split() if w]
    if not ws:
        return ""
    return " ".join(ws[:2]) if ws[0] in _FILLER and len(ws) > 1 else ws[0]


def openers_in_use(vid: str) -> dict[str, str]:
    """opener -> the first few words as written, for every other clip's commentary."""
    db = load()
    out = {}
    for i in db["order"]:
        t = (db["videos"].get(i, {}).get("script") or "").strip()
        if i != vid and t:
            out[opener(t)] = " ".join(t.split()[:3])
    for i, o in RESERVED_OPENERS.items():
        if i != vid:
            out.setdefault(o, o)
    out.pop("", None)
    return out


def write_script(vid: str, extra: str = "", tone: str = "channel") -> str:
    import anthropic

    tone = tone if tone in TONES else "channel"
    _, ask, hi = word_range(tone)

    v = get(vid)
    sheet, cover = VIDEOS / vid / "sheet.jpg", VIDEOS / vid / "cover"
    if sheet.exists():
        content = [
            {"type": "text", "text": "8 moments from the clip, in order (left to right, top row then bottom row):"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(sheet.read_bytes()).decode()}},
        ]
    elif cover.exists():
        content = [
            {"type": "text", "text": "Only the clip's cover image is available (not the full video). Base the "
                                     "commentary on it and the caption, without claiming details you can't see:"},
            {"type": "image", "source": {"type": "base64", "media_type": v.get("cover_type") or "image/jpeg",
                                         "data": base64.standard_b64encode(cover.read_bytes()).decode()}},
        ]
    else:
        content = [{"type": "text", "text": "No images of the clip are available; use the caption and details."}]
    transcript = v.get("transcript") or "(none; rely on the frames)"
    draft = (v.get("script") or "").strip()
    used = openers_in_use(vid)
    db = load()
    others = "\n".join(f"- {db['videos'][i]['script'].strip()}" for i in db["order"]
                        if i != vid and (db["videos"][i].get("script") or "").strip())[-1500:]
    content.append({"type": "text", "text": (
        f"Clip title/caption: {v.get('title')}\nCreator: {v.get('channel')}\nLength: {v.get('duration') or 0:.1f} seconds\n"
        f"Description: {(v.get('description') or v.get('caption') or '')[:1000]}\n\nTranscript:\n{transcript}\n\n"
        + (f"The editor's own draft (improve it, keep its best idea):\n{draft}\n\n" if draft else "")
        + TONES[tone] + "\n\n"
        + (f"Lines already used for other clips in this compilation (don't reuse their openers or jokes):\n{others}\n\n"
           if others else "")
        + (("Openers already taken in this compilation. Your first words must NOT start like any of these "
            "(no 'Ma'am', 'Sir' or other address hook if one is listed): "
            + "; ".join(sorted(set(used.values()))) + "\n\n") if used else "")
        + (f"For variety, try opening with {random.choice(CHANNEL_DEVICES)}.\n\n" if tone == "channel" else
           f"For variety, try opening with {random.choice(HOOK_STYLES)} (or anything fresher that fits).\n\n")
        + (f"Extra instructions from the editor: {extra}\n\n" if extra else "")
        + f"Write the commentary now, in English, {ask} to {hi} words.")})

    client = anthropic.Anthropic()
    first = [{"role": "user", "content": content}]
    messages, candidates = first, []
    extra_args = {}
    if "haiku" not in MODEL:  # server-side refusal fallback exists for Sonnet/Opus, not Haiku
        extra_args = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    for attempt in range(4):
        with client.beta.messages.stream(
            model=MODEL,
            max_tokens=8000,
            # The long channel style guide is cached, so bulk runs only pay for it once every few minutes.
            system=[{"type": "text", "text": CHANNEL_SYSTEM if tone == "channel" else SYSTEM,
                     "cache_control": {"type": "ephemeral"}}],
            # A 30-word blurb needs little deliberation: low effort keeps it fast and cheap.
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA}},
            messages=messages,
            **extra_args,
        ) as stream:
            msg = stream.get_final_message()
        if msg.stop_reason == "refusal":
            raise RuntimeError("The AI declined to write a commentary for this video.")
        try:
            text = json.loads(next(b.text for b in msg.content if b.type == "text"))["commentary"].strip()
        except Exception:  # noqa: BLE001 - cut-off or malformed reply: ask again from scratch
            messages = first
            continue
        text = re.sub(r"\s+", " ", text).strip().strip('"').strip()
        issues = problems_with(text, tone)
        with OPENER_LOCK:
            clash = opener(text) in openers_in_use(vid)
            if not issues and (not clash or attempt == 3):
                RESERVED_OPENERS[vid] = opener(text)
                return text
        if clash:
            issues.append(f"It opens like another clip in this compilation ('{' '.join(text.split()[:3])}'). "
                          "Use a completely different hook and first word.")
        candidates.append(text)
        # Show it what was wrong and ask for a complete, correctly sized version.
        messages = first + [{"role": "assistant", "content": msg.content},
                            {"role": "user", "content": " ".join(issues) + " Rewrite the whole commentary as "
                             f"complete sentences, {ask} to {hi} words, in English."}]
    # Still not right after several tries: use whole sentences only, never a sentence cut in half.
    for text in reversed(candidates):
        if is_english_script(text):
            if min(12, ask) <= word_count(text) <= hi and complete(text):
                return text
            trimmed = trim_to_sentences(text, hi)
            if trimmed:
                return trimmed
    raise RuntimeError("The AI couldn't get this one right. Please press the button again.")


def vo_key(v: dict) -> str:
    return hashlib.sha1(f"{v.get('voice_id')}|{v.get('vo_style')}|{v.get('vo_quality')}|{(v.get('script') or '').strip()}".encode()).hexdigest()[:12]


def has_vo(v: dict) -> bool:
    """A voiceover exists and still matches the current commentary and voice."""
    return (VIDEOS / v["id"] / "voiceover.wav").exists() and v.get("vo_hash") == vo_key(v)


def commentary_length(v: dict) -> float:
    """Seconds the commentary takes after the clip: the real voiceover length, or an estimate (2.5 words/s)."""
    if has_vo(v) and v.get("vo_duration"):
        return float(v["vo_duration"])
    words = word_count(v.get("script") or "")
    return round(words / 2.5 + 0.5, 2) if words else 0.0


def caption_segments(v: dict, offset: float) -> list[dict]:
    """The commentary as captions shown right after the clip (split into two short captions if long)."""
    text = (v.get("script") or "").strip()
    if not text:
        return []
    dur = commentary_length(v)
    words = text.split()
    chunks = [text]
    if len(words) > 14:
        # Two captions, split at the sentence (or comma) boundary closest to the middle.
        pieces = [p for p in re.split(r"(?<=[.!?,;:])\s+", text) if p]
        best, acc = None, 0
        for k in range(1, len(pieces)):
            acc += word_count(pieces[k - 1])
            if best is None or abs(acc - len(words) / 2) < abs(best[1] - len(words) / 2):
                best = (k, acc)
        if best and 0.25 <= best[1] / len(words) <= 0.75:
            chunks = [" ".join(pieces[: best[0]]), " ".join(pieces[best[0]:])]
        else:
            chunks = [" ".join(words[: len(words) // 2]), " ".join(words[len(words) // 2:])]
    out, t = [], offset
    for c in chunks:
        d = dur * word_count(c) / len(words)
        out.append({"start": round(t, 2), "end": round(t + d, 2), "text": c})
        t += d
    return out


# ---------- background actions (all on demand) ----------
def ai_script_job(vid: str, extra: str, tone: str = "channel"):
    try:
        update(vid, ai_status="working", ai_error=None)
        # Usually ready already (it starts when the link is added). Never wait more than 8-12 seconds:
        # after that, write from the clip's cover image and caption instead.
        folder = VIDEOS / vid
        def has_look():
            return (folder / "sheet.jpg").exists() or (folder / "cover").exists() or bool(get(vid).get("caption"))
        # With a cover image already there, give the 8-moment preview a short moment; otherwise wait for it
        # properly (several clips added at once queue up on the small free server).
        if not ensure_preview(vid, wait=10 if (folder / "cover").exists() else 75):
            if not (folder / "cover").exists():
                quick_look(vid)
            if not has_look():
                time.sleep(5)
                ensure_preview(vid, wait=45)   # one more go (a new attempt if the first one failed)
            if not has_look():
                quick_look(vid)
            if not has_look():
                apify_look(vid)
            if not has_look():
                v = get(vid)
                raise RuntimeError(friendly_error(v.get("preview_error") or "") if v.get("preview_error") else
                                   "Couldn't get a look at this clip (the site didn't answer). Press AI write again, "
                                   "or type the commentary yourself.")
        update(vid, ai_status="writing")
        update(vid, ai_status="done", script=write_script(vid, extra, tone))
    except Exception as e:  # noqa: BLE001
        update(vid, ai_status="error", ai_error=str(e)[-700:])
    finally:
        RESERVED_OPENERS.pop(vid, None)   # the saved script now speaks for itself


ADDED_VOICES = DATA / "added_voices.json"


def resolve_voice(voice_ref: str, voice_name: str) -> str:
    with lock:
        added = json.loads(ADDED_VOICES.read_text()) if ADDED_VOICES.exists() else {}
    voice_id = voice.usable_voice_id(voice_ref, voice_name, added)
    with lock:
        ADDED_VOICES.write_text(json.dumps(added))
    return voice_id


def voiceover_job(vid: str, voice_ref: str, voice_name: str, style: str, quality: str = "v4"):
    try:
        update(vid, vo_status="working", vo_error=None)
        v = get(vid)
        text = (v.get("script") or "").strip()
        if not text:
            raise RuntimeError("Write or generate a commentary first.")
        voice_id = resolve_voice(voice_ref, voice_name)
        with WORK:
            _, dur = voice.build(text, VIDEOS / vid, voice_id, style, quality)
        update(vid, vo_status="ready", vo_hash=vo_key(get(vid)), vo_duration=dur)
    except Exception as e:  # noqa: BLE001
        update(vid, vo_status="error", vo_error=str(e)[-500:])


# ---------- API ----------
class AddVideo(BaseModel):
    url: str


class AIReq(BaseModel):
    instructions: str = ""
    tone: str = "channel"


class ScriptReq(BaseModel):
    script: str


class VoiceReq(BaseModel):
    voice_id: str = ""
    voice_name: str = ""
    style: str = "website"
    quality: str = "v4"


class VoiceTest(VoiceReq):
    text: str = ""


class Order(BaseModel):
    order: list[str]


class Ids(BaseModel):
    ids: list[str] = []


def public(v: dict) -> dict:
    d = {k: v.get(k) for k in ("id", "url", "embed", "title", "channel", "thumbnail", "duration",
                                "script", "prepared", "prep_status", "prep_error", "ai_status", "ai_error",
                                "vo_status", "vo_error", "voice_id", "voice_name", "vo_style", "vo_quality", "vo_hash", "handle")}
    folder = VIDEOS / v["id"]
    # A local copy to play on the page (Instagram's embed player often refuses to load on other sites).
    d["has_preview"] = preview_file(v["id"]) is not None
    d["has_cover"] = (folder / "cover").exists()
    d["preview_error"] = v.get("preview_error")
    d["preview_state"] = v.get("preview_state")
    if not d["title"] or d["title"] == v.get("url") or is_login_wall(d["title"]):
        d["title"] = fallback_title(v)
    d["vo_ready"] = has_vo(v)
    d["vo_stale"] = (VIDEOS / v["id"] / "voiceover.wav").exists() and not d["vo_ready"]
    d["script_chars"] = len((v.get("script") or "").strip())
    d["words"] = word_count(v.get("script") or "")
    return d


@app.get("/api/videos")
def list_videos():
    db = load()
    for i in db["order"]:
        v = db["videos"].get(i)
        if v and not v.get("preview_error") and preview_file(i) is None and not v.get("prepared"):
            t = PREVIEW_THREADS.get(i)
            if t is None or not t.is_alive():
                ensure_preview(i)
    return {"videos": [public(db["videos"][i]) for i in db["order"] if i in db["videos"]],
            "cookies": COOKIES.exists(), "ai_ready": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "tts_ready": bool(voice.key()), "tones": list(TONES), "default_voice": voice.DEFAULT_VOICE,
            "styles": {k: s["label"] for k, s in voice.STYLES.items()},
            "qualities": {k: q["label"] for k, q in voice.QUALITIES.items()}}


@app.post("/api/videos")
def add_video(body: AddVideo, bg: BackgroundTasks):
    url = body.url.strip()
    if not allowed_link(url):
        raise HTTPException(400, "Only TikTok and Instagram Reels links are supported. "
                                 "Paste a link like https://www.tiktok.com/@user/video/... or https://www.instagram.com/reel/...")
    return public(get(add_link(resolve_short(url))))


def add_link(url: str, title: str = "", channel: str = "", caption: str = "", cover_url: str = "",
             preview: bool = True) -> str:
    vid = uuid.uuid4().hex[:10]
    with lock:
        db = load()
        db["videos"][vid] = {"id": vid, "url": url, "embed": embed_url(url), "title": title or url, "script": "",
                             "handle": handle_from_url(url)}
        for k, val in (("channel", channel), ("caption", caption), ("cover_url", cover_url)):
            if val:
                db["videos"][vid][k] = val
        db["order"].append(vid)
        save(db)
    if preview:
        ensure_preview(vid)
    return vid


class HandleReq(BaseModel):
    handle: str = ""


@app.put("/api/videos/{vid}/handle")
def save_handle(vid: str, body: HandleReq):
    """The @handle credited bottom left on the video (fix it here when the automatic one is wrong)."""
    get(vid)
    h = body.handle.strip().lstrip("@").strip()
    if h and not re.fullmatch(r"[\w.\-]{1,40}", h):
        raise HTTPException(400, "A handle can only have letters, numbers, dots, dashes and underscores.")
    update(vid, handle=h)
    return public(get(vid))


@app.put("/api/videos/{vid}/script")
def save_script(vid: str, body: ScriptReq):
    get(vid)
    update(vid, script=body.script)
    return public(get(vid))


@app.post("/api/videos/{vid}/ai-script")
def ai_script(vid: str, body: AIReq, bg: BackgroundTasks):
    get(vid)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(400, "Add ANTHROPIC_API_KEY in Render to use AI scripts.")
    update(vid, ai_status="working", ai_error=None)
    bg.add_task(ai_script_job, vid, body.instructions.strip(), body.tone if body.tone in TONES else "channel")
    return {"ok": True}


VOICES: list = []


@app.get("/api/voices")
def list_voices():
    if not voice.key():
        return {"voices": []}
    if not VOICES:
        try:
            VOICES.extend(voice.voices())
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e)) from e
    return {"voices": VOICES}


@app.get("/api/voices/library")
def voice_library(search: str = "", gender: str = "", page: int = 0):
    if not voice.key():
        return {"voices": [], "has_more": False}
    try:
        return voice.library(search.strip()[:60], gender, max(0, min(page, 50)))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)) from e


@app.post("/api/videos/{vid}/voiceover")
def make_voiceover(vid: str, body: VoiceReq, bg: BackgroundTasks):
    v = get(vid)
    if not voice.key():
        raise HTTPException(400, "Add ELEVENLABS_API_KEY in Render to make voiceovers.")
    if not (v.get("script") or "").strip():
        raise HTTPException(400, "Write or generate a script first.")
    voice_ref = re.sub(r"[^A-Za-z0-9:]", "", body.voice_id) or voice.DEFAULT_VOICE
    style = body.style if body.style in voice.STYLES else "website"
    quality = body.quality if body.quality in voice.QUALITIES else "v4"
    update(vid, vo_status="working", vo_error=None, voice_id=voice_ref, voice_name=body.voice_name[:60],
           vo_style=style, vo_quality=quality)
    bg.add_task(voiceover_job, vid, voice_ref, body.voice_name, style, quality)


# ---------- bulk actions ----------
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

AI_POOL = ThreadPoolExecutor(max_workers=3)   # AI calls are light: a few at once
VO_POOL = ThreadPoolExecutor(max_workers=2)   # ElevenLabs allows only a few requests at once on small plans


@app.post("/api/bulk/ai")
def bulk_ai(body: AIReq):
    """AI commentary for every clip that has none yet. Clips you already wrote are left alone."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(400, "Add ANTHROPIC_API_KEY in Render to use AI scripts.")
    db = load()
    todo = [i for i in db["order"] if not (db["videos"][i].get("script") or "").strip()
            and db["videos"][i].get("ai_status") not in ("working", "writing")]
    for vid in todo:
        update(vid, ai_status="working", ai_error=None)
        AI_POOL.submit(ai_script_job, vid, "", body.tone if body.tone in TONES else "channel")
    return {"started": len(todo)}


@app.post("/api/bulk/voiceover")
def bulk_voiceover(body: VoiceReq):
    """Voiceover for every clip that has a commentary but no up-to-date voiceover."""
    if not voice.key():
        raise HTTPException(400, "Add ELEVENLABS_API_KEY in Render to make voiceovers.")
    voice_ref = re.sub(r"[^A-Za-z0-9:]", "", body.voice_id) or voice.DEFAULT_VOICE
    style = body.style if body.style in voice.STYLES else "website"
    quality = body.quality if body.quality in voice.QUALITIES else "v4"
    db = load()
    todo = [i for i in db["order"] if (db["videos"][i].get("script") or "").strip()
            and not has_vo(db["videos"][i]) and db["videos"][i].get("vo_status") != "working"]
    if todo and voice_ref.startswith("lib:"):
        try:
            resolve_voice(voice_ref, body.voice_name)  # add the library voice once, before the parallel run
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e)) from e
    for vid in todo:
        update(vid, vo_status="working", vo_error=None, voice_id=voice_ref, voice_name=body.voice_name[:60],
               vo_style=style, vo_quality=quality)
        VO_POOL.submit(voiceover_job, vid, voice_ref, body.voice_name, style, quality)
    return {"started": len(todo)}


TEST_CACHE = DATA / "voice_tests"


@app.post("/api/voice-test")
def voice_test(body: VoiceTest):
    """Read one short line in the chosen voice/style/quality, to check it before voicing every clip.
    Costs only that line's characters (about 60-120 credits), and the same test is never paid for twice."""
    if not voice.key():
        raise HTTPException(400, "Add ELEVENLABS_API_KEY in Render to make voiceovers.")
    text = body.text.strip()
    if not text:
        db = load()
        text = next(((db["videos"][i].get("script") or "").strip() for i in db["order"]
                     if (db["videos"][i].get("script") or "").strip()), "")
    text = text or "Well, that escalated quickly. Let's never speak of this again."
    # A short test: whole sentences up to ~120 characters (or the first ~120 characters, cut at a word).
    line = ""
    for sent in re.split(r"(?<=[.!?])\s+", text):
        if len(line) >= 40 and len(line) + len(sent) > 120:
            break
        line = (line + " " + sent).strip()
    text = line if len(line) <= 140 else line[:120].rsplit(" ", 1)[0] + "."
    voice_ref = re.sub(r"[^A-Za-z0-9:]", "", body.voice_id) or voice.DEFAULT_VOICE
    try:
        mp3 = voice.tts(text, resolve_voice(voice_ref, body.voice_name),
                        body.style if body.style in voice.STYLES else "website",
                        body.quality if body.quality in voice.QUALITIES else "v4", TEST_CACHE)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)) from e
    return FileResponse(mp3, media_type="audio/mpeg", headers={"X-Test-Text": urllib.parse.quote(text)})
    return {"ok": True}


def preview_file(vid: str) -> Path | None:
    """The small low-res copy grabbed when the link was added, once it is complete (the 8-moment sheet comes after)."""
    folder = VIDEOS / vid
    if not (folder / "sheet.jpg").exists():
        return None
    return next((p for p in folder.glob("preview.*") if p.suffix in (".mp4", ".webm", ".mov")), None)


@app.get("/api/videos/{vid}/preview")
def preview_media(vid: str):
    p = preview_file(vid)
    if p is None:
        raise HTTPException(404)
    return FileResponse(p, media_type="video/webm" if p.suffix == ".webm" else "video/mp4")


@app.get("/api/videos/{vid}/cover")
def cover_image(vid: str):
    p = VIDEOS / vid / "cover"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type=get(vid).get("cover_type") or "image/jpeg")


@app.post("/api/videos/{vid}/retry-preview")
def retry_preview(vid: str):
    get(vid)
    update(vid, preview_error=None)
    ensure_preview(vid)
    return {"ok": True}


@app.get("/api/videos/{vid}/media")
def media(vid: str):
    """The downloaded video, for the on-page player once it's been prepared."""
    p = VIDEOS / vid / "video.mp4"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="video/mp4")


@app.get("/api/videos/{vid}/voiceover.wav")
def voiceover_file(vid: str):
    v = get(vid)
    if not has_vo(v):
        raise HTTPException(404, "No up-to-date voiceover yet.")
    return FileResponse(VIDEOS / vid / "voiceover.wav", media_type="audio/wav")


@app.delete("/api/videos/{vid}")
def delete(vid: str):
    with lock:
        db = load()
        db["videos"].pop(vid, None)
        db["order"] = [i for i in db["order"] if i != vid]
        save(db)
    shutil.rmtree(VIDEOS / vid, ignore_errors=True)
    return {"ok": True}


@app.post("/api/import")
async def import_backup(file: UploadFile = File(...)):
    """Re-add clips and commentaries from a backup (the JSON from 'Save backup' or /api/videos)."""
    try:
        data = json.loads((await file.read()).decode("utf-8", "ignore"))
    except ValueError:
        raise HTTPException(400, "That file isn't a backup from this app.") from None
    items = data.get("videos", []) if isinstance(data, dict) else data
    db = load()
    have = {v["url"] for v in db["videos"].values()}
    added = 0
    for it in items if isinstance(items, list) else []:
        url = str((it or {}).get("url") or "").strip()
        if not url or url in have or not allowed_link(url):
            continue
        title = str(it.get("title") or "")
        # No preview downloads: these clips already have their commentary, so export isn't held up by them.
        has_script = bool((it.get("script") or "").strip())
        vid = add_link(url, "" if title == url else title[:120], str(it.get("channel") or ""), preview=not has_script)
        if (it.get("script") or "").strip():
            update(vid, script=str(it["script"]).strip())
        if re.fullmatch(r"@?[\w.\-]{1,40}", str(it.get("handle") or "")):
            update(vid, handle=str(it["handle"]).lstrip("@"))
        have.add(url)
        added += 1
    return {"added": added}


@app.put("/api/order")
def reorder(body: Order):
    with lock:
        db = load()
        known = [i for i in body.order if i in db["videos"]]
        db["order"] = known + [i for i in db["order"] if i not in known]
        save(db)
    return {"ok": True}


@app.post("/api/cookies")
async def upload_cookies(file: UploadFile = File(...)):
    data = (await file.read()).decode("utf-8", errors="ignore")
    rows = [l for l in data.splitlines() if l.strip() and not l.startswith("#") and l.count("\t") >= 6]
    if not rows:
        raise HTTPException(400, "That doesn't look like a cookies.txt file.")
    # Merge with cookies already uploaded, so Instagram and TikTok cookies can live side by side.
    old = COOKIES.read_text().splitlines() if COOKIES.exists() else []
    merged = {}
    for l in old + rows:
        if l.startswith("#") or l.count("\t") < 6:
            continue
        f = l.split("\t")
        merged[(f[0], f[2], f[5])] = l
    COOKIES.write_text("# Netscape HTTP Cookie File\n" + "\n".join(merged.values()) + "\n")
    return {"ok": True}


@app.delete("/api/cookies")
def delete_cookies():
    COOKIES.unlink(missing_ok=True)
    return {"ok": True}


# ---------- exports ----------
class _Sink:
    """Write-only buffer so a zip can be streamed to the browser without building it on disk first."""

    def __init__(self):
        self.parts: list[bytes] = []

    def write(self, b):
        self.parts.append(bytes(b))
        return len(b)

    def flush(self):
        pass

    def drain(self) -> bytes:
        out, self.parts = b"".join(self.parts), []
        return out


def block(v: dict, prefix: str = "") -> dict:
    """One clip + its commentary, as placed on a Premiere timeline. Paths relative to the XML."""
    n = safe_name(v.get("title") or "video")
    vo = has_vo(v)
    return {"title": v.get("title") or n, "video": f"{prefix}Media/{n}.mp4", "audio": f"{prefix}Media/{n}.wav",
            "clip_s": v.get("duration") or 0, "width": v.get("width"), "height": v.get("height"),
            "voiceover": f"{prefix}Media/{n}_voiceover.wav" if vo else None, "vo_s": v.get("vo_duration") or 0,
            "comment_s": commentary_length(v), "text": (v.get("script") or "").strip()}


def canvas(vs: list[dict]) -> tuple[int, int, float]:
    vertical = sum(1 for v in vs if (v.get("height") or 0) > (v.get("width") or 0)) * 2 >= len(vs)
    fps = vs[0].get("fps") or 30 if len(vs) == 1 else 30
    return (1080, 1920, fps) if vertical else (1920, 1080, fps)


def package_entries(v: dict, prefix: str = "") -> list[tuple[str, Path | str]]:
    """Files for one clip's Premiere package: (path in zip, file on disk or text)."""
    folder = VIDEOS / v["id"]
    n = safe_name(v.get("title") or "video")
    e: list[tuple[str, Path | str]] = [(f"{prefix}Media/{n}.mp4", folder / "video.mp4"),
                                       (f"{prefix}Media/{n}.wav", folder / "audio.wav")]
    if has_vo(v):
        e.append((f"{prefix}Media/{n}_voiceover.wav", folder / "voiceover.wav"))
    if (v.get("script") or "").strip():
        e.append((f"{prefix}Captions/{n}_commentary.srt", premiere.srt(caption_segments(v, v.get("duration") or 0))))
        e.append((f"{prefix}Scripts/{n}_commentary.txt", premiere.plain(v)))
    w, h, fps = canvas([v])
    e.append((f"{prefix}{n}_timeline.xml", premiere.xmeml(n, [block(v)], fps, w, h)))
    return e


def stream_zip(entries_iter):
    """entries_iter yields (path in zip, Path or str). Streams a stored (uncompressed) zip."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for arc, src in entries_iter:
            if isinstance(src, Path):
                with open(src, "rb") as fh, z.open(arc, "w", force_zip64=True) as out:
                    while chunk := fh.read(1 << 20):
                        out.write(chunk)
                        yield sink.drain()
            else:
                z.writestr(arc, src)
            yield sink.drain()
    yield sink.drain()


JOBS: dict[str, dict] = {}


def new_job(kind: str, ids: list[str]) -> str:
    job = uuid.uuid4().hex[:10]
    JOBS[job] = {"kind": kind, "ids": ids, "status": "working", "done": 0, "total": len(ids),
                 "current": "", "failed": [], "error": None, "file": None, "name": None}
    return job


@app.get("/api/jobs/{job}")
def job_status(job: str):
    j = JOBS.get(job)
    if not j:
        raise HTTPException(404, "This job is gone (the server may have restarted). Please start again.")
    return {k: j[k] for k in ("status", "done", "total", "current", "failed", "error")}


@app.post("/api/download-all")
def download_all(body: Ids, bg: BackgroundTasks):
    db = load()
    ids = [i for i in (body.ids or db["order"]) if i in db["videos"]]
    if not ids:
        raise HTTPException(400, "Add some videos first.")
    job = new_job("all", ids)
    bg.add_task(prepare_all_job, job)
    return {"job": job}


class StyleExport(BaseModel):
    ids: list[str] = []
    assets_dir: str = ""


@app.post("/api/export-style")
def export_style(body: StyleExport, bg: BackgroundTasks):
    """Premiere project in Sandro's editing style (see premiere_style.py): same clip folders as 'all',
    plus MY_STYLE_timeline.xml and the @handle credit images."""
    db = load()
    ids = [i for i in (body.ids or db["order"]) if i in db["videos"]]
    if not ids:
        raise HTTPException(400, "Add some videos first.")
    job = new_job("style", ids)
    JOBS[job]["assets_dir"] = body.assets_dir.strip() or "Assets"
    bg.add_task(prepare_all_job, job)
    return {"job": job}


def prepare_all_job(job: str):
    """Download any videos not downloaded yet, one by one, so the final zip can stream straight out."""
    j = JOBS[job]
    EXPORTING.append(job)
    try:
        for k, vid in enumerate(j["ids"], 1):
            v = get(vid)
            title = (v.get("title") or v["url"])[:70]
            j["current"] = f"clip {k}: {title}" + ("" if v.get("prepared") else " (waiting for the server)")
            try:
                prepare(vid, on_start=lambda k=k, title=title: j.update(current=f"clip {k}: {title} (downloading)"))
            except Exception as e:  # noqa: BLE001
                j["failed"].append({"title": v.get("title") or v["url"], "error": str(e)[-600:]})
            gc.collect()
            j["done"] += 1
        if j["done"] and len(j["failed"]) < len(j["ids"]):
            # Write the zip to disk once, so the browser gets a normal file with a known size that it can
            # resume if the connection drops (a live-streamed zip can't be resumed).
            j["current"] = "Packing the zip file"
            for old in EXPORTS.glob("*_premiere.zip"):
                old.unlink(missing_ok=True)   # keep the small free disk tidy
            name = "my_style_premiere.zip" if j["kind"] == "style" else "all_videos_premiere.zip"
            out = EXPORTS / f"{job}_{name}"
            try:
                with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
                    for arc, src in (style_entries(j) if j["kind"] == "style" else all_entries(j)):
                        if isinstance(src, Path):
                            z.write(src, arc)
                        else:
                            z.writestr(arc, src)
                j.update(file=str(out), name=name, current="")
            except Exception:  # noqa: BLE001 - e.g. disk full: fall back to streaming the zip
                out.unlink(missing_ok=True)
    finally:
        EXPORTING.remove(job)
    j["status"] = "done" if len(j["failed"]) < len(j["ids"]) else "error"
    if j["status"] == "error":
        j["error"] = "None of the videos could be downloaded."


def all_entries(j: dict, plain_timeline: bool = True):
    db = load()
    vs = [db["videos"][i] for i in j["ids"] if db["videos"].get(i, {}).get("prepared")]
    blocks, caps, texts, t = [], [], [], 0.0
    for k, v in enumerate(vs, 1):
        prefix = f"{k:02d}_{safe_name(v.get('title') or 'video')}/"
        blocks.append(block(v, prefix))
        caps += caption_segments(v, t + (v.get("duration") or 0))
        texts.append(f"{k}. {premiere.plain(v)}")
        t += (v.get("duration") or 0) + commentary_length(v)
    if vs:
        w, h, _ = canvas(vs)
        if plain_timeline:   # the "my style" package has only MY_STYLE_timeline.xml, so the wrong one can't be opened
            yield "COMPILATION_timeline.xml", premiere.xmeml("Compilation", blocks, 30, w, h)
        yield "COMPILATION_captions.srt", premiere.srt(caps)
        yield "COMPILATION_script.txt", "\n".join(texts)
    for k, v in enumerate(vs, 1):
        yield from package_entries(v, f"{k:02d}_{safe_name(v.get('title') or 'video')}/")
    if plain_timeline:
        yield "READ_ME_FIRST.txt", premiere.README_ALL
    if j["failed"]:
        yield "NOT_INCLUDED.txt", "These videos could not be downloaded:\n\n" + "\n\n".join(
            f"- {f['title']}\n  {f['error']}" for f in j["failed"])


def picture_box(vid: str) -> tuple[int, int, int, int] | None:
    """The part of the frame that holds the picture, without black bars (e.g. a landscape video posted inside a
    vertical frame). Samples a few seconds with ffmpeg's cropdetect; None means the whole frame."""
    v = get(vid)
    if "box" in v:
        return tuple(v["box"]) if v["box"] else None
    w, h, dur = v.get("width") or 0, v.get("height") or 0, v.get("duration") or 0
    box = None
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", *DEC, "-ss", f"{max(0.0, dur / 2 - 2):.2f}", "-t", "4",
                            "-i", str(VIDEOS / vid / "video.mp4"), "-vf", "cropdetect=limit=24:round=2:reset=0",
                            "-an", "-f", "null", "-"], capture_output=True, text=True, timeout=60)
        found = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
        if found and w and h:
            _, ch, _, cy = map(int, found[-1])
            # Only black bars above and below count (dark scenery at the sides fools cropdetect), and only real
            # ones: together at least 12% of the height, with a picture that is still a sensible size.
            if h * 0.15 < ch < h * 0.88:
                box = (0, cy, w, ch)
    except Exception:  # noqa: BLE001
        box = None
    update(vid, box=list(box) if box else None)
    return box


def style_entries(j: dict):
    """The 'all' package (one folder per clip), plus the styled timeline and the @handle credit images."""
    db = load()
    vs = [db["videos"][i] for i in j["ids"] if db["videos"].get(i, {}).get("prepared")]
    clips, missing = [], []
    for k, v in enumerate(vs, 1):
        j["current"] = f"Laying out clip {k} of {len(vs)}"
        folder_name = f"{k:02d}_{safe_name(v.get('title') or 'video')}/"
        b = block(v, folder_name)
        handle = find_handle(v["id"])
        credit = None
        if handle:
            png = VIDEOS / v["id"] / "credit.png"
            credits.png(handle, png)
            credit = f"Credits/{k:02d}_{safe_name(handle)}.png"
        else:
            missing.append(v.get("title") or v["url"])
        v = get(v["id"])
        clips.append({**b, "fps": v.get("fps"), "box": picture_box(v["id"]), "vo_s": v.get("vo_duration") or 0,
                      "handle": handle, "credit": credit})
    if vs:
        yield "MY_STYLE_timeline.xml", premiere_style.build("My style compilation", clips, j.get("assets_dir") or "Assets")
        for k, (v, c) in enumerate(zip(vs, clips), 1):
            if c["credit"]:
                yield c["credit"], VIDEOS / v["id"] / "credit.png"
        yield "READ_ME_MY_STYLE.txt", premiere_style.README + (
            "\nNo @handle found for (add it on the card and export again):\n" + "\n".join(f"- {m}" for m in missing)
            if missing else "")
    yield from all_entries(j, plain_timeline=False)


@app.get("/api/jobs/{job}/download")
def job_download(job: str):
    j = JOBS.get(job)
    if not j or j["status"] != "done":
        raise HTTPException(404, "Not ready")
    if j.get("file") and Path(j["file"]).exists():
        # A real file: the browser sees its size and can resume an interrupted download.
        return FileResponse(j["file"], filename=j["name"], media_type="application/zip")
    style = j["kind"] == "style"
    return StreamingResponse(stream_zip(style_entries(j) if style else all_entries(j)), media_type="application/zip",
                             headers={"Content-Disposition": 'attachment; filename="%s"' % (
                                 "my_style_premiere.zip" if style else "all_videos_premiere.zip")})


@app.post("/api/combine")
def combine(body: Ids, bg: BackgroundTasks):
    db = load()
    ids = [i for i in (body.ids or db["order"]) if i in db["videos"]]
    if len(ids) < 2:
        raise HTTPException(400, "Add at least two videos to combine.")
    job = new_job("combine", ids)
    bg.add_task(combine_job, job)
    return {"job": job}


def combine_job(job: str):
    j = JOBS[job]
    EXPORTING.append(job)
    try:
        ok = []
        for vid in j["ids"]:
            v = get(vid)
            j["current"] = v.get("title") or ""
            try:
                prepare(vid)
                ok.append(vid)
            except Exception as e:  # noqa: BLE001
                j["failed"].append({"title": v.get("title") or v["url"], "error": str(e)[-600:]})
            j["done"] += 1
        if not ok:
            raise RuntimeError("None of the clips could be downloaded.")
        j["current"] = "Joining the videos"
        with WORK:
            out = build_combined([get(i) for i in ok], j)
        if j["failed"]:
            with zipfile.ZipFile(out, "a") as z:
                z.writestr("NOT_INCLUDED.txt", "These clips could not be downloaded:\n\n" + "\n\n".join(
                    f"- {f['title']}\n  {f['error']}" for f in j["failed"]))
        j.update(file=out, name="combined_premiere.zip", status="done")
    except Exception as e:  # noqa: BLE001
        j.update(status="error", error=str(e)[-600:])
    finally:
        EXPORTING.remove(job)


# The combined render re-encodes every clip, which is slow on the free server's tiny CPU, so it renders at 720p
# with the fastest encoder preset. The Premiere export needs no encoding at all and stays full quality.
COMBINE_X264 = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
                "-threads", THREADS]


def build_combined(vs: list[dict], job: dict | None = None) -> Path:
    """One rendered video: clip 1, then its commentary (last frame held while the voiceover plays), clip 2, ..."""
    W, H, _ = canvas(vs)
    W, H = (720, 1280) if H > W else (1280, 720)
    work = EXPORTS / f"combine_{uuid.uuid4().hex[:8]}"
    work.mkdir()
    try:
        parts, caps, texts, t = [], [], [], 0.0
        for i, v in enumerate(vs):
            folder = VIDEOS / v["id"]
            src, d = folder / "video.mp4", v["duration"]
            hold = commentary_length(v)  # voiceover length, or reading time for on-screen text only
            inputs = [*DEC, "-i", str(src), "-f", "lavfi", "-t", f"{d:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            vf = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
                  f"setsar=1,fps=30,format=yuv420p,trim=0:{d:.3f}")
            if has_audio(src):
                af = "[0:a]aresample=48000,aformat=channel_layouts=stereo,apad[a0];[a0][1:a]amix=inputs=2:duration=shortest:normalize=0[orig]"
            else:
                af = "[1:a]anull[orig]"
            if hold:
                if has_vo(v):
                    inputs += ["-i", str(folder / "voiceover.wav")]
                else:
                    inputs += ["-f", "lavfi", "-t", f"{hold:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
                vf += f",tpad=stop_mode=clone:stop_duration={hold:.3f}[v]"
                af += ";[2:a]aformat=sample_rates=48000:channel_layouts=stereo[vo];[orig][vo]concat=n=2:v=0:a=1[a]"
            else:
                vf += "[v]"
                af += ";[orig]anull[a]"
            p = work / f"p{i}.mp4"
            if job is not None:
                job["current"] = f"Rendering clip {i + 1} of {len(vs)}"
            run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", vf + ";" + af,
                 "-map", "[v]", "-map", "[a]", *COMBINE_X264, "-c:a", "aac", "-b:a", "160k", "-ar", "48000", str(p)],
                timeout=600)
            parts.append(p)
            pd = probe(p)["duration"]
            caps += caption_segments(v, t + d)
            texts.append(f"{i + 1}. {premiere.plain(v)}")
            t += pd
        lst = work / "list.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
             "-movflags", "+faststart", str(work / "combined.mp4")])
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(work / "combined.mp4"), "-vn", "-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(work / "combined.wav")])
        total = probe(work / "combined.mp4")["duration"]
        combo = {"title": "Combined", "video": "Media/combined.mp4", "audio": "Media/combined.wav", "clip_s": total,
                 "width": W, "height": H, "voiceover": None, "comment_s": 0, "text": ""}
        out = EXPORTS / f"{uuid.uuid4().hex[:8]}_combined_premiere.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
            z.write(work / "combined.mp4", "Media/combined.mp4")
            z.write(work / "combined.wav", "Media/combined.wav")
            z.writestr("Captions/combined_commentary.srt", premiere.srt(caps))
            z.writestr("Scripts/combined_commentary.txt", "\n".join(texts))
            z.writestr("combined_timeline.xml", premiere.xmeml("Combined", [combo], 30, W, H))
            z.writestr("READ_ME_FIRST.txt", "combined.mp4 is already edited: each clip is followed by its commentary "
                       "(the last frame is held while the voiceover plays). Import it or combined_timeline.xml into "
                       "Premiere, and the .srt for captions.\n")
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------- Discover: nightly Reels + TikTok search on Apify ----------
class DiscoverSettings(BaseModel):
    settings: dict


class DiscoverItem(BaseModel):
    key: str
    url: str
    caption: str = ""
    author: str = ""
    thumb: str = ""


class DiscoverSend(BaseModel):
    items: list[DiscoverItem]
    auto_ai: bool = False
    tone: str = "channel"


class DiscoverMark(BaseModel):
    keys: list[str]
    how: str = "hidden"


def apify(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except discover.ApifyError as e:
        raise HTTPException(400, str(e)) from None


@app.get("/api/discover/status")
def discover_status():
    if not discover.token():
        return {"configured": False}
    s = apify(discover.settings)
    return {"configured": True, "settings": s, "estimate": discover.estimate(s),
            "schedule": apify(discover.schedule_info), "running": apify(discover.running),
            "timezone": discover.TIMEZONE}


@app.post("/api/discover/estimate")
def discover_estimate(body: DiscoverSettings):
    s = dict(discover.DEFAULTS)
    s.update(body.settings)
    for k in ("hashtags", "keywords", "ig_accounts", "tt_accounts"):
        s[k] = discover.clean_list(s.get(k), "#@" if k != "keywords" else "")
    try:
        s["clips_per_night"] = max(2, int(s.get("clips_per_night") or 2))
    except (TypeError, ValueError):
        s["clips_per_night"] = 2
    return discover.estimate(s)


@app.put("/api/discover/settings")
def discover_save(body: DiscoverSettings):
    s = apify(discover.save_settings, body.settings)
    apify(discover.sync_schedule, s)
    return discover_status()


@app.post("/api/discover/run")
def discover_run():
    n = apify(discover.run_now, apify(discover.settings))
    discover._cache["t"] = 0
    return {"started": n}


@app.get("/api/discover/results")
def discover_results(refresh: bool = False):
    data = apify(discover.latest, refresh)
    marks = apify(discover.seen)
    return {"items": [{**i, "mark": (marks.get(i["key"]) or {}).get("s")} for i in data["items"]],
            "runs": [r for r in data["runs"] if r["latest"]]}


@app.post("/api/discover/mark")
def discover_mark(body: DiscoverMark):
    apify(discover.mark, body.keys, body.how if body.how in ("hidden", "used", "unhide") else "hidden")
    return {"ok": True}


@app.post("/api/discover/send")
def discover_send(body: DiscoverSend):
    """Add the picked clips to the editor (newest last). Optionally start AI commentary right away."""
    ids = []
    for it in body.items:
        if not allowed_link(it.url):
            continue
        vid = add_link(it.url, it.caption.strip()[:120], it.author,
                       caption=it.caption.strip(), cover_url=it.thumb if it.thumb.startswith("https://") else "")
        ids.append(vid)
        if body.auto_ai and os.environ.get("ANTHROPIC_API_KEY"):
            update(vid, ai_status="working", ai_error=None)
            AI_POOL.submit(ai_script_job, vid, "", body.tone if body.tone in TONES else "channel")
    if ids:
        try:
            discover.mark([i.key for i in body.items], "used")
        except discover.ApifyError:
            pass
    return {"added": len(ids)}


class LinksReq(BaseModel):
    links: str


def owner_from_link(url: str) -> tuple[str, str | None, str | None]:
    """(platform, username or None, instagram reel code or None). Free methods only."""
    url = url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower()
    if "tiktok.com" in host:
        url = resolve_short(url)
        m = re.search(r"tiktok\.com/@([\w.-]+)", url)
        if m:
            return "tiktok", m.group(1), None
        try:
            d = json.loads(_get("https://www.tiktok.com/oembed?url=" + urllib.parse.quote(url, safe="")))
            u = d.get("author_unique_id") or (re.search(r"@([\w.-]+)", d.get("author_url") or "") or [None, None])[1]
            return "tiktok", u, None
        except Exception:  # noqa: BLE001
            return "tiktok", None, None
    if "instagram.com" in host:
        path = urlparse(url).path
        m = re.match(r"^/([\w.]+)/(?:reel|reels|p|tv)/([\w-]+)", path)   # newer links include the username
        if m:
            return "instagram", m.group(1), m.group(2)
        m = re.match(r"^/(?:reel|reels|p|tv)/([\w-]+)", path)
        if not m:
            m2 = re.match(r"^/([\w.]+)/?$", path)   # a profile link
            return "instagram", (m2.group(1) if m2 and m2.group(1) not in ("explore", "reels") else None), None
        code = m.group(1)
        try:
            html = _get(f"https://www.instagram.com/p/{code}/embed/captioned/").decode("utf-8", "ignore")
            user = re.search(r'class="UsernameText"[^>]*>([^<]+)<', html) or \
                re.search(r'"owner":\{[^{}]*"username":"([\w.]+)"', html) or \
                re.search(r'instagram\.com/([\w.]+)/\?utm_source=ig_embed', html)
            return "instagram", (user.group(1).strip() if user else None), code
        except Exception:  # noqa: BLE001
            return "instagram", None, code
    return "", None, None


@app.post("/api/discover/accounts-from-links")
def accounts_from_links(body: LinksReq):
    """Paste clips you liked (e.g. from your own Explore page): their accounts are added to the nightly search."""
    links = re.findall(r"(?:https?://)?(?:[\w-]+\.)*(?:instagram\.com|tiktok\.com)/[^\s,]+", body.links)[:40]
    if not links:
        raise HTTPException(400, "Paste one or more Instagram Reel or TikTok links.")
    found = {"instagram": [], "tiktok": []}
    failed, need_apify = [], {}
    for link in links:
        plat, user, code = owner_from_link(link)
        if user:
            found[plat].append(user)
        elif plat == "instagram" and code:
            need_apify[code] = link
        else:
            failed.append(link)
    if need_apify:
        try:
            got = discover.ig_owners(list(need_apify))
        except discover.ApifyError:
            got = {}
        for code, link in need_apify.items():
            if got.get(code):
                found["instagram"].append(got[code])
            else:
                failed.append(link)
    s = apify(discover.settings)
    added = {"instagram": [], "tiktok": []}
    for plat, key in (("instagram", "ig_accounts"), ("tiktok", "tt_accounts")):
        have = [a.lower() for a in s[key]]
        for u in discover.clean_list(found[plat]):
            if u.lower() not in have:
                added[plat].append(u)
                have.append(u.lower())
    new = {"ig_accounts": s["ig_accounts"] + added["instagram"], "tt_accounts": s["tt_accounts"] + added["tiktok"]}
    s = apify(discover.save_settings, new)
    apify(discover.sync_schedule, s)
    return {"added": added, "already": {p: [u for u in discover.clean_list(found[p]) if u not in added[p]] for p in found},
            "failed": failed, "used_apify": len(need_apify), "status": discover_status()}


THUMB_HOSTS = ("cdninstagram.com", "fbcdn.net", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com",
               "ibyteimg.com", "muscdn.com")


@app.get("/api/discover/thumb")
def discover_thumb(u: str):
    """Fallback for cover images that refuse to load straight in the browser."""
    host = (urlparse(u).hostname or "").lower()
    if urlparse(u).scheme != "https" or not any(host == h or host.endswith("." + h) for h in THUMB_HOSTS):
        raise HTTPException(400, "Not a cover image")
    try:
        b = _get(u)
    except Exception:  # noqa: BLE001
        raise HTTPException(404, "Cover expired") from None
    t = image_type(b)
    if not t:
        raise HTTPException(404, "Cover expired")
    return Response(b, media_type=t, headers={"Cache-Control": "max-age=86400"})


@app.get("/healthz")
def healthz():
    return {"ok": True}


# Anything that was mid-way when the server restarted is marked so it can be retried.
with lock:
    _db = load()
    for _v in _db["videos"].values():
        for _k, _ek in (("prep_status", "prep_error"), ("ai_status", "ai_error"), ("vo_status", "vo_error")):
            if _v.get(_k) not in (None, "ready", "done", "error"):
                _v[_k], _v[_ek] = "error", "The server restarted while this was running. Please try again."
    save(_db)

def _warm_up():
    """Load yt-dlp once in the background at startup so the first clip doesn't pay for it."""
    try:
        import yt_dlp  # noqa: F401
    except Exception:  # noqa: BLE001
        pass


# Wait until the server is up and has passed Render's health check before using the tiny CPU for this.
threading.Timer(90, _warm_up).start()

app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
