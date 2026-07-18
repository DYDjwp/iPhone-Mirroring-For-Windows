"""Crash-safe diagnostics for the UxPlay Python host.

The normal Qt log window is not sufficient for diagnosing a GUI freeze: once the
main event loop stalls, it cannot repaint or append text.  This module therefore
writes directly to a session log on disk and arms Python's faulthandler watchdog.
"""
from __future__ import annotations

from datetime import datetime
import faulthandler
import os
from pathlib import Path
import platform
import sys
import threading
import time
import traceback
from typing import TextIO

_LOCK = threading.Lock()
_LOG_FILE: TextIO | None = None
_STACK_FILE: TextIO | None = None
_LOG_PATH: Path | None = None
_STACK_PATH: Path | None = None
_START = time.monotonic()


def init_diagnostics(base_dir: Path | None = None) -> tuple[Path, Path]:
    global _LOG_FILE, _STACK_FILE, _LOG_PATH, _STACK_PATH
    if _LOG_FILE is not None and _LOG_PATH is not None and _STACK_PATH is not None:
        return _LOG_PATH, _STACK_PATH

    root = (base_dir or Path(__file__).resolve().parent) / "diagnostics"
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    pid = os.getpid()
    _LOG_PATH = root / f"uxplay_host_{stamp}_{pid}.log"
    _STACK_PATH = root / f"uxplay_stacks_{stamp}_{pid}.log"
    _LOG_FILE = _LOG_PATH.open("a", encoding="utf-8", buffering=1)
    _STACK_FILE = _STACK_PATH.open("a", encoding="utf-8", buffering=1)
    faulthandler.enable(file=_STACK_FILE, all_threads=True)

    trace("diagnostics", f"session start; pid={pid}")
    trace("diagnostics", f"python={sys.version.replace(chr(10), ' ')}")
    trace("diagnostics", f"executable={sys.executable}")
    trace("diagnostics", f"platform={platform.platform()}")
    trace("diagnostics", f"cwd={Path.cwd()}")
    trace("diagnostics", f"PATH={os.environ.get('PATH', '')}")
    return _LOG_PATH, _STACK_PATH


def log_path() -> Path:
    if _LOG_PATH is None:
        init_diagnostics()
    assert _LOG_PATH is not None
    return _LOG_PATH


def stack_path() -> Path:
    if _STACK_PATH is None:
        init_diagnostics()
    assert _STACK_PATH is not None
    return _STACK_PATH


def trace(component: str, message: str) -> None:
    """Write one timestamped line and flush immediately."""
    if _LOG_FILE is None:
        init_diagnostics()
    assert _LOG_FILE is not None
    elapsed = time.monotonic() - _START
    thread = threading.current_thread()
    line = (
        f"{datetime.now().isoformat(timespec='milliseconds')} "
        f"+{elapsed:9.3f}s pid={os.getpid()} "
        f"thread={thread.name}/{thread.ident} [{component}] {message}\n"
    )
    with _LOCK:
        try:
            _LOG_FILE.write(line)
            _LOG_FILE.flush()
        except Exception:
            pass


def trace_exception(component: str, exc: BaseException) -> None:
    trace(component, f"EXCEPTION {type(exc).__name__}: {exc}")
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for line in text.rstrip().splitlines():
        trace(component, line)


def arm_gui_watchdog(timeout: float = 5.0) -> None:
    """Re-arm a one-shot all-thread stack dump.

    The GUI thread calls this every second. If the Qt event loop stops running,
    this call stops being renewed and faulthandler writes all Python stacks after
    ``timeout`` seconds, even when the regular UI can no longer update.
    """
    if _STACK_FILE is None:
        init_diagnostics()
    assert _STACK_FILE is not None
    try:
        faulthandler.cancel_dump_traceback_later()
        faulthandler.dump_traceback_later(timeout, repeat=False, file=_STACK_FILE)
    except Exception as exc:
        trace("watchdog", f"failed to arm faulthandler: {exc}")


def append_external(log_file: str, component: str, message: str) -> None:
    """Minimal logger safe to call from a spawned decoder process."""
    elapsed = time.monotonic()
    line = (
        f"{datetime.now().isoformat(timespec='milliseconds')} monotonic={elapsed:.6f} "
        f"pid={os.getpid()} thread={threading.current_thread().name}/{threading.get_ident()} "
        f"[{component}] {message}\n"
    )
    try:
        with open(log_file, "a", encoding="utf-8", buffering=1) as fp:
            fp.write(line)
            fp.flush()
    except Exception:
        pass


def shutdown_diagnostics() -> None:
    global _LOG_FILE, _STACK_FILE
    try:
        faulthandler.cancel_dump_traceback_later()
    except Exception:
        pass
    try:
        faulthandler.disable()
    except Exception:
        pass
    trace("diagnostics", "session end")
    with _LOCK:
        for fp in (_LOG_FILE, _STACK_FILE):
            if fp is not None:
                try:
                    fp.flush()
                    fp.close()
                except Exception:
                    pass
        _LOG_FILE = None
        _STACK_FILE = None
    # The stack file only receives data when faulthandler actually dumps (a hang
    # or crash). On a clean run it stays empty, so remove it to avoid leaving
    # blank log files behind.
    _remove_if_empty(_STACK_PATH)


def _remove_if_empty(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
    except Exception:
        pass
