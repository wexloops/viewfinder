"""The glass look: a heavily blurred copy of the current image behind the whole pane, panels as tinted layers on it.

A terminal can't composite, so the blur is worked out per cell and used as the cell's background color. Widgets
draw on plain black as usual; `Glass` swaps that black for the backdrop at the widget's place on screen. The image
itself is never touched."""
from __future__ import annotations

from functools import lru_cache

from PIL import Image, ImageEnhance, ImageFilter
from rich.cells import cell_len
from rich.color import Color
from rich.segment import Segment
from rich.style import Style
from textual.dom import NoScreen
from textual.geometry import Region
from textual.strip import Strip

RGB = tuple[int, int, int]

# Backgrounds a widget may draw with. Each is replaced by the backdrop under a layer of (tint color, strength).
BLACK = "#000000"
HOVER = "#000001"
SELECT = "#000002"
SELECT_BLUR = "#000003"  # selected, list not focused
EDGE = "#3a3a3d"  # border color; lit from above when glass is on

WHITE: RGB = (255, 255, 255)
ACCENT: RGB = (125, 249, 255)
CLEAR = (WHITE, 0.0)
PANEL = (WHITE, 0.045)
BAR = (WHITE, 0.075)
_LAYERS = {(0, 0, 1): (WHITE, 0.11), (0, 0, 2): (ACCENT, 0.24), (0, 0, 3): (ACCENT, 0.12)}
_EDGE_RGB = (0x3A, 0x3A, 0x3D)

MAX_LUMA = 36  # the backdrop never gets brighter than this, so text on it stays readable
SWATCH = 24
AUDIO_BG: RGB = (13, 20, 20)  # whole Sixel percentages, so the waveform and the cells around it match exactly


def mix(a: RGB, b: RGB, t: float) -> RGB:
    return (round(a[0] + (b[0] - a[0]) * t), round(a[1] + (b[1] - a[1]) * t), round(a[2] + (b[2] - a[2]) * t))


def swatch(img: Image.Image) -> Image.Image:
    """The tiny blurred version of an image that a backdrop is stretched from. Cheap enough to keep per file."""
    small = img.convert("RGB").resize((SWATCH, SWATCH), Image.Resampling.BOX)
    small = ImageEnhance.Color(small.filter(ImageFilter.GaussianBlur(2.6))).enhance(1.45)
    peak = small.convert("L").getextrema()[1] or 1
    k = min(0.45, (MAX_LUMA - 9) / peak)
    return Image.merge("RGB", [c.point([min(255, round(v * k) + lift) for v in range(256)])
                               for c, lift in zip(small.split(), (7, 8, 11))])


def flat_swatch(color: RGB) -> Image.Image:
    return Image.new("RGB", (SWATCH, SWATCH), color)


def idle_swatch() -> Image.Image:
    """The backdrop before there is any media: a quiet glow in the brand colors."""
    im = Image.new("RGB", (3, 3))
    im.putdata([(20, 90, 100), (12, 18, 40), (60, 30, 130), (6, 24, 34), (10, 10, 18), (70, 14, 80),
                (8, 40, 50), (20, 14, 50), (110, 14, 90)])
    return swatch(im.resize((SWATCH, SWATCH), Image.Resampling.BICUBIC))


def _split(text: str, cells: int, width: int) -> tuple[str, int]:
    """How much of TEXT (WIDTH cells wide) to color before a boundary at CELLS, without cutting a wide character
    or an accent in half. Returns (that part, its width)."""
    if width == len(text) and text.isascii():
        return text[:cells], cells
    used = n = 0
    for ch in text:
        w = cell_len(ch)
        if used >= cells and w:
            break
        used += w
        n += 1
    return text[:n], used


@lru_cache(maxsize=16384)
def _restyle(style: Style | None, bg: RGB, edge: float) -> Style:
    fg = Color.from_rgb(*mix(bg, WHITE, edge)) if edge >= 0 else None
    return (style or Style()) + Style(color=fg, bgcolor=Color.from_rgb(*bg))


class Backdrop:
    """The color behind every cell of the pane. With no swatch it is flat black (glass off, fullscreen)."""

    def __init__(self, source: Image.Image | None, cols: int, rows: int) -> None:
        self.on = source is not None
        self.cols, self.rows = max(cols, 1), max(rows, 1)
        self._px = source.resize((self.cols, self.rows), Image.Resampling.BICUBIC).load() if source else None
        self._runs: dict[tuple, list[tuple[int, RGB]]] = {}

    def base(self, x: int, y: int) -> RGB:
        if self._px is None:
            return (0, 0, 0)
        return self._px[min(max(x, 0), self.cols - 1), min(max(y, 0), self.rows - 1)]

    def runs(self, y: int, layer: tuple[RGB, float]) -> list[tuple[int, RGB]]:
        """Row Y under a layer, as (end column, color) runs. Neighbors that look the same are merged,
        which keeps the number of escape codes sent to the terminal small."""
        key = (y, layer)
        if key not in self._runs:
            out: list[tuple[int, RGB]] = []
            last = self.base(0, y)
            for x in range(1, self.cols):
                c = self.base(x, y)
                if max(abs(c[0] - last[0]), abs(c[1] - last[1]), abs(c[2] - last[2])) > 1:
                    out.append((x, mix(last, *layer)))
                    last = c
            out.append((1 << 30, mix(last, *layer)))
            self._runs[key] = out
        return self._runs[key]

    def glaze(self, strip: Strip, x: int, y: int, layer: tuple[RGB, float], edge: float = 0.2) -> Strip:
        """Replace the plain backgrounds of STRIP, which starts at screen cell (x, y)."""
        if not self.on:
            layer = CLEAR
        out: list[Segment] = []
        for seg in strip:
            text, style, control = seg
            if control or not text or text[0] == "\x1b":  # raw graphics and cursor moves
                out.append(seg)
                continue
            width = seg.cell_length
            bg = style.bgcolor.triplet if style and style.bgcolor else None
            over = _LAYERS.get(tuple(bg)) if bg else None
            if bg and over is None and tuple(bg) != (0, 0, 0):
                out.append(seg)
                x += width
                continue
            fg = style.color.triplet if style and style.color else None
            lit = edge if self.on and fg and tuple(fg) == _EDGE_RGB else -1.0
            rest = text
            for end, color in self.runs(y, over or layer):
                if end <= x:
                    continue
                if x + width <= end:
                    out.append(Segment(rest, _restyle(style, color, lit)))
                    x += width
                    break
                part, used = _split(rest, end - x, width)
                out.append(Segment(part, _restyle(style, color, lit)))
                rest = rest[len(part):]
                width -= used
                x += used
                if not rest:
                    break
        return Strip(out, strip.cell_length)


class Glass:
    """Mixin for widgets that sit on the backdrop. Goes before the Textual base class."""

    glass: tuple[RGB, float] = CLEAR  # not named "layer": Textual widgets already have one

    def render_lines(self, crop: Region) -> list[Strip]:
        strips = super().render_lines(crop)
        backdrop: Backdrop | None = getattr(self.app, "backdrop", None)
        if backdrop is None:
            return strips
        try:
            region = self.region
        except NoScreen:
            return strips
        height = max(region.height - 1, 1)
        out = []
        for i, strip in enumerate(strips):
            row = crop.y + i
            # light falls from above: the top edge catches it, the bottom one barely does
            out.append(backdrop.glaze(strip, region.x + crop.x, region.y + row, self.glass, 0.42 - 0.30 * row / height))
        return out
