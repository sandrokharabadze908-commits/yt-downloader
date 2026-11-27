"""YT downloader: add TikTok / Instagram Reels videos, get AI commentary scripts, export for Premiere Pro."""
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import uuid
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import premiere
import voice

DATA = Path(os.environ.get("DATA_DIR", "./data")).resolve()
VIDEOS = DATA / "videos"
EXPORTS = DATA / "exports"
COOKIES = DATA / "cookies.txt"
DB = DATA / "library.json"
for d in (VIDEOS, EXPORTS):
    d.mkdir(parents=True, exist_ok=True)

# Sonnet 5.5 is the cost-efficient default (about half the price of Opus). Set CLAUDE_MODEL to change it,
# e.g. claude-haiku-5-5 for the cheapest option or claude-opus-5-5 for the strongest writing.
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
MAX_FRAMES = int(os.environ.get("MAX_FRAMES", "24"))
# Fast, low-memory H.264 settings so encoding fits on a small free server.
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-threads", "2"]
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
def run(cmd: list[str]):
    r = subprocess.run(cmd, capture_output=True, text=True)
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


def fetch_info(vid: str, url: str):
    """Light metadata lookup (title, thumbnail, length). No download. Failure is fine."""
    try:
        import yt_dlp

        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        fields = {"title": (info.get("title") or info.get("description") or "Untitled")[:120],
                  "channel": info.get("uploader") or "", "thumbnail": info.get("thumbnail"),
                  "description": info.get("description") or ""}
        v = get(vid)
        if info.get("duration") and not v.get("prepared"):
            fields["duration"] = float(info["duration"])
        if not v.get("embed") and info.get("webpage_url"):
            fields["embed"] = embed_url(info["webpage_url"])
        update(vid, **fields)
    except Exception:  # noqa: BLE001
        pass


# ---------- preparing a video (download + Premiere-friendly files). Only runs when needed. ----------
def download(vid: str, url: str):
    import yt_dlp

    folder = VIDEOS / vid
    folder.mkdir(exist_ok=True)
    for old in folder.glob("source.*"):
        old.unlink()
    opts = ydl_opts(
        outtmpl=str(folder / "source.%(ext)s"),
        # Up to 1080p (smaller side, so vertical videos stay sharp), preferring H.264/AAC for Premiere.
        format="bv*+ba/b",
        format_sort=["res:1080", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        merge_output_format="mp4",
        writesubtitles=True, writeautomaticsub=True, subtitleslangs=["en.*", "en"], subtitlesformat="vtt",
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    src = next(p for p in folder.glob("source.*") if p.suffix in (".mp4", ".mkv", ".webm", ".mov"))
    return info, src


def prepare(vid: str):
    """Download the video and make the Premiere files, once. Safe to call repeatedly."""
    v = get(vid)
    folder = VIDEOS / vid
    final = folder / "video.mp4"
    if v.get("prepared") and final.exists() and (folder / "audio.wav").exists():
        return
    with WORK:  # one heavy job at a time keeps memory low on the small free server
        if get(vid).get("prepared") and final.exists():
            return  # another action prepared it while we waited
        update(vid, prep_status="downloading", prep_error=None)
        try:
            info, src = download(vid, v["url"])
            codecs = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(src)])
            if src.suffix == ".mp4" and "h264" in codecs and ("aac" in codecs or not has_audio(src)):
                src.replace(final)
            else:
                update(vid, prep_status="converting")
                run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), *X264, "-c:a", "aac", "-b:a", "192k",
                     "-movflags", "+faststart", str(final)])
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


SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "number"},
                    "end": {"type": "number"},
                    "text": {"type": "string"},
                },
                "required": ["start", "end", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["headline", "segments"],
    "additionalProperties": False,
}

SYSTEM = """You are a witty, high-energy video commentator writing voice-over scripts for a commentary channel that reacts to TikTok videos and Instagram Reels.
You watch footage (given as timestamped frames plus any transcript) and narrate what is happening in an entertaining way:
playful observations, jokes, reactions, light roasting, and dramatic play-by-play, while staying accurate to what is on screen.
Rules:
- Write in English unless told otherwise. Spoken style, short punchy sentences, no stage directions, no emojis, no hashtags.
- Split the script into timed segments that line up with the moments they describe. Times are in seconds from the start of the video.
- Segments must be in order, must not overlap, and must stay within the video's duration.
- Pace for voice-over: about 2.5 spoken words per second of segment length. Leave natural gaps where the original audio should breathe.
- Each segment should be 1 to 3 sentences so it works as an on-screen caption too.
- Do not invent details you cannot see or hear. If something is unclear, joke about it rather than make it up.
- "headline" is a short catchy title for the commentary."""


