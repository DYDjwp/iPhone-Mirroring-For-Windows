"""Keep the AirPlay pipeline running at full speed when the window is in the
background.

Windows 10/11 aggressively throttles processes whose windows are minimized,
occluded, or unfocused (EcoQoS / background power throttling): CPU cores are
parked and threads are moved to efficiency cores at a low clock. For a live
video decoder this is fatal — the per-frame colour conversion jumps from a few
milliseconds to ~90-160 ms (observed in the diagnostics logs), the decoder
input queue overflows, frames are dropped, and the picture freezes or shows
smeared inter-frame artifacts until the next keyframe.

This module opts processes and threads out of that throttling, keeps the
multimedia timer resolution high so Qt/thread timers still fire on time in the
background, and (optionally) raises process priority. Windows throttles each
process independently, so it must be applied to the GUI process, the spawned
decoder process, AND the native receiver child process.
"""
from __future__ import annotations

import os

# PROCESS_INFORMATION_CLASS
_PROCESS_POWER_THROTTLING = 4
# THREAD_INFORMATION_CLASS
_THREAD_POWER_THROTTLING = 3
# POWER_THROTTLING_STATE flags
_EXECUTION_SPEED = 0x1
_IGNORE_TIMER_RESOLUTION = 0x4
_POWER_THROTTLING_VERSION = 1
# Priority classes
_ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
_HIGH_PRIORITY_CLASS = 0x00000080
# OpenProcess access right needed for SetProcessInformation/SetPriorityClass
_PROCESS_SET_INFORMATION = 0x0200


def _win_api():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class PowerThrottlingState(ctypes.Structure):
        _fields_ = [
            ("Version", wintypes.ULONG),
            ("ControlMask", wintypes.ULONG),
            ("StateMask", wintypes.ULONG),
        ]

    return ctypes, wintypes, kernel32, PowerThrottlingState


def _disable_process_throttling(ctypes_mod, wintypes, kernel32, state_cls, handle) -> str:
    try:
        set_info = kernel32.SetProcessInformation
    except AttributeError:
        return "winperf: SetProcessInformation unavailable (old Windows)"
    set_info.argtypes = [
        wintypes.HANDLE,
        ctypes_mod.c_int,
        ctypes_mod.c_void_p,
        wintypes.DWORD,
    ]
    set_info.restype = wintypes.BOOL
    state = state_cls()
    state.Version = _POWER_THROTTLING_VERSION
    # ControlMask selects which policies we manage; StateMask=0 means
    # "turn them OFF" (never throttle, always honour timer resolution).
    state.ControlMask = _EXECUTION_SPEED | _IGNORE_TIMER_RESOLUTION
    state.StateMask = 0
    if set_info(handle, _PROCESS_POWER_THROTTLING, ctypes_mod.byref(state), ctypes_mod.sizeof(state)):
        return "winperf: power throttling disabled (EcoQoS opt-out)"
    return f"winperf: SetProcessInformation failed err={ctypes_mod.get_last_error()}"


def apply_high_performance_profile(*, above_normal_priority: bool = False) -> list[str]:
    """Opt the current process out of Windows background throttling.

    Returns human-readable notes describing what was applied so the caller can
    write them to its own diagnostics log. Safe to call on any OS and safe when
    individual APIs are unavailable (older Windows).
    """
    notes: list[str] = []
    if os.name != "nt":
        return ["winperf: non-Windows, skipped"]

    try:
        ctypes_mod, wintypes, kernel32, state_cls = _win_api()
    except OSError as exc:  # pragma: no cover
        return [f"winperf: cannot load kernel32: {exc}"]

    handle = kernel32.GetCurrentProcess()

    try:
        notes.append(
            _disable_process_throttling(ctypes_mod, wintypes, kernel32, state_cls, handle)
        )
    except Exception as exc:  # pragma: no cover - defensive
        notes.append(f"winperf: power throttling opt-out error: {exc}")

    # Raise multimedia timer resolution to 1 ms so background timers stay
    # accurate. Windows resets this automatically on process exit.
    try:
        winmm = ctypes_mod.WinDLL("winmm", use_last_error=True)
        if winmm.timeBeginPeriod(1) == 0:
            notes.append("winperf: timer resolution set to 1ms")
    except Exception as exc:  # pragma: no cover - defensive
        notes.append(f"winperf: timeBeginPeriod error: {exc}")

    if above_normal_priority:
        try:
            kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.SetPriorityClass.restype = wintypes.BOOL
            if kernel32.SetPriorityClass(handle, _ABOVE_NORMAL_PRIORITY_CLASS):
                notes.append("winperf: priority set to ABOVE_NORMAL")
        except Exception as exc:  # pragma: no cover - defensive
            notes.append(f"winperf: SetPriorityClass error: {exc}")

    return notes


