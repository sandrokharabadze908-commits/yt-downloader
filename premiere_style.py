"""Sandro's compilation layout as an FCP7 XML (xmeml) timeline that Premiere Pro opens.

Learned from his finished "Compilation" sequence (1920x1080, 30 fps):
  0:00-0:07  Intro-FROM-TO overlay on V4. He adds the 3 preview clips and the FROM / TO text himself.
  Each clip  main part (V1 blurred copy + V2 clip + A1 clip audio)
             then the commentary "replay" for as long as the voiceover: the clip replays from its start,
             small on the right (V2), blurred copy (V1), SideEye talk loop on the left (V3),
             Replay overlay (V4), voiceover on A2, no clip audio.
             then the 1 s avatar jump transition (V2) with its sfx (A3).
  After clip 3: the 7 s Subscribe CTA (V3 + its sound on A3) instead of the jump transition.
  The video ends on a jump transition.
  V5 is left empty for his own captions. V6: the "@handle" credit of each clip, bottom left, while that clip shows.
Every audio level stays at 0 dB. Captions, swear-word muting, mid-clip breaks and the intro content are his.

Basic Motion "center" values: Premiere reads them as the offset from the frame centre in pixels divided by the
clip's own (unscaled) width / height. Checked against his file: the avatar at x 539.7 is -0.4203 of 1000 px,
the replay clip at x 1448 is 0.678 of 720 px.
"""
from urllib.parse import quote
from xml.sax.saxutils import escape

FPS = 30
W, H = 1920, 1080

# Asset files (names as in avatar/final) with their length in frames, size and frame rate.
ASSETS = {
    "intro": ("Intro-FROM-TO-7s-ANIMATION-alpha.mov", 210, 1920, 1080, 30, False),
    "replay": ("Replay-overlay-12s-ANIMATION-alpha.mov", 360, 1920, 1080, 30, False),
    "talk": ("SideEye-talk-loop-12fps-ANIMATION-alpha.mov", 36, 1000, 1000, 12, False),
    "jump": ("Avatar-jump-transition-1s-1080p30.mov", 30, 1920, 1080, 30, False),
    "sfx": ("Avatar-jump-sfx-1s.wav", 30, 0, 0, 30, True),
    "cta": ("Subscribe-CTA-7s-WITH-SOUND-1080p30.mov", 210, 1920, 1080, 30, True),
}
INTRO_LEN = 210
JUMP_LEN = 30
CTA_LEN = 210
TALK_LEN = 90          # the 3 s talk loop, in sequence frames
REPLAY_LEN = 360       # the 12 s overlay loop
CTA_AFTER = 3          # Subscribe CTA after this many clips

# Replay window (the see-through hole of the Replay overlay) and the avatar spot, from his sequence.
WIN_X, WIN_Y, WIN_W, WIN_H = 1448, 546, 536, 954
AVATAR = dict(scale=88, horiz=-0.4203, vert=-0.1088)
RATE = f"<rate><timebase>{FPS}</timebase><ntsc>FALSE</ntsc></rate>"


def frames(sec: float) -> int:
    return max(0, int(round(sec * FPS)))


def path_url(path: str) -> str:
    """Absolute paths become file:// URLs (as Premiere writes them); relative ones stay relative to the XML."""
    if path.startswith("/"):
        return "file://localhost" + quote(path)
    if len(path) > 2 and path[1] == ":":          # Windows drive, e.g. C:/Users/...
        return "file://localhost/" + quote(path.replace("\\", "/"))
    return quote(path)


def motion(scale: float, horiz: float = 0.0, vert: float = 0.0, crop=(0, 0, 0, 0)) -> str:
    l, t, r, b = (round(max(0.0, min(100.0, c)), 3) for c in crop)
    p = lambda pid, name, val, lo=None, hi=None: (  # noqa: E731
        f'<parameter authoringApp="PremierePro"><parameterid>{pid}</parameterid><name>{name}</name>'
        + (f"<valuemin>{lo}</valuemin><valuemax>{hi}</valuemax>" if lo is not None else "") + f"<value>{val}</value></parameter>")
    return ("<filter><effect><name>Basic Motion</name><effectid>basic</effectid><effectcategory>motion</effectcategory>"
            "<effecttype>motion</effecttype><mediatype>video</mediatype>"
            + p("scale", "Scale", round(scale, 2), 0, 1000) + p("rotation", "Rotation", 0, -8640, 8640)
            + f'<parameter authoringApp="PremierePro"><parameterid>center</parameterid><name>Center</name>'
              f"<value><horiz>{round(horiz, 6)}</horiz><vert>{round(vert, 6)}</vert></value></parameter>"
            + '<parameter authoringApp="PremierePro"><parameterid>centerOffset</parameterid><name>Anchor Point</name>'
              "<value><horiz>0</horiz><vert>0</vert></value></parameter>"
            + p("leftcrop", "Left", l, "0.0", "100.0") + p("topcrop", "Top", t, "0.0", "100.0")
            + p("rightcrop", "Right", r, "0.0", "100.0") + p("bottomcrop", "Bottom", b, "0.0", "100.0")
            + "</effect></filter>")


