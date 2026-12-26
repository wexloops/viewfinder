"""The glass backdrop, the virtual list, and the work that must stay off the UI thread."""
import time

import pytest
from PIL import Image
from rich.segment import Segment
from rich.style import Style
from textual.strip import Strip

from viewfinder import state, widgets
from viewfinder.app import DIM, FAINT, Viewfinder
from viewfinder.glass import BAR, CLEAR, PANEL, SELECT, Backdrop, idle_swatch, swatch

from .conftest import needs_ffmpeg
from .test_app import text, wait_for


def luminance(rgb):
    c = [v / 255 / 12.92 if v / 255 <= 0.03928 else ((v / 255 + 0.055) / 1.055) ** 2.4 for v in rgb]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def rgb(s):
    return tuple(int(s[i:i + 2], 16) for i in (1, 3, 5))


@pytest.mark.parametrize("color", ["white", "yellow", "#00ff00", "#ff2bd6", "#7DF9FF", "gray", "black"])
def test_text_stays_readable_on_any_image(color):
    b = Backdrop(swatch(Image.new("RGB", (300, 200), color)), 40, 20)
    for layer in (CLEAR, PANEL, BAR):
        for _, bg in b.runs(10, layer):
            assert contrast(rgb(DIM), bg) >= 4.5 and contrast(rgb(FAINT), bg) >= 4.5


def test_glaze_keeps_text_and_width_and_leaves_graphics_alone():
    b = Backdrop(idle_swatch(), 40, 10)
    black = Style(color="#ffffff", bgcolor="#000000")
    strip = Strip([Segment("héllo 日本語 wide", black), Segment("own", Style(bgcolor="#123456")), Segment("\x1b[3;4H", black)])
    out = b.glaze(strip, 3, 2, PANEL)
    assert "".join(s.text for s in out) == "".join(s.text for s in strip)
    assert any(s.style.bgcolor.triplet != (0, 0, 0) for s in out if "h" in s.text)
    assert [s.style.bgcolor.triplet.hex for s in out if s.text == "own"] == ["#123456"]
    assert list(out)[-1] == list(strip)[-1]


def test_glass_off_is_plain_black_but_selection_still_shows():
    b = Backdrop(None, 20, 5)
    plain = b.glaze(Strip([Segment("x" * 20, Style(bgcolor="#000000"))]), 0, 0, PANEL)
    assert {s.style.bgcolor.triplet for s in plain} == {(0, 0, 0)}
    picked = b.glaze(Strip([Segment("x" * 20, Style(bgcolor=SELECT))]), 0, 0, PANEL)
    assert all(sum(s.style.bgcolor.triplet) > 60 for s in picked)


async def test_backdrop_follows_the_image_and_g_and_fullscreen_turn_it_off(media):
    state.push([str(media["b"])])  # magenta
    app = Viewfinder(protocol="halfcell")
    async with app.run_test(size=(100, 36)) as pilot:
        await wait_for(pilot, lambda: app.current == media["b"] and not app._loading)
        r, g, b = app.backdrop.base(50, 20)
        assert app.backdrop.on and r > g and b > g
        await pilot.press("f")
        assert not app.backdrop.on
        await pilot.press("f")
        assert app.backdrop.on
        await pilot.press("g")
        assert not app.backdrop.on and not state.glass_enabled()
    again = Viewfinder(protocol="halfcell")
    async with again.run_test(size=(100, 36)):
        assert not again.backdrop.on  # remembered


async def test_big_history_opens_at_once_and_marks_missing(media, tmp_path):
    state.push([str(media["a"])])
    line = state.HISTORY.read_text()
    with state.HISTORY.open("a") as fh:
        for i in range(20000):
            fh.write(line.replace("a.png", f"gone{i}.png"))
    state.push([str(media["b"])])
    app = Viewfinder(protocol="halfcell")
    async with app.run_test(size=(100, 36)) as pilot:
        await wait_for(pilot, lambda: app.current == media["b"] and not app._loading)
        t = time.perf_counter()
        app.action_toggle_history()
        assert time.perf_counter() - t < 1.0
        tree = app.query_one("#tree")
        assert len(tree.rows) > 20000
        await wait_for(pilot, lambda: tree._exists.get(tree.rows[2].path) is False)
        assert len(tree._exists) < 100  # only rows on screen were looked at
        await pilot.pause(0.1)
        assert "missing" in tree.render_line(2).text
        await pilot.press("end")
        assert tree.index == len(tree.rows) - 1 and tree.scroll_y > 19000