def boost_current_thread() -> list[str]:
    """Opt the calling thread out of power throttling (EcoQoS).

    Process-level opt-out should cover this, but Windows 11 also tracks QoS per
    thread; being explicit costs nothing and closes that gap for the thread
    that does all the decode/convert work.
    """
    if os.name != "nt":
        return ["winperf: non-Windows, skipped"]
    try:
        ctypes_mod, wintypes, kernel32, state_cls = _win_api()
        set_info = kernel32.SetThreadInformation
    except OSError as exc:  # pragma: no cover
        return [f"winperf: cannot load kernel32: {exc}"]
    except AttributeError:
        return ["winperf: SetThreadInformation unavailable (old Windows)"]
    try:
        set_info.argtypes = [
            wintypes.HANDLE,
            ctypes_mod.c_int,
            ctypes_mod.c_void_p,
            wintypes.DWORD,
        ]
        set_info.restype = wintypes.BOOL
        state = state_cls()
        state.Version = _POWER_THROTTLING_VERSION
        state.ControlMask = _EXECUTION_SPEED
        state.StateMask = 0
        if set_info(
            kernel32.GetCurrentThread(),
            _THREAD_POWER_THROTTLING,
            ctypes_mod.byref(state),
            ctypes_mod.sizeof(state),
        ):
            return ["winperf: thread power throttling disabled"]
        return [f"winperf: SetThreadInformation failed err={ctypes_mod.get_last_error()}"]
    except Exception as exc:  # pragma: no cover - defensive
        return [f"winperf: thread opt-out error: {exc}"]


def apply_to_pid(pid: int, *, above_normal_priority: bool = True) -> list[str]:
    """Opt another process (e.g. the native receiver child) out of throttling.

    Requires PROCESS_SET_INFORMATION access, which a parent has for its own
    children. Returns notes for the caller's log; never raises.
    """
    notes: list[str] = []
    if os.name != "nt":
        return ["winperf: non-Windows, skipped"]
    try:
        ctypes_mod, wintypes, kernel32, state_cls = _win_api()
    except OSError as exc:  # pragma: no cover
        return [f"winperf: cannot load kernel32: {exc}"]

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(_PROCESS_SET_INFORMATION, False, int(pid))
    if not handle:
        return [
            f"winperf: OpenProcess({pid}) failed err={ctypes_mod.get_last_error()}"
        ]
    try:
        try:
            notes.append(
                _disable_process_throttling(
                    ctypes_mod, wintypes, kernel32, state_cls, handle
                )
                + f" pid={pid}"
            )
        except Exception as exc:  # pragma: no cover - defensive
            notes.append(f"winperf: pid={pid} throttling opt-out error: {exc}")
        if above_normal_priority:
            try:
                kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                kernel32.SetPriorityClass.restype = wintypes.BOOL
                if kernel32.SetPriorityClass(handle, _ABOVE_NORMAL_PRIORITY_CLASS):
                    notes.append(f"winperf: pid={pid} priority set to ABOVE_NORMAL")
                else:
                    notes.append(
                        f"winperf: pid={pid} SetPriorityClass failed err={ctypes_mod.get_last_error()}"
                    )
            except Exception as exc:  # pragma: no cover - defensive
                notes.append(f"winperf: pid={pid} SetPriorityClass error: {exc}")
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:
            pass
    return notes
