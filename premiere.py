"""Premiere Pro friendly exports: SRT captions, plain-text script, and an FCP7 XML (xmeml) timeline."""
from xml.sax.saxutils import escape

README = """YT downloader - Premiere Pro export
====================================

Folders
  Media/     The video (.mp4, H.264/AAC), its original audio as a 48 kHz WAV, and, if you made one,
             the AI voiceover (*_voiceover.wav), already timed to match the video.
  Captions/  The commentary script as timed SRT captions.
  Scripts/   The commentary script as plain text with timestamps (for recording your voice-over).
  *_timeline.xml  A ready-made sequence with the video and audio already placed.

Fastest way into Premiere Pro
  1. Unzip this folder somewhere permanent (keep the folder structure).
  2. In Premiere: File > Import, and choose the *_timeline.xml file.
     A sequence opens with the video on V1, original audio on A1 and the voiceover on A2. If Premiere asks
     where the media is, point it at the Media folder.
  3. File > Import the .srt from Captions/, then drag it onto the sequence.
     It becomes a caption track lined up with the commentary.

Prefer to build it yourself? Just import the files in Media/ and Captions/.
"""


def ts(sec: float, sep: str = ",") -> str:
    ms = int(round(max(sec, 0) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def srt(segments: list[dict]) -> str:
    out = []
    for i, s in enumerate(segments, 1):
        out.append(f"{i}\n{ts(s['start'])} --> {ts(s['end'])}\n{s['text'].strip()}\n")
    return "\n".join(out)


def plain(v: dict, offset: float = 0.0) -> str:
    head = f"{v.get('headline') or v.get('title')}\nSource: {v.get('title')}"
    if v.get("url"):
        head += f" ({v['url']})"
    body = "\n\n".join(f"[{ts(s['start'] + offset, '.')[:-4]}] {s['text']}" for s in v["segments"])
    return f"{head}\n\n{body}\n"


def _rate(fps: float) -> tuple[int, str]:
    ntsc = abs(fps - round(fps)) > 0.01
    return (round(fps), "TRUE" if ntsc else "FALSE")


def _aclip(cid: str, fname: str, frames: int, pos: int, rate: str) -> str:
    return f"""
          <clipitem id="clip-{cid}">
            <name>{escape(fname)}</name><duration>{frames}</duration>{rate}
            <start>{pos}</start><end>{pos + frames}</end><in>0</in><out>{frames}</out>
            <file id="file-{cid}">
              <name>{escape(fname)}</name><pathurl>Media/{escape(fname)}</pathurl>{rate}<duration>{frames}</duration>
              <media><audio><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate></samplecharacteristics>
              <channelcount>2</channelcount></audio></media>
            </file>
            <sourcetrack><mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack>
          </clipitem>"""


def xmeml(name: str, items: list[tuple]) -> str:
    """items: (video dict, video file, audio file[, voiceover file]) in Media/. Clips are laid end to end.
    Original audio goes on A1 and the AI voiceover (if any) on A2."""
    fps = items[0][0].get("fps") or 30
    tb, ntsc = _rate(fps)
    w = items[0][0].get("width") or 1920
    h = items[0][0].get("height") or 1080
    rate = f"<rate><timebase>{tb}</timebase><ntsc>{ntsc}</ntsc></rate>"
    vclips, aclips, voclips, markers, pos = [], [], [], [], 0
    for i, item in enumerate(items, 1):
        v, vf, af = item[:3]
        frames = int(round((v.get("duration") or 0) * fps))
        title = escape(v.get("title") or vf)
        vclips.append(f"""
          <clipitem id="clip-v{i}">
            <name>{title}</name><duration>{frames}</duration>{rate}
            <start>{pos}</start><end>{pos + frames}</end><in>0</in><out>{frames}</out>
            <file id="file-v{i}">
              <name>{escape(vf)}</name><pathurl>Media/{escape(vf)}</pathurl>{rate}<duration>{frames}</duration>
              <media><video><samplecharacteristics>{rate}<width>{w}</width><height>{h}</height></samplecharacteristics></video>
              <audio><channelcount>2</channelcount></audio></media>
            </file>
          </clipitem>""")
        aclips.append(_aclip(f"a{i}", af, frames, pos, rate))
        if len(item) > 3 and item[3]:
            voclips.append(_aclip(f"vo{i}", item[3], frames, pos, rate))
        for s in v.get("segments", []):
            st = pos + int(round(s["start"] * fps))
            markers.append(f"<marker><name>{escape(s['text'][:60])}</name><comment>{escape(s['text'])}</comment>"
                           f"<in>{st}</in><out>-1</out></marker>")
        pos += frames
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xmeml>
<xmeml version="4">
  <sequence id="seq-1">
    <name>{escape(name)}</name><duration>{pos}</duration>{rate}
    {''.join(markers)}
    <media>
      <video>
        <format><samplecharacteristics>{rate}<width>{w}</width><height>{h}</height><pixelaspectratio>square</pixelaspectratio></samplecharacteristics></format>
        <track>{''.join(vclips)}
        </track>
      </video>
      <audio>
        <format><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate></samplecharacteristics></format>
        <track>{''.join(aclips)}
        </track>{f"""
        <track>{''.join(voclips)}
        </track>""" if voclips else ""}
      </audio>
    </media>
  </sequence>
</xmeml>
"""

README_ALL = """YT downloader - Premiere Pro export (all videos)
================================================

Each numbered folder is one video, with the same layout:
  Media/     The video (.mp4), its original audio (.wav) and, if you made one, the AI voiceover (*_voiceover.wav).
  Captions/  The script as timed SRT captions (only if the video has a script).
  Scripts/   The script as plain text with timestamps.
  *_timeline.xml  A ready-made sequence: video on V1, original audio on A1, voiceover on A2.

In Premiere: unzip everything, then File > Import the *_timeline.xml of each video you want.
If Premiere asks where the media is, point it at that video's Media folder.
Import the .srt from Captions/ and drag it onto the sequence for captions.
"""
