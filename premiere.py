"""Premiere Pro friendly exports: SRT captions, plain-text commentary, and FCP7 XML (xmeml) timelines.

Layout of every timeline: each clip plays in full (V1 + its own audio on A1), then its commentary
voiceover plays right after it on A2, then the next clip starts.
"""
from xml.sax.saxutils import escape

README = """YT downloader - Premiere Pro export
====================================

Folders
  Media/     The clip (.mp4, H.264/AAC), its original audio (.wav) and, if you made one,
             the commentary voiceover (*_voiceover.wav).
  Captions/  The commentary as SRT captions, timed to appear right after the clip.
  Scripts/   The commentary as plain text.
  *_timeline.xml  A ready-made sequence: the clip on V1/A1, then the voiceover on A2 right after it.

In Premiere Pro
  1. Unzip somewhere permanent (keep the folders).
  2. File > Import the *_timeline.xml. If Premiere asks where the media is, point it at the Media folder.
  3. Optional: File > Import the .srt and drag it onto the sequence for on-screen text.
  The gap on V1 during the commentary is left free for your own footage, a freeze frame or a title card.
"""

README_ALL = """YT downloader - Premiere Pro export (all videos)
================================================

COMPILATION_timeline.xml  Every clip in order, each followed by its commentary voiceover.
                          Import this one file into Premiere to get the whole compilation laid out.
COMPILATION_captions.srt  The commentaries as captions on that same timeline.
COMPILATION_script.txt    All commentaries in order, as plain text.

Each numbered folder is one clip on its own:
  Media/     The clip (.mp4), its original audio (.wav) and, if you made one, the voiceover (*_voiceover.wav).
  Captions/  The commentary as SRT captions (shown right after the clip).
  Scripts/   The commentary as plain text.
  *_timeline.xml  That clip followed by its voiceover.

In Premiere: unzip everything, keep the folders, then File > Import COMPILATION_timeline.xml.
If Premiere asks where the media is, point it at the numbered folders.
On V1, the gap after each clip is left free for your own footage, a freeze frame or a title card.
"""


def ts(sec: float, sep: str = ",") -> str:
    ms = int(round(max(sec, 0) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def srt(segments: list[dict]) -> str:
    return "\n".join(f"{i}\n{ts(s['start'])} --> {ts(s['end'])}\n{s['text'].strip()}\n"
                     for i, s in enumerate(segments, 1))


def plain(v: dict) -> str:
    return f"{v.get('title') or 'Clip'}\n{v.get('url') or ''}\n\n{(v.get('script') or '').strip()}\n"


def _rate(fps: float) -> tuple[int, str]:
    return round(fps), "TRUE" if abs(fps - round(fps)) > 0.01 else "FALSE"


def xmeml(name: str, blocks: list[dict], fps: float = 30, width: int = 1080, height: int = 1920) -> str:
    """blocks, laid end to end. Each: {title, video, audio, clip_s, voiceover|None, vo_s, comment_s, text}.
    Paths are relative to the XML file. The clip runs for clip_s, then the commentary for comment_s."""
    tb, ntsc = _rate(fps)
    rate = f"<rate><timebase>{tb}</timebase><ntsc>{ntsc}</ntsc></rate>"
    f = lambda sec: int(round(sec * fps))  # noqa: E731
    v1, a1, a2, markers, pos = [], [], [], [], 0
    for i, b in enumerate(blocks, 1):
        clip = f(b["clip_s"])
        v1.append(f"""
          <clipitem id="v{i}"><name>{escape(b['title'])}</name><duration>{clip}</duration>{rate}
            <start>{pos}</start><end>{pos + clip}</end><in>0</in><out>{clip}</out>
            <file id="fv{i}"><name>{escape(b['video'].split('/')[-1])}</name><pathurl>{escape(b['video'])}</pathurl>{rate}<duration>{clip}</duration>
              <media><video><samplecharacteristics>{rate}<width>{b.get('width') or width}</width><height>{b.get('height') or height}</height></samplecharacteristics></video>
              <audio><channelcount>2</channelcount></audio></media></file>
          </clipitem>""")
        a1.append(_audio(f"a{i}", b["audio"], clip, pos, rate))
        after = pos + clip
        if b.get("voiceover"):
            vo = f(b["vo_s"])
            a2.append(_audio(f"vo{i}", b["voiceover"], vo, after, rate))
        if b.get("text"):
            markers.append(f"<marker><name>Commentary {i}</name><comment>{escape(b['text'])}</comment>"
                           f"<in>{after}</in><out>-1</out></marker>")
        pos = after + f(b.get("comment_s") or 0)
    a2_track = f"\n        <track>{''.join(a2)}\n        </track>" if a2 else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xmeml>
<xmeml version="4">
  <sequence id="seq-1">
    <name>{escape(name)}</name><duration>{pos}</duration>{rate}
    {''.join(markers)}
    <media>
      <video>
        <format><samplecharacteristics>{rate}<width>{width}</width><height>{height}</height><pixelaspectratio>square</pixelaspectratio></samplecharacteristics></format>
        <track>{''.join(v1)}
        </track>
      </video>
      <audio>
        <format><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate></samplecharacteristics></format>
        <track>{''.join(a1)}
        </track>{a2_track}
      </audio>
    </media>
  </sequence>
</xmeml>
"""


def _audio(cid: str, path: str, frames: int, pos: int, rate: str) -> str:
    return f"""
          <clipitem id="{cid}"><name>{escape(path.split('/')[-1])}</name><duration>{frames}</duration>{rate}
            <start>{pos}</start><end>{pos + frames}</end><in>0</in><out>{frames}</out>
            <file id="f{cid}"><name>{escape(path.split('/')[-1])}</name><pathurl>{escape(path)}</pathurl>{rate}<duration>{frames}</duration>
              <media><audio><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate></samplecharacteristics>
              <channelcount>2</channelcount></audio></media></file>
            <sourcetrack><mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack>
          </clipitem>"""
