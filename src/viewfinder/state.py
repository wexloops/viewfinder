"""Shared on-disk state: the queue file the pane watches, history, cache."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

HOME = Path(os.environ.get("VIEWFINDER_HOME", str(Path.home() / ".viewfinder")))
QUEUE = HOME / "queue"
HISTORY = HOME / "history.jsonl"
CACHE = HOME / "cache"
PIDFILE = HOME / "pane.pid"
PANES = HOME / "panes"  # one folder per scoped pane: panes/<scope>/{queue,pid}

# What identifies "this instance" of an agent: the terminal pane it runs in. Hooks and shells inherit these.
# Multiplexers first, so tmux inside Windows Terminal scopes to the tmux pane.
SCOPE_ENV = ("VIEWFINDER_SCOPE", "TMUX_PANE", "WEZTERM_PANE", "KITTY_WINDOW_ID", "WT_SESSION")

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mxf"}
AUDIO_EXT = {".wav", ".mp3", ".aif", ".aiff", ".flac", ".ogg", ".m4a", ".opus"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT | AUDIO_EXT

_WIN_PATH = re.compile(r"^[A-Za-z]:[\\/]")


def ensure_dirs() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    HISTORY.touch(exist_ok=True)


def current_scope() -> str:
    """The terminal this process runs in, safe as a folder name. '' when it can't be identified."""
    for var in SCOPE_ENV:
        if os.environ.get(var):
            return re.sub(r"[^A-Za-z0-9_-]", "_", os.environ[var])[:64]
    return ""


def pane_dir(scope: str) -> Path:
    return PANES / scope


def queue_path(scope: str = "") -> Path:
    return pane_dir(scope) / "queue" if scope else QUEUE


def pidfile(scope: str = "") -> Path:
    return pane_dir(scope) / "pid" if scope else PIDFILE


def claim_pane(scope: str = "") -> None:
    """Register the running pane. A scoped pane's folder is what tells push() to deliver to it."""
    ensure_dirs()
    if scope:
        pane_dir(scope).mkdir(parents=True, exist_ok=True)
    pidfile(scope).write_text(str(os.getpid()))


def release_pane(scope: str = "") -> None:
    """Undo claim_pane, unless another process has since claimed this scope."""
    try:
        if pidfile(scope).read_text().strip() != str(os.getpid()):
            return
        pidfile(scope).unlink()
        if scope:
            shutil.rmtree(pane_dir(scope), ignore_errors=True)
    except OSError:
        pass


def pane_alive(scope: str = "") -> bool:
    try:
        os.kill(int(pidfile(scope).read_text().strip()), 0)
        return True
    except PermissionError:
        return True  # the process exists, it just isn't ours
    except (OSError, ValueError):
        return False


def prune_panes() -> None:
    """Closing a terminal kills its pane without cleanup; clear what those left behind."""
    try:
        scopes = [d.name for d in PANES.iterdir() if d.is_dir()]
    except OSError:
        return
    for scope in scopes:
        if pidfile(scope).exists() and not pane_alive(scope):
            shutil.rmtree(pane_dir(scope), ignore_errors=True)


def is_image(p: Path) -> bool:
    return p.suffix.lower() in IMAGE_EXT


def is_video(p: Path) -> bool:
    return p.suffix.lower() in VIDEO_EXT


def is_audio(p: Path) -> bool:
    return p.suffix.lower() in AUDIO_EXT


def is_media(p: Path) -> bool:
    return p.suffix.lower() in MEDIA_EXT


def kind(p: Path) -> str:
    """'image', 'video', 'audio', or '' for anything else."""
    return "image" if is_image(p) else "video" if is_video(p) else "audio" if is_audio(p) else ""


def normalize(raw: str, base: str | None = None) -> Path:
    """Resolve a user/agent supplied path. Windows paths are converted under WSL.
    Relative paths resolve against BASE (the agent's cwd) when given."""
    s = raw.strip()
    if _WIN_PATH.match(s) and shutil.which("wslpath"):
        try:
            s = subprocess.run(["wslpath", "-u", s], capture_output=True, text=True, check=True).stdout.strip()
        except subprocess.CalledProcessError:
            pass
    p = Path(s).expanduser()
    if base and not p.is_absolute():
        p = Path(base) / p
    return p.resolve()


@dataclass
class Entry:
    path: Path
    ts: float
    project: str
    cwd: str
    session: str
    agent: str
    scope: str = ""

    @property
    def session_tag(self) -> str:
        return self.session[:6] if self.session else ""


def _write_queue(target: Path, p: Path) -> None:
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")  # per process: parallel agents push at once
    try:
        tmp.write_text(f"{p}\n")
        os.replace(tmp, target)
    except FileNotFoundError:
        pass  # a scoped pane quit between the check and the write


def push(paths: list[str], *, cwd: str | None = None, session: str = "", agent: str = "cli",
         scope: str | None = None) -> list[Path]:
    """Queue files for the pane. Last one wins on screen; all land in history, tagged.
    Goes to the pane of SCOPE (default: this terminal) and to the unscoped pane, which sees everything."""
    ensure_dirs()
    cwd = cwd or os.getcwd()
    scope = current_scope() if scope is None else scope
    project = Path(cwd).name or cwd
    accepted: list[Path] = []
    for raw in paths:
        p = normalize(raw, cwd)
        if not p.exists() or not is_media(p):
            continue
        accepted.append(p)
        rec = {"path": str(p), "ts": time.time(), "project": project, "cwd": cwd, "session": session, "agent": agent, "scope": scope}
        with HISTORY.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
        _write_queue(QUEUE, p)
        if scope and pane_dir(scope).is_dir():
            _write_queue(queue_path(scope), p)
    return accepted


def signature(scope: str = "") -> tuple[int, int, int] | None:
    try:
        st = queue_path(scope).stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def read_queue(scope: str = "") -> Path | None:
    try:
        s = queue_path(scope).read_text().strip()
    except FileNotFoundError:
        return None
    return Path(s) if s else None


def history_entries(scope: str = "") -> list[Entry]:
    """Everything pushed, oldest first. With SCOPE, only what came from that terminal."""
    ensure_dirs()
    out: list[Entry] = []
    for line in HISTORY.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            if scope and d.get("scope") != scope:
                continue
            out.append(Entry(Path(d["path"]), float(d.get("ts", 0)), d.get("project", ""), d.get("cwd", ""),
                             d.get("session", ""), d.get("agent", ""), d.get("scope", "")))
        except (ValueError, KeyError):
            continue
    return out


def history(scope: str = "") -> list[Path]:
    return [e.path for e in history_entries(scope)]