def write_script(vid: str, extra: str = ""):
    import anthropic

    v = get(vid)
    folder = VIDEOS / vid
    with WORK:
        pairs = extract_frames(folder / "video.mp4", v["duration"], folder)
    content = []
    if v.get("script", "").strip():
        extra = (extra + "\n" if extra else "") + (
            "The editor already wrote this draft. Use it as a starting point and keep its best ideas:\n" + v["script"])
    for t, f in pairs:
        content.append({"type": "text", "text": f"Frame at {t:.1f}s:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.standard_b64encode(f.read_bytes()).decode()}})
    transcript = v.get("transcript") or "(no transcript available; rely on the frames)"
    content.append({"type": "text", "text": (
        f"Video title: {v.get('title')}\nChannel: {v.get('channel')}\nDuration: {v['duration']:.1f} seconds\n"
        f"Description: {(v.get('description') or '')[:1500]}\n\nOriginal transcript (timestamped):\n{transcript}\n\n"
        + (f"Extra instructions from the editor: {extra}\n\n" if extra else "")
        + "Write the entertaining commentary script now.")})

    client = anthropic.Anthropic()
    with client.beta.messages.stream(
        model=MODEL,
        max_tokens=32000,
        system=SYSTEM,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA}},
        messages=[{"role": "user", "content": content}],
    ) as stream:
        msg = stream.get_final_message()
    if msg.stop_reason == "refusal":
        raise RuntimeError("The AI declined to write a script for this video.")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("The script was too long and got cut off. Try again with shorter instructions.")
    text = next(b.text for b in msg.content if b.type == "text")
    data = json.loads(text)
    segs = clean_segments(data["segments"], v["duration"])
    return data["headline"], segs


def clean_segments(segs: list[dict], duration: float) -> list[dict]:
    out, prev_end = [], 0.0
    for s in sorted(segs, key=lambda s: float(s["start"])):
        start = max(float(s["start"]), prev_end)
        end = min(float(s["end"]), duration)
        text = str(s["text"]).strip()
        if not text or end - start < 0.3:
            continue
        out.append({"start": round(start, 2), "end": round(end, 2), "text": text})
        prev_end = end
    return out




# ---------- script text <-> timed lines ----------
# The script box is plain text. A line may start with a time like [0:05] to pin it; other lines are spread
# out over the video in proportion to their length. So a hand-written paragraph works, and so does the AI's
# timed version.
TS = re.compile(r"^\s*\[(\d{1,2}):(\d{2}(?:\.\d+)?)\]\s*")


def fmt_ts(sec: float) -> str:
    sec = max(0.0, round(sec, 1))
    m, s = divmod(sec, 60)
    whole = abs(s - round(s)) < 0.05
    return f"[{int(m)}:{int(round(s)):02d}]" if whole else f"[{int(m)}:{int(s):02d}.{int(round((s % 1) * 10)) % 10}]"


def segments_to_text(segs: list[dict]) -> str:
    return "\n".join(f"{fmt_ts(s['start'])} {s['text']}" for s in segs)


def text_to_segments(text: str, duration: float | None) -> list[dict]:
    items = []  # [start or None, text]
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = TS.match(line)
        if m:
            items.append([int(m.group(1)) * 60 + float(m.group(2)), line[m.end():].strip()])
        else:
            # Split untimed paragraphs into sentences so captions stay short.
            for sent in re.split(r"(?<=[.!?])\s+", line):
                if sent.strip():
                    items.append([None, sent.strip()])
    items = [i for i in items if i[1]]
    if not items:
        return []
    words = lambda t: max(len(t.split()), 1)  # noqa: E731
    if not duration:
        duration = sum(words(t) for _, t in items) / 2.5 + 1
    if items[0][0] is None:
        items[0][0] = 0.0
    # Fill each run of untimed lines between pinned times, proportional to word count.
    i = 0
    while i < len(items):
        j = i + 1
        while j < len(items) and items[j][0] is None:
            j += 1
        t0 = min(items[i][0], duration)
        t1 = items[j][0] if j < len(items) else duration
        t1 = max(min(t1, duration), t0)
        total = sum(words(items[k][1]) for k in range(i, j))
        acc = t0
        for k in range(i, j):
            items[k][0] = acc
            acc += (t1 - t0) * words(items[k][1]) / total
        i = j
    segs = []
    for k, (start, t) in enumerate(items):
        nxt = items[k + 1][0] if k + 1 < len(items) else duration
        # A caption stays up while the line is spoken (about 2.5 words a second) plus a little, never past the next line.
        end = min(nxt - 0.05, start + words(t) / 2.5 + 1.5)
        segs.append({"start": start, "end": max(end, start + 0.3), "text": t})
    return clean_segments(segs, duration)


