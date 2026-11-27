"""ElevenLabs voiceover: the clip's commentary read out as one WAV, played right after the clip."""
import hashlib
import json
import os
import subprocess
import urllib.error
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


def voices() -> list[dict]:
    data = json.loads(_req("GET", "/voices"))
    return sorted(({"id": v["voice_id"], "name": v["name"]} for v in data.get("voices", [])), key=lambda v: v["name"])


def _dur(p: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                         capture_output=True, text=True).stdout.strip()
    return float(out or 0)


def build(text: str, folder: Path, voice_id: str) -> tuple[Path, float]:
    """One voiceover for the whole commentary. Returns (voiceover.wav, seconds).
    The same text + voice is reused from cache, so pressing the button twice costs nothing extra."""
    cache = folder / "tts"
    cache.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha1(f"{voice_id}|{MODEL}|en|{text}".encode()).hexdigest()[:16]
    mp3 = cache / f"{h}.mp3"
    if not mp3.exists():
        mp3.write_bytes(_req("POST", f"/text-to-speech/{voice_id}?output_format=mp3_44100_128",
                             {"text": text, "model_id": MODEL, "language_code": "en"}))
    out = folder / "voiceover.wav"
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3), "-ac", "2", "-ar", "48000",
                        "-c:a", "pcm_s16le", str(out)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-800:])
    return out, round(_dur(out), 3)
