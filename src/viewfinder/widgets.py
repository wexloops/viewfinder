"""Widgets of the pane: glass containers, a list that only draws what is on screen, a viewer that encodes off the UI thread."""
from __future__ import annotations

import itertools
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.geometry import Region, Size
from textual.message import Message
from textual.screen import Screen
from textual.scroll_view import ScrollView
from textual.scrollbar import ScrollBar
from textual.strip import Strip
from textual.widgets import Static

from .glass import BAR, BLACK, HOVER, PANEL, SELECT, SELECT_BLUR, Glass


class GlassScreen(Glass, Screen):
    pass


class GlassRow(Glass, Horizontal):
    glass = BAR


class GlassStage(Glass, Vertical):
    pass


class GlassText(Glass, Static):
    pass


class GlassBarText(Glass, Static):
    glass = BAR


class GlassCard(Glass, Static):
    glass = PANEL


class GlassScrollBar(Glass, ScrollBar):
    glass = PANEL


# ----- list -----------------------------------------------------------------
@dataclass
class Row:
    """One line of the list. `label` is console markup, or a function that makes it when the row is first drawn."""

    kind: str  # "file", "dir", "group" or "note"
    label: object
    path: Path | None = None
    project: str = ""
    check: bool = False  # look up whether the file still exists once the row is on screen
    _text: Text | None = field(default=None, repr=False)

    def text(self, exists: bool = True) -> Text:
        if self._text is None:
            self._text = Text.from_markup(self.label() if callable(self.label) else self.label)
        if exists:
            return self._text
        gone = self._text.copy()
        gone.append("  missing", "#b9834f")
        gone.stylize("strike", 0, len(self._text))
        return gone


class MediaList(Glass, ScrollView, can_focus=True):
    """A list that costs the same with ten rows or ten thousand: rows are drawn, and their files checked,
    only while they are visible. File checks run in a thread, because a stat on /mnt/c takes about a millisecond."""

    glass = PANEL
    BINDINGS = [
        Binding("up", "move(-1)", show=False), Binding("down", "move(1)", show=False),
        Binding("pageup", "page(-1)", show=False), Binding("pagedown", "page(1)", show=False),
        Binding("home", "edge(0)", show=False), Binding("end", "edge(1)", show=False),
        Binding("enter", "select", show=False),
    ]

    class Highlighted(Message):
        def __init__(self, row: Row) -> None:
            super().__init__()
            self.row = row

    class Selected(Message):
        def __init__(self, row: Row) -> None:
            super().__init__()
            self.row = row

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.rows: list[Row] = []
        self.index: int | None = None
        self._hover: int | None = None
        self._exists: dict[Path, bool] = {}
        self._checked: set[Path] = set()
        self._want: list[Path] = []

    @property
    def vertical_scrollbar(self) -> ScrollBar:
        if self._vertical_scrollbar is None:
            bar = self._vertical_scrollbar = GlassScrollBar(vertical=True, name="vertical",
                                                            thickness=self.scrollbar_size_vertical)
            bar.display = False
            self.app._start_widget(self, bar)
        return self._vertical_scrollbar

    # rows
    def set_rows(self, rows: list[Row], index: int | None = None) -> None:
        self.rows = rows
        self.index = index
        self._hover = None
        self._checked.clear()  # keep the last known answers on screen while they are checked again
        self.virtual_size = Size(0, len(rows))
        self.scroll_to(y=0, animate=False, immediate=True)
        self._reveal()
        self.refresh()

    def find(self, path: Path) -> int | None:
        return next((i for i, r in enumerate(self.rows) if r.path == path and r.kind in ("file", "dir")), None)

    def select_path(self, path: Path) -> bool:
        """Move the highlight to PATH without announcing it. False when PATH isn't listed."""
        row = self.current
        i = self.index if row and row.path == path else self.find(path)
        if i is None:
            return False
        self.index = i
        self._reveal()
        self.refresh()
        return True

    @property
    def current(self) -> Row | None:
        return self.rows[self.index] if self.index is not None and 0 <= self.index < len(self.rows) else None

    def _reveal(self) -> None:
        if self.index is None:
            return
        height = max(self.scrollable_content_region.height, 1)
        top = round(self.scroll_y)
        if self.index < top:
            self.scroll_to(y=self.index, animate=False, immediate=True)
        elif self.index >= top + height:
            self.scroll_to(y=self.index - height + 1, animate=False, immediate=True)

    def on_resize(self) -> None:
        self._reveal()

    def _go(self, i: int, step: int) -> None:
        """Highlight row I, or the next one in direction STEP that can be highlighted."""
        i = min(max(i, 0), len(self.rows) - 1)
        while 0 <= i < len(self.rows) and self.rows[i].kind == "note":
            i += step
        if 0 <= i < len(self.rows) and i != self.index:
            self.index = i
            self._reveal()
            self.refresh()
            self.post_message(self.Highlighted(self.rows[i]))

    def action_move(self, delta: int) -> None:
        self._go(0 if self.index is None else self.index + delta, delta)

    def action_page(self, delta: int) -> None:
        self._go((self.index or 0) + delta * max(self.scrollable_content_region.height - 1, 1), delta)

    def action_edge(self, end: int) -> None:
        self._go(len(self.rows) - 1 if end else 0, -1 if end else 1)

    def action_select(self) -> None:
        if self.current and self.current.kind != "note":
            self.post_message(self.Selected(self.current))

    # mouse
    def _row_at(self, event: events.MouseEvent) -> int | None:
        offset = event.get_content_offset(self)
        if offset is None:
            return None
        i = offset.y + round(self.scroll_y)
        return i if 0 <= i < len(self.rows) and self.rows[i].kind != "note" else None

    def on_mouse_move(self, event: events.MouseMove) -> None:
        i = self._row_at(event)
        if i != self._hover:
            self._hover = i
            self.refresh()

    def on_leave(self) -> None:
        if self._hover is not None:
            self._hover = None
            self.refresh()

    def on_click(self, event: events.Click) -> None:
        i = self._row_at(event)
        if i is not None:
            self.index = i
            self.refresh()
            self.post_message(self.Selected(self.rows[i]))

    # drawing
    def render_line(self, y: int) -> Strip:
        width = self.scrollable_content_region.width
        i = y + round(self.scroll_y)
        if i >= len(self.rows):
            return Strip.blank(width, Style(bgcolor=BLACK))
        row = self.rows[i]
        if row.check and row.path not in self._checked:
            self._checked.add(row.path)
            if not self._want:
                self.call_later(self._check_files)
            self._want.append(row.path)
        text = row.text(self._exists.get(row.path, True))
        bar = " "
        if i == self.index:
            bg = SELECT if self.has_focus else SELECT_BLUR
            base, bar = Style(color="#ffffff", bgcolor=bg, bold=self.has_focus), "▌"
        else:
            base = Style(color="#d2cdc3", bgcolor=HOVER if i == self._hover else BLACK)
        segments = [Segment(bar, base + Style(color="#7DF9FF")),
                    *Segment.apply_style(text.render(self.app.console), base)]
        return Strip(segments).adjust_cell_length(width, base).simplify()

    def _check_files(self) -> None:
        paths, self._want = self._want, []

        def check() -> None:
            found = {p: p.exists() for p in paths}
            self.app.call_from_thread(self._checked_files, found)

        self.run_worker(check, thread=True, group="exists")

    def _checked_files(self, found: dict[Path, bool]) -> None:
        changed = any(self._exists.get(p, True) != ok for p, ok in found.items())
        self._exists.update(found)
        if changed:
            self.refresh()