def seg_hash(segs) -> str:
    return hashlib.sha1(json.dumps(segs or [], sort_keys=True).encode()).hexdigest()[:12]


def segments_of(v: dict) -> list[dict]:
    return text_to_segments(v.get("script") or "", v.get("duration"))


def has_vo(v: dict) -> bool:
    """A voiceover exists and still matches the current script."""
    return (VIDEOS / v["id"] / "voiceover.wav").exists() and v.get("vo_hash") == seg_hash(segments_of(v))


# ---------- background actions (all on demand) ----------
def ai_script_job(vid: str, extra: str):
    try:
        update(vid, ai_status="working", ai_error=None)
        prepare(vid)
        update(vid, ai_status="writing")
        headline, segs = write_script(vid, extra)
        update(vid, ai_status="done", headline=headline, script=segments_to_text(segs))
    except Exception as e:  # noqa: BLE001
        update(vid, ai_status="error", ai_error=str(e)[-700:])


def voiceover_job(vid: str, voice_id: str):
    try:
        update(vid, vo_status="working", vo_error=None)
        prepare(vid)
        v = get(vid)
        segs = segments_of(v)
        if not segs:
            raise RuntimeError("Write or generate a script first.")
        with WORK:
            voice.build(segs, v["duration"], VIDEOS / vid, voice_id)
        update(vid, vo_status="ready", vo_hash=seg_hash(segs))
    except Exception as e:  # noqa: BLE001
        update(vid, vo_status="error", vo_error=str(e)[-500:])


# ---------- API ----------
class AddVideo(BaseModel):
    url: str


class AIReq(BaseModel):
    instructions: str = ""


class ScriptReq(BaseModel):
    script: str


class VoiceReq(BaseModel):
    voice_id: str = ""


class Order(BaseModel):
    order: list[str]


class Ids(BaseModel):
    ids: list[str] = []


def public(v: dict) -> dict:
    d = {k: v.get(k) for k in ("id", "url", "embed", "title", "channel", "thumbnail", "duration", "headline",
                                "script", "prepared", "prep_status", "prep_error", "ai_status", "ai_error",
                                "vo_status", "vo_error", "voice_id")}
    d["vo_ready"] = has_vo(v)
    d["vo_stale"] = (VIDEOS / v["id"] / "voiceover.wav").exists() and not d["vo_ready"]
    d["script_chars"] = sum(len(s["text"]) for s in segments_of(v))
    return d


@app.get("/api/videos")
def list_videos():
    db = load()
    return {"videos": [public(db["videos"][i]) for i in db["order"] if i in db["videos"]],
            "cookies": COOKIES.exists(), "ai_ready": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "tts_ready": bool(voice.key()), "default_voice": voice.DEFAULT_VOICE}


@app.post("/api/videos")
def add_video(body: AddVideo, bg: BackgroundTasks):
    url = body.url.strip()
    if not allowed_link(url):
        raise HTTPException(400, "Only TikTok and Instagram Reels links are supported. "
                                 "Paste a link like https://www.tiktok.com/@user/video/... or https://www.instagram.com/reel/...")
    url = resolve_short(url)
    vid = uuid.uuid4().hex[:10]
    with lock:
        db = load()
        db["videos"][vid] = {"id": vid, "url": url, "embed": embed_url(url), "title": url, "script": ""}
        db["order"].append(vid)
        save(db)
    bg.add_task(fetch_info, vid, url)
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
    bg.add_task(ai_script_job, vid, body.instructions.strip())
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


