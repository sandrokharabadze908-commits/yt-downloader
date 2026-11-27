"""YT downloader: add TikTok / Instagram Reels videos, get AI commentary scripts, export for Premiere Pro."""
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import uuid
import zipfile
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask as BgTask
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


# ---------- processing pipeline ----------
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


def download(vid: str, url: str):
    import yt_dlp

    folder = VIDEOS / vid
    folder.mkdir(exist_ok=True)
    opts = {
        "outtmpl": str(folder / "source.%(ext)s"),
        # Prefer up to 1080p (smaller side, so vertical videos stay sharp) and H.264/AAC, which Premiere handles best.
        "format": "bv*+ba/b",
        "format_sort": ["res:1080", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
        "merge_output_format": "mp4",
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["en.*", "en"],
        "subtitlesformat": "vtt",
        "quiet": True,
        "noprogress": True,
        "noplaylist": True,
    }
    if COOKIES.exists():
        opts["cookiefile"] = str(COOKIES)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    src = next(p for p in folder.glob("source.*") if p.suffix in (".mp4", ".mkv", ".webm", ".mov"))
    return info, src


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
    frames = sorted((folder / "frames").glob("*.jpg"))
    times = v.get("frame_times", [])
    content = []
    for t, f in zip(times, frames):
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


def process(vid: str, url: str):
    with WORK:
        _process(vid, url)


def _process(vid: str, url: str):
    try:
        update(vid, status="downloading", error=None)
        info, src = download(vid, url)
        folder = VIDEOS / vid
        final = folder / "video.mp4"
        p = probe(src)
        # Make sure the file is H.264/AAC MP4 (Premiere-friendly). Re-encode only when needed.
        codecs = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(src)])
        if src.suffix == ".mp4" and "h264" in codecs and ("aac" in codecs or "audio" not in codecs):
            src.replace(final)
        else:
            update(vid, status="converting")
            run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), *X264, "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(final)])
            src.unlink(missing_ok=True)
        update(vid, status="extracting")
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(final), "-vn", "-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(folder / "audio.wav")])
        frames = extract_frames(final, p["duration"], folder)
        update(vid, title=info.get("title") or "Untitled", channel=info.get("uploader") or "",
               description=info.get("description") or "", thumbnail=info.get("thumbnail"),
               duration=p["duration"], width=p["width"], height=p["height"], fps=p["fps"],
               transcript=vtt_to_text(folder), frame_times=[t for t, _ in frames])
        generate(vid)
    except Exception as e:  # noqa: BLE001 - shown to the user in the UI
        update(vid, status="error", error=str(e)[-800:])


def generate(vid: str, extra: str = ""):
    try:
        update(vid, status="writing", error=None)
        headline, segs = write_script(vid, extra)
        update(vid, status="ready", headline=headline, segments=segs)
    except Exception as e:  # noqa: BLE001
        update(vid, status="error", error=f"Script writing failed: {str(e)[-700:]}")


# ---------- API ----------
class AddVideo(BaseModel):
    url: str


class Regenerate(BaseModel):
    instructions: str = ""


class Segments(BaseModel):
    headline: str = ""
    segments: list[dict]


class Order(BaseModel):
    order: list[str]


class Combine(BaseModel):
    ids: list[str]


def seg_hash(segs) -> str:
    import hashlib
    return hashlib.sha1(json.dumps(segs or [], sort_keys=True).encode()).hexdigest()[:12]


def has_vo(v: dict) -> bool:
    """A voiceover exists and still matches the current script."""
    return (VIDEOS / v["id"] / "voiceover.wav").exists() and v.get("vo_hash") == seg_hash(v.get("segments"))


def public(v: dict) -> dict:
    d = {k: v.get(k) for k in ("id", "url", "status", "error", "title", "channel", "thumbnail", "duration",
                                "headline", "segments", "width", "height", "fps", "vo_status", "vo_error", "voice_id")}
    d["vo_ready"] = has_vo(v)
    d["vo_stale"] = (VIDEOS / v["id"] / "voiceover.wav").exists() and not d["vo_ready"]
    return d


