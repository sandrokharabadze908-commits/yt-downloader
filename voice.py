"""ElevenLabs voiceover: one TTS clip per script line, placed at the line's start time in a single WAV."""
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
MAX_SPEEDUP = 1.25  # squeeze a line by up to 25% if it runs longer than its slot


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


def build(segments: list[dict], duration: float, folder: Path, voice_id: str) -> tuple[Path, int]:
    """Returns (voiceover.wav, characters billed this run). Lines already voiced with the same text+voice are reused."""
    cache = folder / "tts"
    cache.mkdir(exist_ok=True)
    clips, billed = [], 0
    for i, s in enumerate(segments):
        h = hashlib.sha1(f"{voice_id}|{MODEL}|{s['text']}".encode()).hexdigest()[:16]
        mp3 = cache / f"{h}.mp3"
        if not mp3.exists():
            audio = _req("POST", f"/text-to-speech/{voice_id}?output_format=mp3_44100_128",
                         {"text": s["text"], "model_id": MODEL})
            mp3.write_bytes(audio)
            billed += len(s["text"])
        nxt = segments[i + 1]["start"] if i + 1 < len(segments) else duration
        slot = max(nxt - s["start"], 0.3)
        d = _dur(mp3)
        tempo = min(max(d / slot, 1.0), MAX_SPEEDUP)
        clips.append((mp3, s["start"], tempo))
    out = folder / "voiceover.wav"
    if not clips:
        raise RuntimeError("The script is empty.")
    # Place every clip at its start time over a silent bed exactly as long as the video.
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-t", f"{duration:.3f}",
           "-i", "anullsrc=r=48000:cl=stereo"]
    filters, labels = [], ["[0:a]"]
    for n, (mp3, start, tempo) in enumerate(clips, 1):
        cmd += ["-i", str(mp3)]
        f = f"[{n}:a]aresample=48000,aformat=channel_layouts=stereo"
        if tempo > 1.01:
            f += f",atempo={tempo:.3f}"
        f += f",adelay={int(start * 1000)}:all=1[c{n}]"
        filters.append(f)
        labels.append(f"[c{n}]")
    filters.append("".join(labels) + f"amix=inputs={len(labels)}:duration=first:normalize=0[out]")
    script = folder / "vo_filter.txt"
    script.write_text(";".join(filters))
    cmd += ["-filter_complex_script", str(script), "-map", "[out]", "-c:a", "pcm_s16le", "-t", f"{duration:.3f}", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-800:])
    return out, billed