@app.post("/api/videos/{vid}/voiceover")
def make_voiceover(vid: str, body: VoiceReq, bg: BackgroundTasks):
    v = get(vid)
    if not voice.key():
        raise HTTPException(400, "Add ELEVENLABS_API_KEY in Render to make voiceovers.")
    if not (v.get("script") or "").strip():
        raise HTTPException(400, "Write or generate a script first.")
    voice_id = re.sub(r"[^A-Za-z0-9]", "", body.voice_id) or voice.DEFAULT_VOICE
    update(vid, vo_status="working", vo_error=None, voice_id=voice_id)
    bg.add_task(voiceover_job, vid, voice_id)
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
    return FileResponse(VIDEOS / vid / "voiceover.wav", filename=safe_name(v.get("title") or "video") + "_voiceover.wav")


@app.delete("/api/videos/{vid}")
def delete(vid: str):
    with lock:
        db = load()
        db["videos"].pop(vid, None)
        db["order"] = [i for i in db["order"] if i != vid]
        save(db)
    shutil.rmtree(VIDEOS / vid, ignore_errors=True)
    return {"ok": True}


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


def package_entries(v: dict, prefix: str = "") -> list[tuple[str, Path | str]]:
    """Files for one video's Premiere package: (path in zip, file on disk or text)."""
    folder = VIDEOS / v["id"]
    n = safe_name(v.get("title") or "video")
    segs = segments_of(v)
    vv = {**v, "segments": segs}
    e: list[tuple[str, Path | str]] = [(f"{prefix}Media/{n}.mp4", folder / "video.mp4"),
                                       (f"{prefix}Media/{n}.wav", folder / "audio.wav")]
    vo = None
    if has_vo(v):
        vo = f"{n}_voiceover.wav"
        e.append((f"{prefix}Media/{vo}", folder / "voiceover.wav"))
    if segs:
        e.append((f"{prefix}Captions/{n}_commentary.srt", premiere.srt(segs)))
        e.append((f"{prefix}Scripts/{n}_commentary.txt", premiere.plain(vv)))
    e.append((f"{prefix}{n}_timeline.xml", premiere.xmeml(n, [(vv, f"{n}.mp4", f"{n}.wav", vo)])))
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


