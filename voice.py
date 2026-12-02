"""ElevenLabs voiceover: the clip's commentary read out as one WAV, played right after the clip."""
import hashlib
import json
import os
import random
import re
import threading
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.elevenlabs.io/v1"
# Flash v2.5 is ElevenLabs' cheapest model (half the credits per character of the Multilingual model).
# Quality: "match" uses the model the Voice Library samples are made with, so the voice sounds like its preview.
# "cheap" uses Flash v2.5: half the credits and faster, but voices drift further from their samples.
QUALITIES = {
    # Eleven v4 is the newest model and the one selected on elevenlabs.io (model_id from ElevenLabs' v4 docs).
    "v4": {"label": "Eleven v4, like the website", "model": "eleven_v4"},
    "v3": {"label": "Eleven v3", "model": "eleven_v3"},
    "match": {"label": "Multilingual v2, like the library previews (1 credit per character)", "model": "eleven_multilingual_v2"},
    "cheap": {"label": "Cheaper (half the credits, less like the sample)", "model": "eleven_flash_v2_5"},
}
DEFAULT_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb")  # "George", a premade voice


def key() -> str:
    return os.environ.get("ELEVENLABS_API_KEY", "").strip().strip("\"'")


def _req(method: str, path: str, body: dict | None = None) -> bytes:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"xi-api-key": key(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(explain(e.code, e.read().decode(errors="ignore"), path)) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Couldn't reach ElevenLabs ({e.reason}). Please try again.") from e


def explain(code: int, body: str, path: str) -> str:
    """Turn ElevenLabs errors into a plain sentence with the fix."""
    try:
        d = json.loads(body).get("detail", {})
        status, message = (d.get("status", ""), d.get("message", "")) if isinstance(d, dict) else ("", str(d))
    except Exception:  # noqa: BLE001
        status, message = "", body[:300]
    low = (status + " " + message).lower()
    if "unusual_activity" in low or "unusual activity" in low:
        return ("ElevenLabs blocks its free plan from cloud servers like this one ('unusual activity'). "
                "This isn't fixable in the app: it needs a paid ElevenLabs plan (Starter, about $5/month). "
                "ElevenLabs says: " + message)
    if "missing_permission" in low or "permission" in low:
        need = "Voices: Write" if "/voices/add" in path else ("Text to Speech" if "text-to-speech" in path else "Voices: Read")
        return (f"Your ElevenLabs API key is missing a permission ({need}). In ElevenLabs go to API Keys, edit the key "
                f"and turn on {need} (or set Voices to Write), then try again. ElevenLabs says: {message}")
    if "free_users_not_allowed" in low or ("library" in low and ("free" in low or "plan" in low)) or code == 402 and "/voices/add" in path:
        return ("ElevenLabs' free plan can't use Voice Library voices through the API. Pick a voice from "
                "'My voices' instead, or upgrade the ElevenLabs plan. ElevenLabs says: " + message)
    if "quota" in low or "credits" in low:
        return "Your ElevenLabs credits have run out for this month. ElevenLabs says: " + message
    if "voice_limit" in low or "limit" in low and "/voices/add" in path:
        return ("Your ElevenLabs plan can't hold more custom voices. Remove one in ElevenLabs (My Voices) "
                "or pick a voice from 'My voices'. ElevenLabs says: " + message)
    if "voice_not_found" in low or code == 404:
        return "That voice isn't available anymore. Please pick another one."
    if code == 401 or "invalid_api_key" in low:
        return ("ElevenLabs says the API key is invalid (401). Copy the key again from ElevenLabs > API Keys and paste "
                "it as ELEVENLABS_API_KEY on yt-downloader-g977 in Render (no spaces). ElevenLabs says: " + message)
    return f"ElevenLabs error {code}: {message or body[:300]}"


# Delivery styles, so you can hear different intonations of the same voice.
# "sample" sends no settings, so ElevenLabs uses the voice's own saved settings (closest to its preview).
# The others keep similarity high so the voice stays recognisable, and only change delivery.
STYLES = {
    # Sandro's elevenlabs.io sliders: Stability middle, Similarity 0.75, Clone strength (style) 0.
    "website": {"label": "Like my website settings", "settings": {"stability": 0.5, "similarity_boost": 0.75, "style": 0.0}},
    "sample": {"label": "As in the sample", "settings": None},
    "lively": {"label": "Livelier", "settings": {"stability": 0.35, "similarity_boost": 0.9, "style": 0.0, "speed": 1.05}},
    "calm": {"label": "Calmer / steadier", "settings": {"stability": 0.75, "similarity_boost": 0.9, "style": 0.0, "speed": 0.97}},
    "fast": {"label": "Faster", "settings": {"stability": 0.5, "similarity_boost": 0.9, "style": 0.0, "speed": 1.12}},
}


def _labels(v: dict) -> str:
    lab = v.get("labels") or {}
    parts = [v.get("gender") or lab.get("gender"), v.get("age") or lab.get("age"),
             v.get("accent") or lab.get("accent"), v.get("descriptive") or lab.get("description") or lab.get("descriptive"),
             v.get("use_case") or lab.get("use_case") or lab.get("use case")]
    return ", ".join(str(p).replace("_", " ") for p in parts if p)


def voices() -> list[dict]:
    """Voices in your ElevenLabs account (the premade ones plus any you added). Previews are free."""
    data = json.loads(_req("GET", "/voices"))
    return sorted(({"id": v["voice_id"], "name": v["name"], "info": _labels(v), "preview": v.get("preview_url"),
                    "source": "mine"} for v in data.get("voices", [])), key=lambda v: v["name"].lower())


def library(search: str = "", gender: str = "", page: int = 0) -> dict:
    """English voices from the ElevenLabs Voice Library (thousands). Previews are free."""
    q = {"page_size": 40, "page": page, "language": "en", "sort": "trending"}
    if search:
        q["search"] = search
    if gender in ("male", "female", "neutral"):
        q["gender"] = gender
    data = json.loads(_req("GET", "/shared-voices?" + urllib.parse.urlencode(q)))
    out = [{"id": f"lib:{v['public_owner_id']}:{v['voice_id']}", "name": v.get("name") or "Voice",
            "info": _labels(v), "preview": v.get("preview_url"), "source": "library"} for v in data.get("voices", [])]
    return {"voices": out, "has_more": bool(data.get("has_more"))}


def usable_voice_id(voice_ref: str, name: str, added: dict) -> str:
    """Library voices must be added to your account once before they can speak. `added` caches that."""
    if not voice_ref.startswith("lib:"):
        return voice_ref
    if voice_ref in added:
        return added[voice_ref]
    _, owner, vid = voice_ref.split(":", 2)
    try:
        res = json.loads(_req("POST", f"/voices/add/{owner}/{vid}", {"new_name": (name or "Library voice")[:40]}))
    except RuntimeError as e:
        if "already" in str(e).lower():
            return vid
        raise
    added[voice_ref] = res.get("voice_id") or vid
    return added[voice_ref]


def _dur(p: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                         capture_output=True, text=True).stdout.strip()
    return float(out or 0)


def _clean_text(text: str) -> str:
    """ElevenLabs can swallow the last words when a line doesn't end cleanly, so always end with punctuation."""
    text = re.sub(r"\s+", " ", text).strip()
    if text and not re.search(r"[.!?…][\"'”’)\]]*$", text):
        text += "."
    return text


def _too_short(audio: bytes, text: str) -> bool:
    """Spoken English rarely goes faster than ~4.2 words a second. Shorter audio means words were dropped."""
    words = len(text.split())
    if words < 6:
        return False
    tmp = Path(f"/tmp/tts_check_{os.getpid()}_{threading.get_ident()}.mp3")
    tmp.write_bytes(audio)
    try:
        return _dur(tmp) < words / 4.2
    finally:
        tmp.unlink(missing_ok=True)


def _speak(voice_id: str, payload: dict) -> bytes:
    """Generate, and if the audio is clearly missing words, try again (up to 2 more times) and keep the longest."""
    best, best_len = None, -1.0
    for attempt in range(3):
        body = dict(payload)
        if attempt:
            body["seed"] = random.randint(1, 4_000_000_000)  # a fresh take
        audio = _req("POST", f"/text-to-speech/{voice_id}?output_format=mp3_44100_128", body)
        if not _too_short(audio, payload["text"]):
            return audio
        tmp = Path(f"/tmp/tts_len_{os.getpid()}_{threading.get_ident()}.mp3")
        tmp.write_bytes(audio)
        length = _dur(tmp)
        tmp.unlink(missing_ok=True)
        if length > best_len:
            best, best_len = audio, length
    return best


def tts(text: str, voice_id: str, style: str = "website", quality: str = "v4", cache: Path | None = None) -> Path | bytes:
    q = QUALITIES.get(quality, QUALITIES["v4"])
    payload = {"text": _clean_text(text), "model_id": q["model"]}
    if "flash" in q["model"] or "turbo" in q["model"]:
        payload["language_code"] = "en"  # only these models take a language code
    settings = STYLES.get(style, STYLES["website"])["settings"]
    if settings and q["model"] == "eleven_v3":
        # v3 only takes stability, as 0 (Creative), 0.5 (Natural) or 1 (Robust).
        settings = {"stability": 0.0 if settings["stability"] < 0.45 else 1.0 if settings["stability"] > 0.6 else 0.5}
    if settings:
        payload["voice_settings"] = settings
    if cache is None:
        return _speak(voice_id, payload)
    cache.mkdir(parents=True, exist_ok=True)
    mp3 = cache / (hashlib.sha1(json.dumps([voice_id, payload], sort_keys=True).encode()).hexdigest()[:16] + ".mp3")
    if not mp3.exists():
        tmp = mp3.with_suffix(".part")
        tmp.write_bytes(_speak(voice_id, payload))
        tmp.replace(mp3)  # never leave a half-written file in the cache
    return mp3


def build(text: str, folder: Path, voice_id: str, style: str = "website", quality: str = "v4") -> tuple[Path, float]:
    """The commentary read out as one WAV. Returns (voiceover.wav, seconds).
    The same text + voice + style + quality is reused from cache, so it is never paid for twice."""
    mp3 = tts(text, voice_id, style, quality, folder / "tts")
    out = folder / "voiceover.wav"
    # Decode the whole file and add a short silent tail so no player or editor clips the last word.
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3), "-af", "apad=pad_dur=0.35",
                        "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(out)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-800:])
    return out, round(_dur(out), 3)
