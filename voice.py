"""ElevenLabs voiceover: the clip's commentary read out as one WAV, played right after the clip."""
import hashlib
import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.elevenlabs.io/v1"
# Flash v2.5 is ElevenLabs' cheapest model (half the credits per character of the Multilingual model).
MODEL = os.environ.get("ELEVENLABS_MODEL", "eleven_flash_v2_5")
DEFAULT_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb")  # "George", a premade voice


def key() -> str:
    return os.environ.get("ELEVENLABS_API_KEY", "")


def _req(method: str, path: str, body: dict | None = None) -> bytes:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"xi-api-key": key(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="ignore")[:400]
        if e.code == 401:
            raise RuntimeError("ElevenLabs rejected the API key. Check ELEVENLABS_API_KEY in Render.") from e
        if "quota" in detail.lower() or e.code == 402:
            raise RuntimeError("Your ElevenLabs credits have run out for this month.") from e
        raise RuntimeError(f"ElevenLabs error {e.code}: {detail}") from e


# Delivery styles, so you can hear different intonations of the same voice.
STYLES = {
    "natural": {"label": "Natural", "settings": {"stability": 0.5, "similarity_boost": 0.75, "style": 0.0, "speed": 1.0}},
    "lively": {"label": "Lively / expressive", "settings": {"stability": 0.3, "similarity_boost": 0.75, "style": 0.0, "speed": 1.05}},
    "dramatic": {"label": "Dramatic / unpredictable", "settings": {"stability": 0.15, "similarity_boost": 0.7, "style": 0.0, "speed": 1.0}},
    "calm": {"label": "Calm / steady", "settings": {"stability": 0.8, "similarity_boost": 0.8, "style": 0.0, "speed": 0.95}},
    "fast": {"label": "Fast / punchy", "settings": {"stability": 0.4, "similarity_boost": 0.75, "style": 0.0, "speed": 1.15}},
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
        if "limit" in str(e).lower():
            raise RuntimeError("Your ElevenLabs plan can't hold more library voices. Remove one in ElevenLabs "
                               "(My Voices) or pick a voice from your own list.") from e
        raise
    added[voice_ref] = res.get("voice_id") or vid
    return added[voice_ref]


def _dur(p: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                         capture_output=True, text=True).stdout.strip()
    return float(out or 0)


def build(text: str, folder: Path, voice_id: str, style: str = "natural") -> tuple[Path, float]:
    """The commentary read out as one WAV. Returns (voiceover.wav, seconds).
    The same text + voice + style is reused from cache, so it is never paid for twice."""
    cache = folder / "tts"
    cache.mkdir(parents=True, exist_ok=True)
    settings = STYLES.get(style, STYLES["natural"])["settings"]
    h = hashlib.sha1(f"{voice_id}|{MODEL}|en|{style}|{text}".encode()).hexdigest()[:16]
    mp3 = cache / f"{h}.mp3"
    if not mp3.exists():
        mp3.write_bytes(_req("POST", f"/text-to-speech/{voice_id}?output_format=mp3_44100_128",
                             {"text": text, "model_id": MODEL, "language_code": "en", "voice_settings": settings}))
    out = folder / "voiceover.wav"
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3), "-ac", "2", "-ar", "48000",
                        "-c:a", "pcm_s16le", str(out)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-800:])
    return out, round(_dur(out), 3)