def allowed_link(url: str) -> bool:
    """Only TikTok videos and Instagram Reels are accepted."""
    from urllib.parse import urlparse

    if not re.match(r"^https?://", url, re.I):
        return False
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return True  # includes www., m., vm. and vt. short links
    if host in ("instagram.com", "www.instagram.com", "m.instagram.com"):
        return bool(re.match(r"^/(?:[\w.]+/)?(reel|reels|p|tv)/[\w-]+", u.path))
    return False


@app.get("/api/videos")
def list_videos():
    db = load()
    return {"videos": [public(db["videos"][i]) for i in db["order"] if i in db["videos"]],
            "cookies": COOKIES.exists(), "ai_ready": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "tts_ready": bool(voice.key()), "default_voice": voice.DEFAULT_VOICE}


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


class VoiceReq(BaseModel):
    voice_id: str = ""


@app.post("/api/videos/{vid}/voiceover")
def make_voiceover(vid: str, body: VoiceReq, bg: BackgroundTasks):
    ready(vid)
    if not voice.key():
        raise HTTPException(400, "Add ELEVENLABS_API_KEY in Render to make voiceovers.")
    vid_voice = re.sub(r"[^A-Za-z0-9]", "", body.voice_id) or voice.DEFAULT_VOICE
    update(vid, vo_status="working", vo_error=None, voice_id=vid_voice)
    bg.add_task(voiceover_job, vid, vid_voice)
    return {"ok": True}


def voiceover_job(vid: str, voice_id: str):
    try:
        v = get(vid)
        segs = v["segments"]
        with WORK:
            voice.build(segs, v["duration"], VIDEOS / vid, voice_id)
        update(vid, vo_status="ready", vo_hash=seg_hash(segs))
    except Exception as e:  # noqa: BLE001
        update(vid, vo_status="error", vo_error=str(e)[-500:])


@app.post("/api/videos")
def add_video(body: AddVideo, bg: BackgroundTasks):
    url = body.url.strip()
    if not allowed_link(url):
        raise HTTPException(400, "Only TikTok and Instagram Reels links are supported. "
                                 "Paste a link like https://www.tiktok.com/@user/video/... or https://www.instagram.com/reel/...")
    vid = uuid.uuid4().hex[:10]
    with lock:
        db = load()
        db["videos"][vid] = {"id": vid, "url": url, "status": "queued", "title": url}
        db["order"].append(vid)
        save(db)
    bg.add_task(process, vid, url)
    return public(get(vid))


@app.post("/api/videos/{vid}/retry")
def retry(vid: str, bg: BackgroundTasks):
    v = get(vid)
    if (VIDEOS / vid / "video.mp4").exists() and v.get("duration"):
        bg.add_task(generate, vid)
    else:
        bg.add_task(process, vid, v["url"])
    update(vid, status="queued", error=None)
    return {"ok": True}


@app.post("/api/videos/{vid}/regenerate")
def regenerate(vid: str, body: Regenerate, bg: BackgroundTasks):
    get(vid)
    update(vid, status="queued", error=None)
    bg.add_task(generate, vid, body.instructions.strip())
    return {"ok": True}


@app.put("/api/videos/{vid}/script")
def edit_script(vid: str, body: Segments):
    v = get(vid)
    segs = clean_segments(body.segments, v.get("duration") or 1e9)
    update(vid, segments=segs, headline=body.headline or v.get("headline"))
    return public(get(vid))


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


def ready(vid: str) -> dict:
    v = get(vid)
    if v.get("status") != "ready":
        raise HTTPException(400, f"'{v.get('title')}' isn't ready yet.")
    return v