BLUR = ("<filter><effect><name>Gaussian Blur</name><effectid>Gaussian Blur</effectid><effectcategory>Blur</effectcategory>"
        "<effecttype>motion</effecttype><mediatype>video</mediatype>"
        '<parameter authoringApp="PremierePro"><parameterid>radius</parameterid><name>Radius</name>'
        "<valuemin>0</valuemin><valuemax>100</valuemax><value>50</value></parameter></effect></filter>")

LEVEL_0DB = ("<filter><effect><name>Audio Levels</name><effectid>audiolevels</effectid><effectcategory>audiolevels</effectcategory>"
             "<effecttype>audiolevels</effecttype><mediatype>audio</mediatype>"
             '<parameter authoringApp="PremierePro"><parameterid>level</parameterid><name>Level</name>'
             "<valuemin>0</valuemin><valuemax>3.98109</valuemax><value>1</value></parameter></effect></filter>")


# ---------- framing (all in source pixels; box = the picture inside any black bars) ----------
def _centre(scale_pct: float, w: int, h: int, box, x: float, y: float) -> tuple[float, float]:
    """Center values that put the middle of `box` at (x, y) on screen."""
    cx, cy, cw, ch = box
    s = scale_pct / 100
    off_x = (cx + cw / 2 - w / 2) * s   # where the box centre sits relative to the clip centre, on screen
    off_y = (cy + ch / 2 - h / 2) * s
    return (x - W / 2 - off_x) / w, (y - H / 2 - off_y) / h


def _bars_crop(w: int, h: int, box) -> tuple[float, float, float, float]:
    cx, cy, cw, ch = box
    return cx / w * 100, cy / h * 100, (w - cx - cw) / w * 100, (h - cy - ch) / h * 100


def main_framing(w: int, h: int, box) -> tuple[float, float, float, tuple]:
    """V2 during the clip. Vertical picture: full height like his 720x1280 clips at 100% (picture 1280 px tall,
    a little cropped top and bottom). Wider picture (e.g. a landscape video letterboxed in a vertical frame):
    zoomed to fill the whole width, like his bodycam clip."""
    cx, cy, cw, ch = box
    if cw < ch * 0.9:
        s = 1280 / ch * 100
    else:
        s = max(W / cw, H / ch) * 100
    hz, vt = _centre(s, w, h, box, W / 2, H / 2)
    return s, hz, vt, _bars_crop(w, h, box)


def bg_framing(w: int, h: int, box) -> tuple[float, float, float, tuple]:
    """V1 blurred copy: overfills the frame (his 720x1280 clips sit at 289 to 292%)."""
    cx, cy, cw, ch = box
    s = max(W / cw, H / ch) * 1.095 * 100
    hz, vt = _centre(s, w, h, box, W / 2, H / 2)
    return s, hz, vt, _bars_crop(w, h, box)


def replay_framing(w: int, h: int, box) -> tuple[float, float, float, tuple]:
    """V2 during the commentary: fills the replay window's height (his 720x1280 clips: 75.7% at x 1448)."""
    cx, cy, cw, ch = box
    s = 969 / ch
    l, t, r, b = _bars_crop(w, h, box)
    if cw * s > WIN_W + 40:            # wider picture: fill the window height, trim the sides to the window
        s = WIN_H / ch
        extra = (cw - WIN_W / s) / 2
        l, r = (cx + extra) / w * 100, (w - cx - cw + extra) / w * 100
    hz, vt = _centre(s * 100, w, h, box, WIN_X, WIN_Y)
    return s * 100, hz, vt, (l, t, r, b)