async def test_list_keys_and_mouse(media):
    state.push([str(media["a"])], cwd="/w/projA")
    state.push([str(media["b"])], cwd="/w/projB")
    app = Viewfinder(protocol="halfcell")
    async with app.run_test(size=(100, 36)) as pilot:
        await wait_for(pilot, lambda: app.current == media["b"] and not app._loading)
        await pilot.press("h")
        tree = app.query_one("#tree")
        assert [r.kind for r in tree.rows] == ["group", "file", "group", "file"] and tree.index == 1
        await pilot.press("down", "down")
        await wait_for(pilot, lambda: app.current == media["a"])  # preview follows the highlight
        await pilot.press("up", "enter")
        assert [r.kind for r in tree.rows] == ["group", "file", "group"] and tree.index == 2
        await pilot.click("#tree", offset=(8, 2))
        await wait_for(pilot, lambda: app.current == media["b"])


async def test_a_new_file_in_the_open_folder_appears_in_the_list(media):
    state.push([str(media["a"])])
    app = Viewfinder(protocol="halfcell")
    async with app.run_test(size=(100, 36)) as pilot:
        tree = app.query_one("#tree")
        await wait_for(pilot, lambda: tree.current and tree.current.path == media["a"])
        new = media["dir"] / "fresh.png"
        new.write_bytes(media["a"].read_bytes())
        state.push([str(new)])
        await wait_for(pilot, lambda: tree.current and tree.current.path == new)


async def test_sixel_is_encoded_before_it_is_drawn(media, monkeypatch):
    """The UI thread should only ever print Sixel data that a worker made."""
    from textual_image.widget import sixel
    late = []
    real = sixel._ImageSixelImpl._image_to_sixels
    monkeypatch.setattr(sixel._ImageSixelImpl, "_image_to_sixels", lambda *a, **k: late.append(1) or real(*a, **k))
    widgets._encoded.clear()
    app = Viewfinder(protocol="sixel")
    async with app.run_test(size=(100, 36)) as pilot:
        for name in ("a", "b"):
            state.push([str(media[name])])
            await wait_for(pilot, lambda: app.current == media[name] and not app._loading)
            await pilot.pause(0.2)
        assert widgets._encoded and not late


def test_history_reads_only_what_was_added(media):
    state.push([str(media["a"])], scope="one")
    assert state.history("one") == [media["a"]] and state.history("two") == []
    state.push([str(media["b"])], scope="two")
    with state.HISTORY.open("a") as fh:
        fh.write("not json\n[]\n" + '{"path": "/half')  # a line another process is still writing
    assert state.history() == [media["a"], media["b"]]
    assert state.history("one") == [media["a"]] and state.history("two") == [media["b"]]
    with state.HISTORY.open("a") as fh:
        fh.write('.png"}\n')
    assert str(state.history()[-1]) == "/half.png"
    assert state.history_index(media["b"]) == 1 and state.history_index(media["b"], "one") == -1
    state.HISTORY.write_text("")  # cleared by the user
    assert state.history() == []


async def test_layout_from_top_to_bottom(media):
    state.push([str(media["a"])])
    app = Viewfinder(protocol="halfcell")
    async with app.run_test(size=(100, 36)) as pilot:
        await wait_for(pilot, lambda: app.current == media["a"] and not app._loading)
        await pilot.pause(0.1)
        spans = [app.query_one(q).region for q in ("#header", "#stage", "#tree", "#footer")]
        assert spans[0].y == 0 and spans[-1].bottom == 36
        assert all(a.bottom == b.y for a, b in zip(spans, spans[1:]))


async def test_no_glass_without_24_bit_color(media, monkeypatch):
    monkeypatch.setattr(Viewfinder, "_can_glass", False)
    app = Viewfinder(protocol="halfcell")
    async with app.run_test(size=(100, 36)) as pilot:
        assert not app.backdrop.on
        await pilot.press("g")
        assert not app.backdrop.on and "24-bit" in text(app, "#keys") and state.glass_enabled()


@needs_ffmpeg
async def test_waveform_has_no_box_around_it(media):
    state.push([str(media["tone"])])
    app = Viewfinder(protocol="halfcell")
    async with app.run_test(size=(100, 36)) as pilot:
        await wait_for(pilot, lambda: app.current == media["tone"] and not app._loading)
        viewer = app.query_one("#viewer")
        assert viewer.image.getpixel((0, 0)) == app.backdrop.base(0, 0) != (0, 0, 0)
        await pilot.press("f")
        await wait_for(pilot, lambda: not app._loading and viewer.image.getpixel((0, 0)) == (0, 0, 0))


def test_sixel_cache_follows_the_installed_library():
    """textual-image 0.14.4 added a required field to its cache record, which crashed the first image."""
    from collections import namedtuple
    from types import SimpleNamespace

    from textual_image.widget import sixel as base

    from viewfinder.widgets import _cache_record
    values = dict(image=1, content_crop=2, content_size=3, terminal_sizes=4, sixel_options=5, background=6,
                  sixel_data="x", background_matters=False)
    assert _cache_record(base, **values).sixel_data == "x"
    newer = SimpleNamespace(_CachedSixels=namedtuple("Newer", [*base._CachedSixels._fields, "unknown"]))
    assert _cache_record(newer, **values) is None