# ----- viewer ---------------------------------------------------------------
_tokens = itertools.count()
_encoded: OrderedDict[tuple, str] = OrderedDict()  # ready-to-print Sixel, most recent last
ENCODED_MAX = 12


def _token(img) -> int:
    """An identity for a decoded image that, unlike id(), is never reused."""
    if not hasattr(img, "_vf_token"):
        img._vf_token = next(_tokens)
    return img._vf_token


def _remember(key: tuple, data: str) -> None:
    _encoded[key] = data
    while len(_encoded) > ENCODED_MAX:
        try:
            _encoded.popitem(last=False)
        except KeyError:
            break


def prewarm_sixel(img, stage: Size, cell: tuple[int, int]) -> None:
    """Scale and encode IMG for a stage of this many cells. Runs in a worker, so drawing it later is instant."""
    from textual_image._geometry import ImageSize
    from textual_image._sixel import image_to_sixels
    from textual_image._terminal import CellSize

    cs = CellSize(*cell)
    size = ImageSize(img.width, img.height, "auto", "auto")
    cols, _ = size.get_cell_size(stage.width, stage.height, cs)
    _, rows = size.get_cell_size(cols, stage.height, cs)
    if cols < 1 or rows < 1:
        return
    key = (_token(img), cols, rows, *cell)
    if key not in _encoded:
        _remember(key, image_to_sixels(img.resize((cols * cs.width, rows * cs.height)), None, (0, 0, 0, 1.0)))


def image_widget_class(protocol: str):
    from textual_image import widget as w
    cls = {"auto": w.Image, "sixel": w.SixelImage, "tgp": w.TGPImage,
           "halfcell": w.HalfcellImage, "unicode": w.UnicodeImage}[protocol]
    return _fast_sixel() if cls is w.SixelImage else cls


def _cache_record(base, **values):
    """The library's private cache entry, by field name, because releases add fields.
    None when it needs something unknown: the library then encodes the image itself, slower but right."""
    try:
        return base._CachedSixels(**{f: values[f] for f in base._CachedSixels._fields})
    except (AttributeError, KeyError, TypeError):
        return None


_FastSixel = None


def _fast_sixel():
    """textual-image's Sixel widget, printing prewarmed data when there is some. Without it, it behaves as before."""
    global _FastSixel
    if _FastSixel:
        return _FastSixel
    from textual_image._terminal import get_cell_size
    from textual_image.widget import sixel as base

    class Impl(Glass, base._ImageSixelImpl, can_focus=False, inherit_css=False):
        def render_lines(self, crop: Region) -> list[Strip]:
            size = self.content_size
            whole = crop.x == 0 and crop.y == 0 and crop.size == size
            if self.image is not None and whole:
                cs = get_cell_size()
                key = (_token(self.image), size.width, size.height, cs.width, cs.height)
                cached = self._cached_sixels
                if key in _encoded and cached is None:
                    self._cached_sixels = _cache_record(
                        base, image=self.image, content_crop=crop, content_size=size, terminal_sizes=cs,
                        sixel_options=self._sixel_options, background=self._get_background_rgba(),
                        sixel_data=_encoded[key], background_matters=False)  # transparency is already over black
                strips = super().render_lines(crop)
                if self._cached_sixels is not None and key not in _encoded:
                    _remember(key, self._cached_sixels.sixel_data)
                return strips
            return super().render_lines(crop)

    class FastSixel(base.Image, Renderable=base._NoopRenderable):
        def compose(self):
            yield Impl(self.image, self._sixel_options)

    _FastSixel = FastSixel
    return FastSixel
