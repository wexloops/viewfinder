"""The Viewfinder pane: header, viewer, folder tree or history below, one-line key bar, all on a glass backdrop."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections import OrderedDict
from functools import partial
from pathlib import Path

from rich.markup import escape
from textual import work
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.widgets import Static

from . import __version__, state
from .glass import AUDIO_BG, EDGE, Backdrop, flat_swatch, idle_swatch, swatch
from .media import Info, MediaError, contact_sheet, extract_frames, load_image, probe, tint_waveform, waveform
from .widgets import (GlassBarText, GlassCard, GlassRow, GlassScreen, GlassStage, GlassText, MediaList, Row,
                      image_widget_class, prewarm_sixel)

# HYPRGRPH palette: bone on black, one accent per media kind.
BONE = "#ece8df"
CYAN = "#7DF9FF"
MAGENTA = "#FF2BD6"
LIME = "#D4FF3A"
VIOLET = "#8B5CFF"
ORANGE = "#FF7A1A"
DIM = "#c4beb3"
FAINT = "#aea89d"

KIND_COLOR = {"image": CYAN, "video": MAGENTA, "audio": LIME}
KIND_GLYPH = {"image": "◆", "video": "▶", "audio": "♪"}
KIND_LABEL = {"image": "IMAGE", "video": "VIDEO", "audio": "AUDIO"}
FILTERS = ["all", "image", "video", "audio"]
FILTER_LABEL = {"all": "all media", "image": "images", "video": "video", "audio": "audio"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_DELAY = 0.2

BRAND = "VIEWFINDER " + ".".join(__version__.split(".")[:2])

KEY_HELP = [
    ("arrows", "browse; the viewer previews as you move"),
    ("enter", "open a folder, show a file, fold a project"),
    ("space", "play video or audio with mpv (esc returns)"),
    ("n / p", "next / previous in history"),
    ("c", "compare: flip to the previous file and back"),
    ("m", "filter the list: all, images, video, audio"),
    ("h", "switch the list: folder tree / history"),
    ("a", "history: this terminal / all terminals"),
    ("y / Y", "copy the path / the Windows path"),
    ("o / O", "open in the default app / reveal in folder"),
    ("r", "reload the current file"),
    ("t / f", "hide the list / fullscreen on plain black"),
    ("g", "glass on / off"),
    ("backspace", "up one folder"),
    ("?", "this help"),
    ("q", "quit"),
]


def _glyph(p: Path) -> str:
    k = state.kind(p)
    return f"[{KIND_COLOR[k]}]{KIND_GLYPH[k]}[/] " if k else "  "


def _short(p: Path | str, width: int) -> str:
    """Home-relative path, middle-truncated to WIDTH characters."""
    s = str(p)
    home = str(Path.home())
    if s == home or s.startswith(home + os.sep):
        s = "~" + s[len(home):]
    if len(s) <= width:
        return s
    keep = max(width - 1, 4)
    head = keep // 3
    return s[:head] + "…" + s[-(keep - head):]


def _history_label(e: state.Entry) -> str:
    when = time.strftime("%H:%M", time.localtime(e.ts)) if e.ts else "--:--"
    tag = f"{e.agent}·{e.session_tag}" if e.session_tag else e.agent
    tag = f"  [{FAINT}]{escape(tag)}[/]" if tag else ""
    return f"  [{FAINT}]{when}[/]  {_glyph(e.path)}{escape(e.path.name)}{tag}"


def open_command(path: Path, *, reveal: bool = False, platform: str | None = None,
                 wsl: bool | None = None, wslpath=None) -> list[str]:
    """The OS command that opens PATH (or reveals it in its folder). Pure, so it can be tested."""
    platform = platform or sys.platform
    wsl = bool(os.environ.get("WSL_DISTRO_NAME")) if wsl is None else wsl
    if wsl:
        to_win = wslpath or _wslpath
        if reveal:
            win = to_win(str(path))
            if win:
                return ["explorer.exe", f"/select,{win}"]
            return ["cmd.exe", "/c", "start", "", to_win(str(path.parent)) or str(path.parent)]
        return ["cmd.exe", "/c", "start", "", to_win(str(path)) or str(path)]
    if platform == "darwin":
        return ["open", "-R", str(path)] if reveal else ["open", str(path)]
    if platform.startswith("win"):
        return ["explorer.exe", f"/select,{path}"] if reveal else ["explorer.exe", str(path)]
    # Linux: no portable "select the file", so reveal opens the directory
    return ["xdg-open", str(path.parent if reveal else path)]


def _wslpath(p: str) -> str:
    try:
        return subprocess.run(["wslpath", "-w", p], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class Viewfinder(App):
    TITLE = BRAND
    CSS = f"""
    Screen {{ background: black; color: {BONE}; }}
    #header {{ height: 2; padding: 0 1; background: black; }}
    #title {{ width: 1fr; height: 2; background: black; text-wrap: nowrap; text-overflow: ellipsis; }}
    #where {{ width: auto; height: 2; background: black; text-align: right; color: {DIM}; }}
    #stage {{ height: 1fr; width: 100%; align: center middle; background: black; }}
    #viewer {{ width: auto; height: auto; }}
    #placeholder {{
        width: auto; height: auto; max-height: 100%; color: {DIM}; padding: 0 2;
        background: black; border: round {EDGE};
    }}
    #tree {{
        height: 12; background: black; border: round {EDGE};
        border-title-color: {DIM}; border-title-align: left; border-title-style: none;
        border-title-background: black; border-subtitle-color: {FAINT}; border-subtitle-align: right;
        overflow-x: hidden; scrollbar-size: 1 1; scrollbar-color: #6f6b66; scrollbar-color-hover: {DIM};
        scrollbar-color-active: {CYAN}; scrollbar-background: black;
        scrollbar-background-hover: black; scrollbar-background-active: black;
    }}
    #tree:focus {{ background-tint: black 0%; }}
    #footer {{ height: 1; padding: 0 1; background: black; }}
    #keys {{ width: 1fr; background: black; color: {DIM}; overflow: hidden; text-wrap: nowrap; text-overflow: ellipsis; }}
    #brand {{ width: auto; background: black; text-align: right; }}
    .hidden {{ display: none; }}
    """
    BINDINGS = [
        Binding("space", "play", "play", show=False),
        Binding("n", "next", "next", show=False),
        Binding("p", "prev", "prev", show=False),
        Binding("c", "compare", "compare", show=False),
        Binding("m", "filter", "filter", show=False),
        Binding("o", "open", "open", show=False),
        Binding("O", "reveal", "reveal in folder", show=False),
        Binding("t", "toggle_tree", "tree", show=False),
        Binding("h", "toggle_history", "history", show=False),
        Binding("a", "toggle_all", "all terminals", show=False),
        Binding("f", "fullscreen", "full", show=False),
        Binding("g", "glass", "glass", show=False),
        Binding("backspace", "up_dir", "up", show=False),
        Binding("r", "reload", "reload", show=False),
        Binding("y", "copy_path", "copy path", show=False),
        Binding("Y", "copy_path_native", "copy native path", show=False),
        Binding("question_mark", "help", "keys", show=False),
        Binding("escape", "dismiss", "close", show=False),
        Binding("q", "quit", "quit", show=False),
    ]

    def __init__(self, protocol: str = "auto", scope: str = "") -> None:
        super().__init__()
        self.scope = scope  # the terminal this pane belongs to; '' = every terminal
        self.show_all = False
        self._ImageWidget = image_widget_class(protocol)
        self.protocol = protocol
        self.current: Path | None = None
        self.previous: Path | None = None
        self.info: Info | None = None
        self.idx = -1
        self.tree_dir: Path | None = None
        self.filter = "all"
        self.frames: list[Path] = []
        self.frame_i = 0
        self._player = None
        self._sig: object = None
        self._fullscreen = False
        self._help = False
        self.panel = "tree"  # or "history"
        self._preview_timer = None
        self._flash_timer = None
        self._spin_timer = None
        self._spin_i = 0
        self._spin_from = 0.0
        self._loading = ""
        self.collapsed: set[str] = set()
        self._decoded: OrderedDict[tuple, object] = OrderedDict()
        self.error: str = ""
        self._glass = state.glass_enabled()
        self._swatch = idle_swatch()
        self.backdrop: Backdrop | None = None  # what every glass widget paints itself on

    def get_default_screen(self) -> GlassScreen:
        return GlassScreen(id="_default")

    # ----- layout -------------------------------------------------------
    def compose(self) -> ComposeResult:
        with GlassRow(id="header"):
            yield GlassBarText("", id="title")
            yield GlassBarText("", id="where")
        with GlassStage(id="stage"):
            yield self._ImageWidget(None, id="viewer")
            yield GlassCard("", id="placeholder")
        yield MediaList(id="tree")
        with GlassRow(id="footer"):
            yield GlassBarText("", id="keys")
            yield GlassBarText("", id="brand")

    def on_mount(self) -> None:
        state.ensure_dirs()
        state.prune_panes()
        try:
            state.claim_pane(self.scope)
        except OSError:
            pass
        self._sig = state.signature(self.scope)  # baseline before reading history, so nothing pushed after this is missed
        self._paint_backdrop()
        self._fit_tree()
        self._render_footer()
        self.set_interval(0.25, self._poll_queue)
        self.query_one("#tree", MediaList).focus()
        hist = self._history()
        for i in range(len(hist) - 1, -1, -1):
            if hist[i].exists():
                self.idx = i
                self.show(hist[i])
                return
        self._show_empty()
        self._populate_tree(Path.cwd())

    def on_resize(self) -> None:
        self._paint_backdrop()
        self._fit_tree()
        self._render_footer()
        if self.current:
            self._render_header(self.current)
        self._render_panel_title()
        try:
            self.query_one("#viewer").refresh(layout=True)
        except Exception:
            pass

    # ----- closing ------------------------------------------------------
    @property
    def _open(self) -> bool:
        """False once the pane is closing and its widgets are going away."""
        return bool(self.query("#title") and self.query("#tree"))

    def _deliver(self, fn, *args) -> None:
        """Hand a worker's result to the UI thread, or drop it if the pane has closed in the meantime."""
        self.call_from_thread(lambda: fn(*args) if self._open else None)

    # ----- glass --------------------------------------------------------
    @property
    def _can_glass(self) -> bool:
        """Without 24-bit color the soft backdrop turns into hard blocks, so it stays off."""
        return self.console.color_system in ("truecolor", "windows")

    @property
    def _glass_on(self) -> bool:
        return self._glass and self._can_glass and not self._fullscreen

    def _glass_changed(self) -> None:
        self._paint_backdrop()
        if self.current and not self.error and not self._help and state.kind(self.current) == "audio":
            self.show(self.current, refresh_tree=False)  # a waveform is painted for the backdrop it sits on

    def _paint_backdrop(self) -> None:
        """Fullscreen is for judging an image, so it is always on plain black."""
        source = self._swatch if self._glass_on else None
        self.backdrop = Backdrop(source, self.size.width, self.size.height)
        for w in (self.screen, *self.screen.query("*")):
            w.refresh()

    def action_glass(self) -> None:
        if not self._can_glass:
            self.flash("glass needs a terminal with 24-bit color (COLORTERM=truecolor)", "info")
            return
        self._glass = not self._glass
        state.set_glass(self._glass)
        self._glass_changed()
        self.flash("glass on" if self._glass else "glass off", "info")

    def _fit_tree(self) -> None:
        h = self.size.height
        self.query_one("#tree").styles.height = max(5, min(14, h // 3))

    def on_unmount(self) -> None:
        state.release_pane(self.scope)

    # ----- queue --------------------------------------------------------
    @property
    def _history_scope(self) -> str:
        return "" if self.show_all else self.scope

    def _history(self) -> list[Path]:
        return state.history(self._history_scope)

    def _poll_queue(self) -> None:
        sig = state.signature(self.scope)
        if sig == self._sig or not self._open:
            return
        self._sig = sig
        p = state.read_queue(self.scope)
        if p and p.exists():
            self.idx = len(self._history()) - 1
            self.show(p, arrived=True)

    # ----- stage states -------------------------------------------------
    def _stage(self, image=None, text: str | None = None) -> None:
        """Show an image in the viewer, or a text block (empty, loading, error, help) in its place."""
        viewer = self.query_one("#viewer")
        ph = self.query_one("#placeholder", Static)
        try:
            if viewer.image is not image:  # setting it rebuilds the widget, so not on every spinner frame
                viewer.image = image
        except Exception as e:  # never let one bad file take the pane down
            viewer.image = None
            text = self._error_text(f"couldn't draw this image: {e}")
        viewer.set_class(image is None, "hidden")
        ph.set_class(text is None, "hidden")
        if text is not None:
            ph.update(text)

    def _show_empty(self) -> None:
        self._stop_spinner()
        self.query_one("#title", Static).update(f"[{BONE} bold]Viewfinder[/]\n[{DIM}]waiting for media[/]")
        self.query_one("#where", Static).update(f"[{FAINT}]{self._effective_protocol()}[/]\n")
        rows = [
            ("vf show FILE", "push any image, video or audio here"),
            ("vf setup claude", "show what Claude Code reads, automatically"),
            ("vf doctor", "check ffmpeg, mpv and terminal graphics"),
        ]
        body = "\n".join(f"[{CYAN}]{cmd:<17}[/][{DIM}]{desc}[/]" for cmd, desc in rows)
        self._stage(None, f"[{BONE} bold]◎  VIEWFINDER[/]\n[{FAINT}]a media pane beside your agent[/]\n\n{body}")

    def _error_text(self, reason: str, path: Path | None = None) -> str:
        where = f"\n[{FAINT}]{escape(_short(path, 70))}[/]" if path else ""
        return f"[{ORANGE} bold]can't show this file[/]\n[{DIM}]{escape(reason)}[/]{where}"

    def _show_error(self, path: Path, reason: str) -> None:
        self._stop_spinner()
        self.error = reason
        self._render_header(path)
        self._stage(None, self._error_text(reason, path))

    def _start_spinner(self, what: str) -> None:
        """Whatever is on screen stays for a moment, so a file that loads quickly replaces it without a flicker."""
        self._loading = what
        self._spin_i = 0
        self._spin_from = time.monotonic() + SPINNER_DELAY
        if not self._spin_timer:
            self._spin_timer = self.set_interval(0.08, self._tick_spinner)

    def _tick_spinner(self) -> None:
        if not self._loading or time.monotonic() < self._spin_from or not self._open:
            return
        color = KIND_COLOR.get(state.kind(self.current), CYAN) if self.current else CYAN
        frame = SPINNER[self._spin_i % len(SPINNER)]
        self._spin_i += 1
        self._stage(None, f"[{color}]{frame}[/]  [{DIM}]{self._loading}[/]")

    def _stop_spinner(self) -> None:
        self._loading = ""
        if self._spin_timer:
            self._spin_timer.stop()
            self._spin_timer = None

    # ----- showing ------------------------------------------------------
    def show(self, path: Path, refresh_tree: bool = True, arrived: bool = False) -> None:
        """Put PATH on the stage. ARRIVED: an agent just pushed it, so it may be new in the folder too."""
        self._stop_player()
        self._help = False
        if path != self.current and self.current is not None:
            self.previous = self.current
        self.current = path
        self.info = None
        self.error = ""
        hist = self._history()
        if not (0 <= self.idx < len(hist) and hist[self.idx] == path) and (i := state.history_index(path, self._history_scope)) >= 0:
            self.idx = i
        self._render_header(path)
        if not path.exists():
            self._show_error(path, "file not found: it was moved or deleted")
        else:
            k = state.kind(path)
            if k != "image":  # Pillow already reports an image's size, no need to start ffprobe
                self._probe(path)
            if k == "video":
                self._start_spinner("building contact sheet")
                self._load_sheet(path, self._sixel_target())
            elif k == "audio":
                self._start_spinner("drawing waveform")
                self._load_wave(path, self._sixel_target())
            else:
                cached = self._decoded_get(path)
                if cached is not None:
                    self._image_ready(path, *cached)
                else:
                    self._start_spinner("decoding")
                    self._load_image(path, self._sixel_target())
        self._render_footer()
        tree = self.query_one("#tree", MediaList)
        if self.panel == "history":
            if arrived or not tree.select_path(path):
                self._populate_history()
                tree.select_path(path)
        elif refresh_tree and (self.tree_dir != path.parent or (arrived and tree.find(path) is None)):
            self._populate_tree(path.parent, select=path)
        else:
            tree.select_path(path)

    def _sixel_target(self):
        """(stage size, cell size) for encoding ahead of time in a worker; None when not drawing Sixel."""
        if self._effective_protocol() != "sixel":
            return None
        from textual_image._terminal import get_cell_size
        cs = get_cell_size()
        return self.query_one("#stage").content_region.size, (cs.width, cs.height)

    def _key(self, path: Path) -> tuple | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (str(path), st.st_mtime_ns, st.st_size)

    def _decoded_get(self, path: Path):
        key = self._key(path)
        if key and key in self._decoded:
            self._decoded.move_to_end(key)
            return self._decoded[key]
        return None

    def _decoded_put(self, path: Path, item: tuple) -> None:
        key = self._key(path)
        if key:
            self._decoded[key] = item
            while len(self._decoded) > 8:
                self._decoded.popitem(last=False)

    @work(thread=True, exclusive=True, group="probe")
    def _probe(self, path: Path) -> None:
        info = probe(path)
        if self.current == path:
            self._deliver(self._apply_info, path, info)

    def _apply_info(self, path: Path, info: Info) -> None:
        if self.current != path:
            return
        if self.info and not info.width:  # keep Pillow's dimensions when ffprobe is missing
            info.width, info.height = self.info.width, self.info.height
        self.info = info
        self._render_header(path)

    @work(thread=True, exclusive=True, group="load")
    def _load_image(self, path: Path, target) -> None:
        try:
            img, w, h = load_image(path)
            small = self._prepare(path, img, target)
        except MediaError as e:
            if self.current == path:
                self._deliver(self._show_error, path, str(e))
            return
        if self.current == path:
            self._deliver(self._image_ready, path, img, w, h, small)

    def _prepare(self, path: Path, img, target):
        """The slow parts of drawing IMG, done in the worker: its backdrop and its Sixel data."""
        small = swatch(img)
        if target and self.current == path:
            prewarm_sixel(img, *target)
        return small

    def _image_ready(self, path: Path, img, w: int, h: int, small) -> None:
        self._decoded_put(path, (img, w, h, small))
        if self.current != path:
            return
        self._stop_spinner()
        if self.info is None:
            self.info = Info(width=w, height=h, size=path.stat().st_size if path.exists() else 0)
        elif not self.info.width:
            self.info.width, self.info.height = w, h
        self._render_header(path)
        self._reveal(img, small)

    def _reveal(self, img, small) -> None:
        with self.batch_update():  # image and backdrop change in the same frame
            self._swatch = small
            self._stage(img)
            self._paint_backdrop()

    @work(thread=True, exclusive=True, group="load")
    def _load_sheet(self, path: Path, target) -> None:
        self._load_derived(path, contact_sheet(path), "contact sheet", target)

    @work(thread=True, exclusive=True, group="load")
    def _load_wave(self, path: Path, target) -> None:
        glass = self._glass_on
        self._load_derived(path, waveform(path), "waveform", target, AUDIO_BG if glass else (0, 0, 0))

    def _load_derived(self, path: Path, out: Path | None, what: str, target, wave_bg=None) -> None:
        img = small = None
        error = ""
        if out is not None:
            try:
                img, _, _ = load_image(out)
                if wave_bg is not None:  # drawn on the backdrop's own color, so no box shows around it
                    img = tint_waveform(img, wave_bg)
                small = self._prepare(path, img, target)
                if wave_bg is not None:
                    small = flat_swatch(AUDIO_BG)
            except MediaError as e:
                error = str(e)
        self._deliver(self._derived_ready, path, img, small, what, error)

    def _derived_ready(self, path: Path, img, small, what: str, error: str) -> None:
        if self.current != path:
            return
        if error:
            self._show_error(path, error)
            return
        if img is None:
            if not shutil.which("ffmpeg"):
                self._show_error(path, f"ffmpeg not found, so no {what}. Run: vf doctor")
            else:
                self._show_error(path, f"ffmpeg couldn't read this file to build a {what}")
            return
        self._stop_spinner()
        self._reveal(img, small)

    # ----- header / footer ------------------------------------------------
    def _render_header(self, path: Path | None) -> None:
        if path is None:
            return
        k = state.kind(path)
        color = KIND_COLOR.get(k, BONE)
        badge = f"[{color} bold]{KIND_LABEL.get(k, 'FILE')}[/]"
        if self.error:
            meta = f"[{DIM}]{self.info.human() if self.info else ''}[/]   [{ORANGE}]can't show[/]"
        else:
            meta = f"[{DIM}]{self.info.human() if self.info else '…'}[/]"
            note = {"video": "space to play", "audio": "space to listen"}.get(k, "")
            if self._player:
                note = "playing preview · space to stop"
            if note:
                meta += f"   [{FAINT}]{note}[/]"
        name_w = max(self.size.width - 22, 12)
        name = escape(path.name if len(path.name) <= name_w else path.name[: name_w - 1] + "…")
        self.query_one("#title", Static).update(f"{badge}  [{BONE} bold]{name}[/]\n{meta}")
        hist = self._history()
        pos = f"{self.idx + 1} / {len(hist)}" if hist and 0 <= self.idx < len(hist) and hist[self.idx] == path else ""
        prev = self.previous.name if self.previous else ""
        prev = prev if len(prev) <= 18 else prev[:17] + "…"
        cmp = f"[{VIOLET}]c ⇄[/] [{DIM}]{escape(prev)}[/]" if prev and self.size.width >= 70 else ""
        self.query_one("#where", Static).update(f"[{DIM}]{pos}[/]\n{cmp}")

    def _render_footer(self) -> None:
        hints = [("space", "play"), ("?", "keys"), ("n/p", "history"), ("c", "compare"), ("m", "filter"),
                 ("h", "tree/history"), ("y", "copy"), ("o/O", "open/reveal"), ("f", "full"), ("g", "glass"), ("q", "quit")]
        if self._fullscreen:
            hints = [("f", "exit full")] + [h for h in hints if h[0] != "f"]
        w = self.size.width
        brand = BRAND if w >= 64 else "VF"
        room = w - len(brand) - 4
        parts, used = [], 0
        for key, label in hints:
            seg = len(key) + 1 + len(label) + 2
            if used + seg > room:
                break
            parts.append(f"[{BONE}]{escape(key)}[/] [{DIM}]{label}[/]")
            used += seg
        if not self._flash_timer:
            self.query_one("#keys", Static).update("  ".join(parts))
        self.query_one("#brand", Static).update(f"[{CYAN}]{brand}[/]")

    def flash(self, msg: str, level: str = "ok") -> None:
        """A transient message in the key bar."""
        color = {"ok": LIME, "warn": ORANGE, "info": CYAN}[level]
        mark = {"ok": "✓", "warn": "!", "info": "·"}[level]
        if self._flash_timer:
            self._flash_timer.stop()
        self.query_one("#keys", Static).update(f"[{color}]{mark}[/] [{BONE}]{escape(msg)}[/]")
        self._flash_timer = self.set_timer(3.5, self._end_flash)

    def _end_flash(self) -> None:
        self._flash_timer = None
        self._render_footer()

    # ----- list panel ---------------------------------------------------
    def _passes(self, p: Path) -> bool:
        return self.filter == "all" or state.kind(p) == self.filter

    def _render_panel_title(self) -> None:
        tree = self.query_one("#tree", MediaList)
        flt = "" if self.filter == "all" else f"  [{CYAN}]{FILTER_LABEL[self.filter]}[/]"
        if self.panel == "history":
            where = "by project" if not self.scope else "all terminals" if self.show_all else "this terminal"
            tree.border_title = f"[{BONE}]history[/] [{FAINT}]{where}[/]{flt}"
        else:
            where = _short(self.tree_dir, max(self.size.width - 30, 16)) if self.tree_dir else ""
            tree.border_title = f"[{BONE}]folder[/] [{DIM}]{escape(where)}[/]{flt}"
        tree.border_subtitle = ""

    def _populate_tree(self, d: Path, select: Path | None = None) -> None:
        self.tree_dir = d
        self._render_panel_title()
        self._list_folder(d, self.filter, select)

    @work(thread=True, exclusive=True, group="list")
    def _list_folder(self, d: Path, flt: str, select: Path | None) -> None:
        """Read a folder off the UI thread: on /mnt/c every file costs about a millisecond."""
        dirs: list[Path] = []
        files: list[tuple[float, Path]] = []
        try:
            with os.scandir(d) as it:
                for e in it:
                    p = Path(e.path)
                    try:
                        if state.is_media(p) and (flt == "all" or state.kind(p) == flt) and e.is_file():
                            files.append((e.stat().st_mtime, p))
                        elif not e.name.startswith(".") and e.is_dir():
                            dirs.append(p)
                    except OSError:
                        continue
        except OSError:
            pass
        dirs.sort(key=lambda p: p.name.lower())
        files.sort(key=lambda f: f[0], reverse=True)
        self._deliver(self._folder_listed, d, flt, dirs, [p for _, p in files], select)

    def _folder_listed(self, d: Path, flt: str, dirs: list[Path], files: list[Path], select: Path | None) -> None:
        if self.panel != "tree" or d != self.tree_dir or flt != self.filter:
            return
        rows = [Row("dir", f"[{DIM}]‥  up[/]", d.parent)] if d.parent != d else []
        rows += [Row("dir", f"[{VIOLET}]▸[/] [b]{escape(p.name)}/[/]", p) for p in dirs]
        rows += [Row("file", f"{_glyph(p)}{escape(p.name)}", p) for p in files]
        if not files:
            what = "media" if flt == "all" else FILTER_LABEL[flt]
            rows.append(Row("note", f"[{FAINT}]no {what} in this folder[/]"))
        tree = self.query_one("#tree", MediaList)
        tree.set_rows(rows, 0)
        if select:
            tree.select_path(select)

    def _populate_history(self) -> None:
        """Bottom panel as history: one group per project (agent cwd), newest first, session as a tag."""
        groups: dict[str, list] = {}
        for e in reversed(state.history_entries(self._history_scope)):
            if self._passes(e.path):
                groups.setdefault(e.project or "(no project)", []).append(e)
        rows: list[Row] = []
        for project, entries in groups.items():
            arrow = "▸" if project in self.collapsed else "▾"
            rows.append(Row("group", f"[{VIOLET}]{arrow}[/] [b]{escape(project)}[/]  [{FAINT}]{len(entries)}[/]", project=project))
            if project in self.collapsed:
                continue
            seen: set[Path] = set()
            for e in entries:
                if e.path not in seen:  # collapse repeats of the same file within a project
                    seen.add(e.path)
                    rows.append(Row("file", partial(_history_label, e), e.path, project, check=True))
        if not rows:
            hint = "vf show FILE or an agent read" if self.filter == "all" else f"no {FILTER_LABEL[self.filter]} yet"
            if self._history_scope:
                hint += "  ·  a: all terminals"
            rows = [Row("note", f"[{FAINT}]history is empty: {hint}[/]")]
        self.query_one("#tree", MediaList).set_rows(rows, 0)
        self._render_panel_title()

    def action_toggle_history(self) -> None:
        self.panel = "history" if self.panel == "tree" else "tree"
        self._refresh_panel()
        self.query_one("#tree").remove_class("hidden")
        self.query_one("#tree").focus()

    def action_toggle_all(self) -> None:
        if not self.scope:
            self.flash("this pane already shows every terminal", "info")
            return
        self.show_all = not self.show_all
        # n/p continue from the current file in the new list, or from its newest end if it isn't there
        i = state.history_index(self.current, self._history_scope) if self.current else -1
        self.idx = i if i >= 0 else len(self._history())
        self.panel = "history"
        self._refresh_panel()
        self.query_one("#tree").remove_class("hidden")
        self.query_one("#tree").focus()
        if self.current:
            self._render_header(self.current)

    def _refresh_panel(self) -> None:
        if self.panel == "history":
            self._populate_history()
            if self.current:
                self.query_one("#tree", MediaList).select_path(self.current)
        else:
            self._populate_tree(self.tree_dir or (self.current.parent if self.current else Path.cwd()), select=self.current)

    def action_filter(self) -> None:
        self.filter = FILTERS[(FILTERS.index(self.filter) + 1) % len(FILTERS)]
        self._refresh_panel()
        self.flash(f"showing {FILTER_LABEL[self.filter]}", "info")

    def on_media_list_highlighted(self, event: MediaList.Highlighted) -> None:
        row = event.row
        if self._preview_timer:
            self._preview_timer.stop()
            self._preview_timer = None
        if row.kind == "file" and row.path != self.current:
            self._preview_timer = self.set_timer(0.08, lambda: self._preview(row.path))

    def _preview(self, path: Path) -> None:
        self._preview_timer = None
        if self._open and path.exists() and path != self.current:
            self.show(path, refresh_tree=False)

    def on_media_list_selected(self, event: MediaList.Selected) -> None:
        row = event.row
        if row.kind == "group":
            self.collapsed ^= {row.project}
            self._populate_history()
            tree = self.query_one("#tree", MediaList)
            tree.set_rows(tree.rows, next((i for i, r in enumerate(tree.rows)
                                           if r.kind == "group" and r.project == row.project), 0))
        elif row.kind == "dir":
            self._populate_tree(row.path)
        else:
            self.show(row.path, refresh_tree=False)

    # ----- actions ------------------------------------------------------
    def _step(self, delta: int) -> None:
        i = self._find_live(self.idx + delta, delta, time.monotonic() + 0.15)
        if isinstance(i, tuple):  # a long stretch of deleted files: keep looking without holding up the pane
            self._step_far(i[0], delta, self.current)
        else:
            self._stepped(i, delta)

    def _find_live(self, i: int, delta: int, deadline: float = float("inf")) -> int | tuple | None:
        """Index of the nearest history file that still exists, None at the end, (index,) when out of time."""
        hist = self._history()
        seen: set[Path] = set()
        while 0 <= i < len(hist):
            if hist[i] != self.current and hist[i] not in seen:
                if hist[i].exists():
                    return i
                seen.add(hist[i])
                if time.monotonic() > deadline:
                    return (i + delta,)
            i += delta
        return None

    @work(thread=True, exclusive=True, group="step")
    def _step_far(self, i: int, delta: int, origin: Path | None) -> None:
        found = self._find_live(i, delta)
        if self.current == origin:
            self._deliver(self._stepped, found, delta)

    def _stepped(self, i: int | None, delta: int) -> None:
        if i is None:
            self.flash("end of history" if delta > 0 else "start of history", "info")
            return
        self.idx = i
        self.show(self._history()[i])

    def action_next(self) -> None:
        self._step(+1)

    def action_prev(self) -> None:
        self._step(-1)

    def action_compare(self) -> None:
        if not self.previous:
            self.flash("nothing to compare yet: show a second file first", "info")
            return
        if not self.previous.exists():
            self.flash(f"{self.previous.name} is gone", "warn")
            return
        self.show(self.previous)

    def action_reload(self) -> None:
        if self.current:
            self.show(self.current)

    def _launch(self, reveal: bool) -> None:
        if not self.current:
            return
        cmd = open_command(self.current, reveal=reveal)
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            self.flash(f"{'reveal' if reveal else 'open'} failed: {e}", "warn")
            return
        if reveal:
            self.flash(f"revealed in {_short(self.current.parent, 60)}")
        else:
            self.flash(f"opened {self.current.name}")

    def action_open(self) -> None:
        self._launch(reveal=False)

    def action_reveal(self) -> None:
        """Open the containing folder, selecting the file where the OS supports it."""
        self._launch(reveal=True)

    def _copy(self, text: str, label: str) -> None:
        self.copy_to_clipboard(text)  # OSC 52: works in Windows Terminal, WezTerm, kitty, iTerm2
        self._copy_native(text)
        self.flash(f"copied {label}: {text}")

    @work(thread=True, exclusive=True, group="copy")
    def _copy_native(self, text: str) -> None:
        for tool in (["clip.exe"], ["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
            if shutil.which(tool[0]):
                try:
                    subprocess.run(tool, input=text.encode(), timeout=3, check=False)
                except (OSError, subprocess.SubprocessError):
                    pass
                break

    def action_copy_path(self) -> None:
        if self.current:
            self._copy(str(self.current), "path")

    def action_copy_path_native(self) -> None:
        if not self.current:
            return
        text = str(self.current)
        if os.environ.get("WSL_DISTRO_NAME"):
            text = _wslpath(text) or text
        self._copy(text, "windows path" if os.environ.get("WSL_DISTRO_NAME") else "path")

    def action_toggle_tree(self) -> None:
        self.query_one("#tree").toggle_class("hidden")

    def action_fullscreen(self) -> None:
        self._fullscreen = not self._fullscreen
        for sel in ("#header", "#tree"):  # the key bar stays: it is the way back
            self.query_one(sel).set_class(self._fullscreen, "hidden")
        self._glass_changed()
        self._render_footer()

    def action_up_dir(self) -> None:
        if self.panel != "tree":
            return
        if self.tree_dir and self.tree_dir.parent != self.tree_dir:
            came_from = self.tree_dir
            self._populate_tree(self.tree_dir.parent, select=came_from)

    def action_help(self) -> None:
        if self._help:
            self.action_dismiss()
            return
        self._help = True
        self._stop_spinner()
        rows = "\n".join(f"[{CYAN}]{k:<11}[/][{DIM}]{v}[/]" for k, v in KEY_HELP)
        self._stage(None, f"[{BONE} bold]keys[/]\n\n{rows}\n\n[{FAINT}]? or esc to close[/]")

    def action_dismiss(self) -> None:
        if self._fullscreen:
            self.action_fullscreen()
        if self._help:
            self._help = False
            if self.current:
                self.show(self.current, refresh_tree=False)
            else:
                self._show_empty()

    # ----- playback -----------------------------------------------------
    def action_play(self) -> None:
        if not self.current or not self.current.exists():
            return
        k = state.kind(self.current)
        if k not in ("video", "audio"):
            self.flash("space plays video and audio", "info")
            return
        if self._player:
            self._stop_player()
            self.show(self.current, refresh_tree=False)
            return
        mpv = shutil.which("mpv")
        if mpv:
            self._play_with_mpv(mpv, self.current)
            return
        if k == "audio":
            self.flash("install mpv to play audio (vf doctor)", "warn")
            return
        if not shutil.which("ffmpeg"):
            self.flash("install mpv or ffmpeg to play video (vf doctor)", "warn")
            return
        self._start_spinner("extracting preview frames (install mpv for full playback)")
        self._prepare_frames(self.current)

    def _play_with_mpv(self, mpv: str, path: Path) -> None:
        """Hand the pane to mpv (real frame rate), return to the app when it quits."""
        vo = {"sixel": "sixel", "tgp": "kitty"}.get(self._effective_protocol(), "tct")
        conf = state.HOME / "mpv-input.conf"
        if not conf.exists():
            conf.write_text("ESC quit\nq quit\nSPACE cycle pause\n")
        base = [mpv, "--loop=inf", "--osd-level=0", "--input-terminal=yes", f"--input-conf={conf}"]
        if state.is_audio(path):
            cmd = [*base, "--vo=null", "--no-video", "--msg-level=all=error", "--term-osd=force",
                   "--term-status-msg=♪ ${time-pos} / ${duration}   esc to stop"]
        else:
            cmd = [*base, f"--vo={vo}", "--really-quiet", "--term-osd=no"]
        if not state.is_audio(path) and vo == "sixel":
            cols, rows = self.size.width, self.size.height
            try:
                from textual_image._terminal import get_cell_size
                cs = get_cell_size()
                cw, ch = int(cs.width), int(cs.height)
            except Exception:
                cw, ch = 10, 20
            cmd += ["--vo-sixel-config-clear=yes", "--vo-sixel-alt-screen=yes",
                    f"--vo-sixel-width={max(cols - 1, 20) * cw}", f"--vo-sixel-height={max(rows - 2, 10) * ch}",
                    # a palette per frame (the fixed one posterizes), each frame written in one go
                    "--vo-sixel-dither=none", "--vo-sixel-fixedpalette=no", "--vo-sixel-buffered=yes"]
        cmd.append(str(path))
        rc = 0
        try:
            with self.suspend():
                sys.stdout.write("\x1b[2J\x1b[H")  # clear the pane before mpv paints
                sys.stdout.flush()
                try:
                    rc = subprocess.run(cmd).returncode
                except OSError:
                    rc = -1
        except SuspendNotSupported:
            self.flash("this terminal can't hand the pane to mpv; o opens it in the default app", "warn")
            return
        self.action_reload()
        if rc not in (0, 4):  # 4 = quit by signal
            self.flash(f"mpv exited with an error ({rc}); try o to open it in the default app", "warn")

    def _effective_protocol(self) -> str:
        if self.protocol != "auto":
            return self.protocol
        name = self._ImageWidget.__name__.lower()
        for key in ("sixel", "tgp", "halfcell", "unicode"):
            if key in name:
                return key
        return "auto"

    @work(thread=True, exclusive=True, group="frames")
    def _prepare_frames(self, path: Path) -> None:
        frames = extract_frames(path, fps=10)
        if self.current == path:
            self._deliver(self._start_player, path, frames)

    def _start_player(self, path: Path, frames: list[Path]) -> None:
        if self.current != path:
            return
        self._stop_spinner()
        if not frames:
            self._show_error(path, "ffmpeg couldn't extract frames from this file")
            return
        self.frames, self.frame_i = frames, 0
        self._player = self.set_interval(1 / 10, self._tick)
        self._render_header(path)

    def _tick(self) -> None:
        if not self.frames:
            return
        self._stage(str(self.frames[self.frame_i]))
        self.frame_i = (self.frame_i + 1) % len(self.frames)

    def _stop_player(self) -> None:
        if self._player:
            self._player.stop()
            self._player = None
            self.frames = []
