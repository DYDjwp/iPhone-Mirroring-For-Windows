"""Windows Raw Input mouse capture used by the AirPlay canvas."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import struct
import time
from collections.abc import Callable

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication, QWidget

from .diagnostics import trace, trace_exception

WM_INPUT = 0x00FF
RID_INPUT = 0x10000003
RIM_TYPEMOUSE = 0
RIDEV_INPUTSINK = 0x00000100
RIDEV_REMOVE = 0x00000001

MOUSE_MOVE_ABSOLUTE = 0x0001
RI_MOUSE_LEFT_BUTTON_DOWN = 0x0001
RI_MOUSE_LEFT_BUTTON_UP = 0x0002
RI_MOUSE_RIGHT_BUTTON_DOWN = 0x0004
RI_MOUSE_RIGHT_BUTTON_UP = 0x0008
RI_MOUSE_MIDDLE_BUTTON_DOWN = 0x0010
RI_MOUSE_MIDDLE_BUTTON_UP = 0x0020
RI_MOUSE_WHEEL = 0x0400
RI_MOUSE_HWHEEL = 0x0800
WHEEL_DELTA = 120


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD),
        ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE),
        ("wParam", wintypes.WPARAM),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Structure):
    _fields_ = [
        ("usButtonFlags", wintypes.USHORT),
        ("usButtonData", wintypes.USHORT),
    ]


class _RAWMOUSE_BUTTON_UNION(ctypes.Union):
    _anonymous_ = ("buttons",)
    _fields_ = [
        ("ulButtons", wintypes.ULONG),
        ("buttons", _RAWMOUSE_BUTTONS),
    ]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("button_union",)
    _fields_ = [
        ("usFlags", wintypes.USHORT),
        ("button_union", _RAWMOUSE_BUTTON_UNION),
        ("ulRawButtons", wintypes.ULONG),
        ("lLastX", wintypes.LONG),
        ("lLastY", wintypes.LONG),
        ("ulExtraInformation", wintypes.ULONG),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
        ("lPrivate", wintypes.DWORD),
    ]


def _signed_short(value: int) -> int:
    return ctypes.c_short(value).value


class RawMouseSignals(QObject):
    delta = Signal(int, int)
    button = Signal(int, bool)
    wheel = Signal(int, bool)


class RawMouseNativeFilter(QAbstractNativeEventFilter):
    """Receive raw relative mouse movement even while the cursor is clipped."""

    def __init__(self) -> None:
        super().__init__()
        self.signals = RawMouseSignals()
        self.enabled = False
        self._registered_hwnd = 0
        self._ignore_buttons_until = 0.0
        self._user32 = ctypes.windll.user32 if os.name == "nt" else None
        if self._user32 is not None:
            self._user32.RegisterRawInputDevices.argtypes = [
                ctypes.POINTER(RAWINPUTDEVICE),
                wintypes.UINT,
                wintypes.UINT,
            ]
            self._user32.RegisterRawInputDevices.restype = wintypes.BOOL
            self._user32.GetRawInputData.argtypes = [
                wintypes.HANDLE,
                wintypes.UINT,
                wintypes.LPVOID,
                ctypes.POINTER(wintypes.UINT),
                wintypes.UINT,
            ]
            self._user32.GetRawInputData.restype = wintypes.UINT

    def register(self, widget: QWidget) -> bool:
        if self._user32 is None:
            return False

        # Always target the current top-level native window. The viewport HWND
        # may be destroyed/recreated when Qt reparents it into a splitter.
        top_level = widget.window()
        hwnd = int(top_level.winId())
        if not hwnd:
            return False

        if self._registered_hwnd and self._registered_hwnd != hwnd:
            self.unregister()

        device = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)
        ok = bool(
            self._user32.RegisterRawInputDevices(
                ctypes.byref(device), 1, ctypes.sizeof(RAWINPUTDEVICE)
            )
        )
        if ok:
            self._registered_hwnd = hwnd
            trace("input-capture", f"Raw Input registered hwnd={hwnd}")
        else:
            error_code = ctypes.get_last_error()
            trace(
                "input-capture",
                f"Raw Input registration failed hwnd={hwnd} error={error_code}",
            )
        return ok

    def unregister(self) -> None:
        if self._user32 is None or not self._registered_hwnd:
            return
        device = RAWINPUTDEVICE(0x01, 0x02, RIDEV_REMOVE, None)
        self._user32.RegisterRawInputDevices(
            ctypes.byref(device), 1, ctypes.sizeof(RAWINPUTDEVICE)
        )
        self._registered_hwnd = 0

    def suppress_initial_click(self, seconds: float = 0.20) -> None:
        self._ignore_buttons_until = time.monotonic() + max(0.0, float(seconds))

    def nativeEventFilter(self, event_type, message):  # type: ignore[override]
        if not self.enabled or self._user32 is None:
            return False, 0
        try:
            msg = MSG.from_address(int(message))
        except (TypeError, ValueError):
            return False, 0
        if msg.message != WM_INPUT:
            return False, 0

        size = wintypes.UINT(0)
        header_size = ctypes.sizeof(RAWINPUTHEADER)
        if self._user32.GetRawInputData(
            msg.lParam, RID_INPUT, None, ctypes.byref(size), header_size
        ) == 0xFFFFFFFF:
            return False, 0
        if size.value <= 0:
            return False, 0

        buffer = ctypes.create_string_buffer(size.value)
        copied = self._user32.GetRawInputData(
            msg.lParam,
            RID_INPUT,
            buffer,
            ctypes.byref(size),
            header_size,
        )
        if copied == 0xFFFFFFFF or copied < header_size:
            return False, 0

        # RAWINPUT is variable-sized. A 64-bit mouse packet is normally only
        # RAWINPUTHEADER (24 bytes) + RAWMOUSE (24 bytes) = 48 bytes. Parse the
        # mouse payload by its documented byte layout instead of relying on
        # ctypes union alignment, which can differ across Python builds.
        packet_size = min(int(copied), int(size.value), len(buffer.raw))
        if packet_size < header_size + 24:
            return False, 0

        packet = buffer.raw[:packet_size]
        raw_type, declared_size = struct.unpack_from("<II", packet, 0)
        if raw_type != RIM_TYPEMOUSE:
            return False, 0
        if declared_size and declared_size < header_size + 24:
            return False, 0

        # RAWMOUSE layout (24 bytes):
        # USHORT flags; 2-byte alignment; ULONG buttons; ULONG rawButtons;
        # LONG dx; LONG dy; ULONG extraInfo.
        (
            mouse_flags,
            packed_buttons,
            _raw_buttons,
            mouse_dx,
            mouse_dy,
            _extra_info,
        ) = struct.unpack_from("<H2xIIiiI", packet, header_size)
        button_flags = packed_buttons & 0xFFFF
        button_data = (packed_buttons >> 16) & 0xFFFF

        if not (mouse_flags & MOUSE_MOVE_ABSOLUTE):
            dx = int(mouse_dx)
            dy = int(mouse_dy)
            if dx or dy:
                self.signals.delta.emit(dx, dy)

        flags = int(button_flags)
        suppress_buttons = time.monotonic() < self._ignore_buttons_until
        if not suppress_buttons:
            for flag, mask, down in (
                (RI_MOUSE_LEFT_BUTTON_DOWN, 1, True),
                (RI_MOUSE_LEFT_BUTTON_UP, 1, False),
                (RI_MOUSE_RIGHT_BUTTON_DOWN, 2, True),
                (RI_MOUSE_RIGHT_BUTTON_UP, 2, False),
                (RI_MOUSE_MIDDLE_BUTTON_DOWN, 4, True),
                (RI_MOUSE_MIDDLE_BUTTON_UP, 4, False),
            ):
                if flags & flag:
                    self.signals.button.emit(mask, down)

        if flags & RI_MOUSE_WHEEL:
            ticks = int(round(_signed_short(int(button_data)) / WHEEL_DELTA))
            if ticks:
                self.signals.wheel.emit(ticks, False)
        if flags & RI_MOUSE_HWHEEL:
            ticks = int(round(_signed_short(int(button_data)) / WHEEL_DELTA))
            if ticks:
                self.signals.wheel.emit(ticks, True)
        return False, 0


class MouseCaptureController(QObject):
    """Capture game-style relative mouse input with Windows Raw Input.

    Raw Input reports physical mouse deltas independently of the Windows cursor
    position, so the cursor does not need to be recentered every few milliseconds.
    Capture therefore hides/grabs the cursor and moves it once to the centre of
    the phone image using Qt's DPI-aware coordinate conversion.
    """

    captured_changed = Signal(bool)
    delta = Signal(int, int)
    button = Signal(int, bool)
    wheel = Signal(int, bool)

    def __init__(
        self,
        target: QWidget,
        parent: QObject | None = None,
        *,
        capture_rect_provider: Callable[[], QRect] | None = None,
        on_delta: Callable[[int, int], None] | None = None,
        on_button: Callable[[int, bool], None] | None = None,
        on_wheel: Callable[[int, bool], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.target = target
        self.target.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._capture_rect_provider = capture_rect_provider
        self._on_delta_callback = on_delta
        self._on_button_callback = on_button
        self._on_wheel_callback = on_wheel
        self.captured = False
        self._restore_position = QPoint()
        self._capture_center = QPoint()
        self._capture_rect = QRect()
        self._filter = RawMouseNativeFilter()
        self._raw_delta_count = 0

        # Native-event delivery itself is already verified on the GUI thread.
        # Use explicit controller handlers, then call the UI callbacks directly.
        # This avoids a second high-frequency Signal -> Signal -> slot chain.
        self._filter.signals.delta.connect(self._on_raw_delta)
        self._filter.signals.button.connect(self._on_raw_button)
        self._filter.signals.wheel.connect(self._on_raw_wheel)

        app = QApplication.instance()
        if app is not None:
            app.installNativeEventFilter(self._filter)

        self._registered = False
        self._override_cursor_active = False
        self._mouse_grabbed = False

        # QWidget.grabMouse() routes Qt mouse events to the target widget, but on
        # Windows it does not reliably confine the physical pointer. Keep the
        # hidden pointer centred with Qt coordinates; Raw Input remains the sole
        # source of movement, so recentering cannot create duplicate deltas.
        self._cursor_guard = QTimer(self)
        self._cursor_guard.setTimerType(Qt.TimerType.PreciseTimer)
        self._cursor_guard.setInterval(8)
        self._cursor_guard.timeout.connect(self._keep_cursor_centered)

    def _current_capture_rect(self) -> QRect:
        if self._capture_rect_provider is not None:
            try:
                supplied = QRect(self._capture_rect_provider())
            except Exception as exc:
                trace_exception("input-capture", exc)
            else:
                if supplied.isValid() and not supplied.isEmpty():
                    return supplied.normalized()

        top_left = self.target.mapToGlobal(self.target.rect().topLeft())
        return QRect(top_left, self.target.size()).normalized()

    def _move_cursor_to_capture_center(self) -> None:
        if os.name != "nt" or self._capture_center.isNull():
            return
        # QCursor.setPos() accepts Qt global coordinates and performs the DPI
        # conversion itself. Calling Win32 SetCursorPos() with these logical
        # coordinates caused a 125% scaling mismatch on the user's display.
        QCursor.setPos(QPoint(self._capture_center))

    def _keep_cursor_centered(self) -> None:
        if not self.captured or self._capture_center.isNull():
            return
        if QCursor.pos() != self._capture_center:
            self._move_cursor_to_capture_center()

    def _dispatch_delta(self, dx: int, dy: int) -> None:
        if self._on_delta_callback is not None:
            self._on_delta_callback(int(dx), int(dy))
        else:
            self.delta.emit(int(dx), int(dy))

    def _dispatch_button(self, mask: int, down: bool) -> None:
        if self._on_button_callback is not None:
            self._on_button_callback(int(mask), bool(down))
        else:
            self.button.emit(int(mask), bool(down))

    def _dispatch_wheel(self, ticks: int, horizontal: bool) -> None:
        if self._on_wheel_callback is not None:
            self._on_wheel_callback(int(ticks), bool(horizontal))
        else:
            self.wheel.emit(int(ticks), bool(horizontal))

    def _on_raw_delta(self, dx: int, dy: int) -> None:
        if not self.captured:
            return
        # Recenter immediately for game-style pointer lock. The physical cursor
        # cannot drift onto the sidebar or outside the application while the
        # relative dx/dy still comes from WM_INPUT.
        self._move_cursor_to_capture_center()
        self._raw_delta_count += 1
        if self._raw_delta_count <= 5 or self._raw_delta_count % 250 == 0:
            trace(
                "input-capture",
                f"raw delta#{self._raw_delta_count} dx={int(dx)} dy={int(dy)}",
            )
        self._dispatch_delta(int(dx), int(dy))

    def _on_raw_button(self, mask: int, down: bool) -> None:
        if self.captured:
            self._dispatch_button(mask, down)

    def _on_raw_wheel(self, ticks: int, horizontal: bool) -> None:
        if self.captured:
            self._dispatch_wheel(ticks, horizontal)

    def capture(self) -> bool:
        if self.captured:
            return True
        if os.name != "nt":
            return False

        # Re-register at capture time so the fully constructed top-level HWND is
        # used. Unlike the previous fallback, capture requires Raw Input because
        # it is the game-style relative-input source and does not need polling.
        self._registered = self._filter.register(self.target)
        if not self._registered:
            trace("input-capture", "capture refused: Raw Input registration failed")
            return False

        capture_rect = self._current_capture_rect()
        if capture_rect.isEmpty():
            trace("input-capture", "capture rect is empty")
            return False

        self._restore_position = QCursor.pos()
        self._capture_rect = capture_rect
        self._capture_center = capture_rect.center()
        self.captured = True
        self._filter.enabled = True
        self._filter.suppress_initial_click()
        self._raw_delta_count = 0

        blank = QCursor(Qt.CursorShape.BlankCursor)
        self.target.setCursor(blank)
        self.target.window().setCursor(blank)
        QApplication.setOverrideCursor(blank)
        self._override_cursor_active = True

        self.target.setFocus(Qt.FocusReason.MouseFocusReason)
        self._move_cursor_to_capture_center()

        # Route ordinary Qt mouse events to the phone viewport so moving the
        # hidden system cursor cannot light up sidebar buttons such as Screenshot.
        try:
            self.target.grabMouse(blank)
            self._mouse_grabbed = True
        except Exception as exc:
            trace_exception("input-capture", exc)
            self._mouse_grabbed = False

        self._cursor_guard.start()
        self._keep_cursor_centered()

        trace(
            "input-capture",
            "capture started "
            f"rect={self._capture_rect.x()},{self._capture_rect.y()},"
            f"{self._capture_rect.width()}x{self._capture_rect.height()} "
            f"center={self._capture_center.x()},{self._capture_center.y()} "
            f"cursor={QCursor.pos().x()},{QCursor.pos().y()} "
            f"grabbed={self._mouse_grabbed}",
        )
        self.captured_changed.emit(True)
        return True

    def reclip(self) -> None:
        """Refresh the phone centre after layout/rotation changes.

        No Win32 ClipCursor call is used. Raw Input is already relative, and
        avoiding native physical-coordinate clipping prevents DPI mismatches.
        """
        if not self.captured:
            return
        rect = self._current_capture_rect()
        if rect.isEmpty():
            return
        if rect != self._capture_rect:
            self._capture_rect = rect
            self._capture_center = rect.center()
            self._move_cursor_to_capture_center()
            trace(
                "input-capture",
                "capture geometry updated "
                f"rect={rect.x()},{rect.y()},{rect.width()}x{rect.height()} "
                f"center={self._capture_center.x()},{self._capture_center.y()}",
            )

    def release(self, *, restore_position: bool = True) -> None:
        if not self.captured:
            return
        self.captured = False
        self._filter.enabled = False
        self._cursor_guard.stop()

        if self._mouse_grabbed:
            try:
                self.target.releaseMouse()
            except Exception:
                pass
            self._mouse_grabbed = False

        if self._override_cursor_active:
            try:
                QApplication.restoreOverrideCursor()
            except Exception:
                pass
            self._override_cursor_active = False
        self.target.unsetCursor()
        self.target.window().unsetCursor()
        if restore_position and not self._restore_position.isNull():
            QCursor.setPos(self._restore_position)
        trace(
            "input-capture",
            f"capture released raw={self._raw_delta_count}",
        )
        self.captured_changed.emit(False)

    def close(self) -> None:
        self.release(restore_position=False)
        self._filter.unregister()
        app = QApplication.instance()
        if app is not None:
            app.removeNativeEventFilter(self._filter)