@app.get("/api/videos/{vid}/file/{kind}")
def file(vid: str, kind: str):
    v = ready(vid)
    folder = VIDEOS / vid
    name = safe_name(v["title"])
    if kind == "video":
        return FileResponse(folder / "video.mp4", filename=f"{name}.mp4")
    if kind == "audio":
        return FileResponse(folder / "audio.wav", filename=f"{name}.wav")
    if kind == "voiceover":
        if not has_vo(v):
            raise HTTPException(400, "Make the voiceover first (or remake it after editing the script).")
        return FileResponse(folder / "voiceover.wav", filename=f"{name}_voiceover.wav")
    if kind == "srt":
        p = folder / "script.srt"
        p.write_text(premiere.srt(v["segments"]), encoding="utf-8")
        return FileResponse(p, filename=f"{name}_commentary.srt")
    if kind == "txt":
        p = folder / "script.txt"
        p.write_text(premiere.plain(v), encoding="utf-8")
        return FileResponse(p, filename=f"{name}_commentary.txt")
    if kind == "zip":
        z = export_zip([v], f"{name}_premiere")
        return FileResponse(z, filename=f"{name}_premiere.zip", background=BgTask(z.unlink, missing_ok=True))
    raise HTTPException(404)


def export_zip(vs: list[dict], base: str) -> Path:
    out = EXPORTS / f"{uuid.uuid4().hex[:8]}_{base}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        items = []
        for i, v in enumerate(vs, 1):
            folder = VIDEOS / v["id"]
            n = f"{i:02d}_{safe_name(v['title'])}" if len(vs) > 1 else safe_name(v["title"])
            z.write(folder / "video.mp4", f"Media/{n}.mp4")
            z.write(folder / "audio.wav", f"Media/{n}.wav")
            z.writestr(f"Captions/{n}_commentary.srt", premiere.srt(v["segments"]))
            z.writestr(f"Scripts/{n}_commentary.txt", premiere.plain(v))
            vo = None
            if has_vo(v):
                vo = f"{n}_voiceover.wav"
                z.write(folder / "voiceover.wav", f"Media/{vo}")
            items.append((v, f"{n}.mp4", f"{n}.wav", vo))
        z.writestr(f"{base}_timeline.xml", premiere.xmeml(base, items))
        z.writestr("READ_ME_FIRST.txt", premiere.README)
    return out


JOBS: dict[str, dict] = {}


@app.post("/api/combine")
def combine(body: Combine, bg: BackgroundTasks):
    vs = [ready(i) for i in body.ids]
    if not vs:
        raise HTTPException(400, "Pick at least one video.")
    job = uuid.uuid4().hex[:10]
    JOBS[job] = {"status": "working", "error": None, "file": None, "name": None}
    bg.add_task(combine_job, job, vs)
    return {"job": job}


@app.get("/api/jobs/{job}")
def job_status(job: str):
    j = JOBS.get(job)
    if not j:
        raise HTTPException(404, "This job is gone (the server may have restarted). Please combine again.")
    return {"status": j["status"], "error": j["error"]}


@app.get("/api/jobs/{job}/download")
def job_download(job: str):
    j = JOBS.get(job)
    if not j or j["status"] != "done":
        raise HTTPException(404, "Not ready")
    return FileResponse(j["file"], filename=j["name"])


def combine_job(job: str, vs: list[dict]):
    with WORK:  # one heavy ffmpeg job at a time keeps memory low on small servers
        try:
            if len(vs) == 1:
                v = vs[0]
                name = safe_name(v["title"]) + "_premiere"
                JOBS[job].update(file=export_zip([v], name), name=name + ".zip", status="done")
                return
            JOBS[job].update(file=build_combined(vs), name="combined_premiere.zip", status="done")
        except Exception as e:  # noqa: BLE001
            JOBS[job].update(status="error", error=str(e)[-600:])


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


def has_audio(p: Path) -> bool:
    return "audio" in run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(p)])


@app.get("/healthz")
def healthz():
    return {"ok": True}


# Mark anything that was mid-processing when the server restarted as failed, so it can be retried.
with lock:
    _db = load()
    for _v in _db["videos"].values():
        if _v.get("status") not in ("ready", "error"):
            _v["status"], _v["error"] = "error", "The server restarted while this was processing. Press Retry."
        if _v.get("vo_status") == "working":
            _v["vo_status"], _v["vo_error"] = "error", "The server restarted. Make the voiceover again."
    save(_db)

app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