# ---------- timeline ----------
class _Timeline:
    def __init__(self):
        self.v = {i: [] for i in range(1, 7)}
        self.a = {i: [] for i in range(1, 4)}
        self.markers: list[str] = []
        self.files: set[str] = set()
        self.n = 0

    def _file(self, fid: str, name: str, url: str, dur: int, rate: int, w: int, h: int,
              video: bool, audio: bool, still: bool = False) -> str:
        if fid in self.files:
            return f'<file id="{fid}"/>'
        self.files.add(fid)
        r = f"<rate><timebase>{rate}</timebase><ntsc>FALSE</ntsc></rate>"
        media = ""
        if video:
            media += (f"<video><samplecharacteristics>{r}<width>{w}</width><height>{h}</height>"
                      "<anamorphic>FALSE</anamorphic><pixelaspectratio>square</pixelaspectratio>"
                      "<fielddominance>none</fielddominance></samplecharacteristics></video>")
        if audio:
            media += ("<audio><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate>"
                      "</samplecharacteristics><channelcount>2</channelcount></audio>")
        return (f'<file id="{fid}"><name>{escape(name)}</name><pathurl>{escape(url)}</pathurl>{r}'
                f"<duration>{dur}</duration><media>{media}</media></file>")

    def video(self, track: int, name: str, fid: str, url: str, fdur: int, frate: int, w: int, h: int,
              start: int, length: int, src_in: int = 0, filters: str = "", alpha: bool = False,
              has_audio: bool = False, still: bool = False):
        if length <= 0:
            return
        self.n += 1
        self.v[track].append(
            f'<clipitem id="v{track}-{self.n}"><name>{escape(name)}</name><enabled>TRUE</enabled>'
            f"<duration>{max(fdur, src_in + length)}</duration>{RATE}<start>{start}</start><end>{start + length}</end>"
            f"<in>{src_in}</in><out>{src_in + length}</out>"
            f"<alphatype>{'straight' if alpha else 'none'}</alphatype><pixelaspectratio>square</pixelaspectratio>"
            f"<anamorphic>FALSE</anamorphic>"
            + self._file(fid, name, url, fdur, frate, w, h, True, has_audio, still) + filters + "</clipitem>")

    def audio(self, track: int, name: str, fid: str, url: str, fdur: int, start: int, length: int,
              src_in: int = 0, video_too: bool = False, w: int = 0, h: int = 0):
        if length <= 0:
            return
        self.n += 1
        self.a[track].append(
            f'<clipitem id="a{track}-{self.n}" premiereChannelType="stereo"><name>{escape(name)}</name>'
            f"<enabled>TRUE</enabled><duration>{max(fdur, src_in + length)}</duration>{RATE}"
            f"<start>{start}</start><end>{start + length}</end><in>{src_in}</in><out>{src_in + length}</out>"
            + self._file(fid, name, url, fdur, FPS, w, h, video_too, True)
            + "<sourcetrack><mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack>"
            + LEVEL_0DB + "</clipitem>")

    def marker(self, at: int, name: str, comment: str = ""):
        self.markers.append(f"<marker><name>{escape(name)}</name><comment>{escape(comment)}</comment>"
                            f"<in>{at}</in><out>-1</out></marker>")

    def asset(self, key: str, base: str, track: int, start: int, length: int, src_in: int = 0, filters: str = ""):
        name, dur, w, h, rate, _ = ASSETS[key]
        url = path_url(base.rstrip("/\\") + "/" + name)
        if key == "sfx":
            self.audio(track, name, f"asset-{key}", url, dur, start, length, src_in)
            return
        alpha = "alpha" in name
        self.video(track, name, f"asset-{key}", url, dur, rate, w, h, start, length, src_in, filters, alpha,
                   has_audio=key == "cta")
        if key == "cta":
            self.audio(3, name, f"asset-{key}", url, dur, start, length, src_in, video_too=True, w=w, h=h)

    def looped(self, key: str, base: str, track: int, start: int, length: int, loop: int, filters: str = ""):
        """A short loop (talk loop, replay overlay) repeated to cover `length` frames."""
        t = 0
        while t < length:
            piece = min(loop, length - t)
            self.asset(key, base, track, start + t, piece, 0, filters)
            t += piece

    def xml(self, name: str, total: int) -> str:
        def tracks(d):
            return "".join(f"<track>{''.join(items)}</track>" for items in d.values())
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xmeml>
<xmeml version="4">
<sequence id="sequence-1">
<name>{escape(name)}</name><duration>{total}</duration>{RATE}
{''.join(self.markers)}
<media>
<video>
<format><samplecharacteristics>{RATE}<width>{W}</width><height>{H}</height><anamorphic>FALSE</anamorphic><pixelaspectratio>square</pixelaspectratio><fielddominance>none</fielddominance></samplecharacteristics></format>
{tracks(self.v)}
</video>
<audio>
<format><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate></samplecharacteristics></format>
{tracks(self.a)}
</audio>
</media>
</sequence>
</xmeml>
"""


def build(name: str, clips: list[dict], assets_dir: str) -> str:
    """clips, in order. Each: {title, video, audio, width, height, fps, clip_s, box (x, y, w, h) or None,
    voiceover (path or None), comment_s, credit (PNG path or None), handle}. Media paths are relative to the XML."""
    tl = _Timeline()
    tl.asset("intro", assets_dir, 4, 0, INTRO_LEN)
    tl.marker(0, "Intro: add your 3 preview clips and the FROM / TO text")
    pos = INTRO_LEN
    for k, c in enumerate(clips, 1):
        w, h = int(c.get("width") or 720), int(c.get("height") or 1280)
        box = c.get("box") or (0, 0, w, h)
        frate = round(c.get("fps") or FPS)
        length = frames(c["clip_s"])
        src_frames = length
        vid_fid, aud_fid = f"clip{k}-v", f"clip{k}-a"
        vurl, aurl = path_url(c["video"]), path_url(c["audio"])
        title = c.get("title") or f"Clip {k}"
        tl.marker(pos, f"Clip {k}" + (f" · @{c['handle']}" if c.get("handle") else ""), title)

        def clip_on(track, start, n, framing):
            s, hz, vt, crop = framing
            tl.video(track, title, vid_fid, vurl, src_frames, frate, w, h, start, n, 0,
                     motion(s, hz, vt, crop) + (BLUR if track == 1 else ""), has_audio=True)

        # main part
        clip_on(1, pos, length, bg_framing(w, h, box))
        clip_on(2, pos, length, main_framing(w, h, box))
        tl.audio(1, title, aud_fid, aurl, src_frames, pos, length)
        credit_from = pos
        pos += length

        # commentary "replay"
        com = frames(c.get("comment_s") or 0)
        if com:
            tl.marker(pos, f"Commentary {k}", c.get("text") or "")
            t = 0
            while t < com:                       # replays the clip from its start (repeats if the clip is short)
                piece = min(com - t, length) if length else com - t
                clip_on(1, pos + t, piece, bg_framing(w, h, box))
                clip_on(2, pos + t, piece, replay_framing(w, h, box))
                t += piece
                if not length:
                    break
            tl.looped("talk", assets_dir, 3, pos, com, TALK_LEN, motion(**AVATAR))
            tl.looped("replay", assets_dir, 4, pos, com, REPLAY_LEN)
            if c.get("voiceover"):
                vo = frames(c.get("vo_s") or c.get("comment_s") or 0)
                tl.audio(2, (c["voiceover"]).split("/")[-1], f"clip{k}-vo", path_url(c["voiceover"]), vo, pos, min(vo, com))
            pos += com

        if c.get("credit"):
            n = pos - credit_from
            tl.video(6, f"Credit @{c.get('handle') or ''}", f"clip{k}-credit", path_url(c["credit"]), max(n, 1), FPS,
                     W, H, credit_from, n, 0, motion(100), alpha=True, still=True)

        # between clips: Subscribe CTA after clip 3, otherwise the jump transition (also after the last clip)
        if k == CTA_AFTER and k < len(clips):
            tl.asset("cta", assets_dir, 3, pos, CTA_LEN)
            tl.marker(pos, "Subscribe CTA", "Add your 'like and subscribe' voiceover here")
            pos += CTA_LEN
        else:
            tl.asset("jump", assets_dir, 2, pos, JUMP_LEN)
            tl.asset("sfx", assets_dir, 3, pos, JUMP_LEN)
            pos += JUMP_LEN
    return tl.xml(name, pos)


README = """YT downloader - Premiere project in your editing style
=====================================================

