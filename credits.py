"""The "@handle" credit shown bottom left on the finished video while each clip plays (for copyright).
Drawn as a transparent 1920x1080 PNG in the same look as the captions: white heavy caps on a black pill."""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT = Path(__file__).parent / "fonts" / "Inter-Black.otf"
SIZE = 34          # text height in px on the 1080p frame
LEFT, BOTTOM = 40, 1046   # pill sits in the bottom-left corner, under the caption line (captions centre at y 970)


def png(handle: str, out: Path) -> Path:
    text = handle if handle.startswith("@") else f"@{handle}"
    img = Image.new("RGBA", (1920, 1080), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(FONT), SIZE)
    x0, y0, x1, y1 = d.textbbox((0, 0), text, font=font)
    pad_x, pad_y = 18, 10
    w, h = x1 - x0 + pad_x * 2, y1 - y0 + pad_y * 2
    top = BOTTOM - h
    d.rounded_rectangle((LEFT, top, LEFT + w, BOTTOM), radius=h // 2, fill=(10, 10, 10, 235))
    d.text((LEFT + pad_x - x0, top + pad_y - y0), text, font=font, fill=(255, 255, 255, 255))
    img.save(out, "PNG", optimize=True)
    return out