@app.get("/api/videos/{vid}/package")
def package(vid: str):
    v = get(vid)
    if not v.get("prepared"):
        raise HTTPException(400, "This video hasn't been downloaded yet.")
    entries = package_entries(v) + [("READ_ME_FIRST.txt", premiere.README)]
    name = safe_name(v.get("title") or "video") + "_premiere.zip"
    return StreamingResponse(stream_zip(entries), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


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


def prepare_all_job(job: str):
    """Download any videos not downloaded yet, one by one, so the final zip can stream straight out."""
    j = JOBS[job]
    for vid in j["ids"]:
        v = get(vid)
        j["current"] = v.get("title") or v["url"]
        try:
            prepare(vid)
        except Exception as e:  # noqa: BLE001
            j["failed"].append({"title": v.get("title") or v["url"], "error": str(e)[-600:]})
        j["done"] += 1
    j["status"] = "done" if len(j["failed"]) < len(j["ids"]) else "error"
    if j["status"] == "error":
        j["error"] = "None of the videos could be downloaded."


@app.get("/api/jobs/{job}/download")
def job_download(job: str):
    j = JOBS.get(job)
    if not j or j["status"] != "done":
        raise HTTPException(404, "Not ready")
    if j["kind"] == "combine":
        return FileResponse(j["file"], filename=j["name"])

    def entries():
        db = load()
        k = 0
        for vid in j["ids"]:
            v = db["videos"].get(vid)
            if not v or not v.get("prepared"):
                continue
            k += 1
            yield from package_entries(v, f"{k:02d}_{safe_name(v.get('title') or 'video')}/")
        yield "READ_ME_FIRST.txt", premiere.README_ALL
        if j["failed"]:
            yield "NOT_INCLUDED.txt", "These videos could not be downloaded:\n\n" + "\n\n".join(
                f"- {f['title']}\n  {f['error']}" for f in j["failed"])

    return StreamingResponse(stream_zip(entries()), media_type="application/zip",
                             headers={"Content-Disposition": 'attachment; filename="all_videos_premiere.zip"'})


@app.post("/api/combine")
def combine(body: Ids, bg: BackgroundTasks):
    ids = [i for i in body.ids if i in load()["videos"]]
    if len(ids) < 2:
        raise HTTPException(400, "Tick at least two videos to combine.")
    job = new_job("combine", ids)
    bg.add_task(combine_job, job)
    return {"job": job}


def combine_job(job: str):
    j = JOBS[job]
    try:
        for vid in j["ids"]:
            j["current"] = get(vid).get("title") or ""
            prepare(vid)
            j["done"] += 1
        j["current"] = "Joining the videos"
        with WORK:
            vs = [{**get(i), "segments": segments_of(get(i))} for i in j["ids"]]
            j.update(file=build_combined(vs), name="combined_premiere.zip", status="done")
    except Exception as e:  # noqa: BLE001
        j.update(status="error", error=str(e)[-600:])


def build_combined(vs: list[dict]) -> Path:
    # Pick the canvas from the clips: mostly vertical (Reels/TikTok) -> 1080x1920, otherwise 1920x1080.
    vertical = sum(1 for v in vs if (v.get("height") or 0) > (v.get("width") or 0)) * 2 >= len(vs)
    W, H = (1080, 1920) if vertical else (1920, 1080)
    work = EXPORTS / f"combine_{uuid.uuid4().hex[:8]}"
    work.mkdir()
    try:
        fit = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
               f"setsar=1,fps=30,format=yuv420p[v];")
        parts = []
        for i, v in enumerate(vs):
            p = work / f"p{i}.mp4"
            src = VIDEOS / v["id"] / "video.mp4"
            audio = ("[0:a]aresample=48000,aformat=channel_layouts=stereo[a0];[a0][1:a]amix=inputs=2:duration=first:normalize=0[a]"
                     if has_audio(src) else "[1:a]anull[a]")
            run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
                 "-f", "lavfi", "-t", str(v["duration"]), "-i", "anullsrc=r=48000:cl=stereo",
                 "-filter_complex", fit + audio, "-map", "[v]", "-map", "[a]",
                 *X264, "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-t", str(v["duration"]), str(p)])
            parts.append(p)
        lst = work / "list.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
             "-movflags", "+faststart", str(work / "combined.mp4")])
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(work / "combined.mp4"), "-vn", "-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(work / "combined.wav")])
        cp = probe(work / "combined.mp4")
        durs = [probe(p)["duration"] for p in parts]
        # Combined voiceover: each video's voiceover (or silence) padded to that part's length, joined in order.
        vo_file = None
        if any(has_vo(v) for v in vs):
            cmd, chain = ["ffmpeg", "-y", "-loglevel", "error"], []
            for i, (v, d) in enumerate(zip(vs, durs)):
                if has_vo(v):
                    cmd += ["-i", str(VIDEOS / v["id"] / "voiceover.wav")]
                else:
                    cmd += ["-f", "lavfi", "-t", f"{d:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
                chain.append(f"[{i}:a]aformat=sample_rates=48000:channel_layouts=stereo,apad,atrim=0:{d:.3f}[p{i}]")
            chain.append("".join(f"[p{i}]" for i in range(len(vs))) + f"concat=n={len(vs)}:v=0:a=1[out]")
            vo_file = work / "combined_voiceover.wav"
            run(cmd + ["-filter_complex", ";".join(chain), "-map", "[out]", "-c:a", "pcm_s16le", str(vo_file)])
        # Shift each video's script onto the combined timeline using the real part durations.
        segs, plain_parts, offset = [], [], 0.0
        for v, d in zip(vs, durs):
            segs += [{"start": s["start"] + offset, "end": s["end"] + offset, "text": s["text"]} for s in v["segments"]]
            plain_parts.append(premiere.plain(v, offset))
            offset += d
        combo = {"id": "", "title": "Combined", "headline": "Combined commentary", "segments": segs,
                 "duration": cp["duration"], "width": W, "height": H, "fps": 30}
        out = EXPORTS / f"{uuid.uuid4().hex[:8]}_combined_premiere.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
            z.write(work / "combined.mp4", "Media/combined.mp4")
            z.write(work / "combined.wav", "Media/combined.wav")
            if vo_file:
                z.write(vo_file, "Media/combined_voiceover.wav")
            z.writestr("Captions/combined_commentary.srt", premiere.srt(segs))
            z.writestr("Scripts/combined_commentary.txt", "\n\n".join(plain_parts))
            z.writestr("combined_timeline.xml", premiere.xmeml("Combined", [(combo, "combined.mp4", "combined.wav",
                                                                             "combined_voiceover.wav" if vo_file else None)]))
            z.writestr("READ_ME_FIRST.txt", premiere.README)
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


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

app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