MY_STYLE_timeline.xml   Open this in Premiere: File > Import, pick the file. A 1920x1080, 30 fps sequence opens:
  0:00-0:07   Intro-FROM-TO overlay (V4). Add your 3 preview clips and the FROM / TO text.
  Each clip   V1 blurred copy + V2 clip + A1 clip audio,
              then the commentary: the clip replays on the right, SideEye talks on the left,
              Replay overlay on V4, voiceover on A2, for as long as the voiceover,
              then the 1 s jump transition (V2) with its sfx (A3).
  After clip 3  the 7 s Subscribe CTA (V3, sound on A3). A marker shows where your "like and subscribe" line goes.
  V5           empty, for your captions.
  V6           the creator's @handle, bottom left, for as long as each clip (and its replay) is on screen.
               The PNGs are in Credits/. Fix a wrong handle in the app and export again, or swap the PNG.
Markers mark every clip and commentary. All audio is at 0 dB.

The intro, captions, swear-word muting, mid-clip breaks and trimming are left for you.

Your avatar files (intro, replay overlay, talk loop, jump transition, jump sfx, Subscribe CTA) are linked from
the assets folder you typed in the app. If Premiere shows them as offline, right-click one > Link Media and point
it at the folder that holds them; the others then relink by themselves.
The clips are in the numbered folders next to this file (keep the folders as they are).
"""
