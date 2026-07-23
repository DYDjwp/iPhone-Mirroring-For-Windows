"""PySide6 desktop UI for the IMFW AirPlay mirroring host."""
from __future__ import annotations

from collections import deque
from datetime import datetime
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QCursor,
    QDesktopServices,
    QImage,
    QKeySequence,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from .ble_backend_service import BleBackendService
from .config_store import ConfigStore
from .diagnostics import arm_gui_watchdog, log_path, trace, trace_exception
from .input_capture import MouseCaptureController
from .song_database import SongDatabase
from .song_status_service import SongStatusService
from .song_status_window import SongStatusWindow
from .protocol import LatencyMode, VideoFormat
from .winperf import apply_high_performance_profile
from .receiver_host import (
    PIPELINE_FULL,
    RawFrame,
    ReceiverHost,
    ReceiverOptions,
)

_WIDGET_SIZE_MAX = 16777215

WAITING_TEXT = "Waiting for AirPlay mirror…"

_MOUSE_SEND_INTERVAL_MS = 8
_MAX_PENDING_MOUSE = 384.0

APP_VERSION = "1.0.0 imfw-dev"
_UI_BUILD_TAG = APP_VERSION


_HOTKEY_ACTIONS: tuple[tuple[str, str], ...] = (
    ("screenshot", "Screenshot"),
    ("zoom_in", "Zoom In"),
    ("zoom_out", "Zoom Out"),
    ("mute", "Mute"),
    ("volume_down", "Volume Down"),
    ("volume_up", "Volume Up"),
    ("previous_track", "Previous Track"),
    ("skip_backward", "Rewind"),
    ("toggle_play_pause", "Play / Pause"),
    ("skip_forward", "Fast Forward"),
    ("next_track", "Next Track"),
    ("toggle_song_status", "Toggle Song Status"),
)

# Default local shortcuts. F9 controls playback, while F10-F12 handle the
# remaining media and Song Status actions.
_DEFAULT_HOTKEYS: dict[str, str] = {
    "screenshot": "F1",
    "zoom_in": "F2",
    "zoom_out": "F3",
    "mute": "F4",
    "volume_down": "F5",
    "volume_up": "F6",
    "previous_track": "F7",
    "skip_backward": "F8",
    "toggle_play_pause": "F9",
    "skip_forward": "F10",
    "next_track": "F11",
    "toggle_song_status": "F12",
}

# Defaults used by the immediately preceding build. This lets an existing
# untouched configuration receive the corrected F10/F11/F12 layout without
# overwriting unrelated custom shortcuts.
_LEGACY_MEDIA_HOTKEY_DEFAULTS: dict[str, str] = {
    "skip_forward": "Shift+F9",
    "next_track": "F10",
    "toggle_song_status": "F11",
}

# These combinations should retain their standard application/system meaning
# and, while input is captured, be forwarded to the phone rather than stolen by
# an IMFW action.
_RESERVED_LOCAL_HOTKEYS = {
    "CTRL+A",
    "CTRL+C",
    "CTRL+F",
    "CTRL+L",
    "CTRL+N",
    "CTRL+O",
    "CTRL+P",
    "CTRL+Q",
    "CTRL+R",
    "CTRL+S",
    "CTRL+T",
    "CTRL+V",
    "CTRL+W",
    "CTRL+X",
    "CTRL+Y",
    "CTRL+Z",
    "CTRL+INSERT",
    "SHIFT+INSERT",
    "SHIFT+DELETE",
    "ALT+F4",
    "CTRL+ALT+DELETE",
    "META+D",
    "META+E",
    "META+L",
    "META+R",
    "META+TAB",
}

_HOTKEY_MODIFIERS = {"CTRL", "ALT", "SHIFT", "META"}
_HOTKEY_COMBO_KEY_RE = re.compile(
    r"(?:[A-Z0-9]|F(?:[1-9]|1[0-2])|SPACE|TAB|RETURN|ENTER|ESC|ESCAPE|"
    r"BACKSPACE|DELETE|DEL|HOME|END|PAGEUP|PAGEDOWN|PGUP|PGDOWN|LEFT|RIGHT|UP|DOWN)"
)


def _portable_hotkey(value: object) -> str:
    """Return a single portable Qt key sequence string, or an empty string."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        sequence = QKeySequence.fromString(
            text, QKeySequence.SequenceFormat.PortableText
        )
        return sequence.toString(QKeySequence.SequenceFormat.PortableText).strip()
    except (TypeError, ValueError):
        return ""


def _validate_local_hotkey(value: object) -> tuple[str, str | None]:
    """Validate a configurable local shortcut.

    Empty disables an action. Standalone shortcuts are restricted to F1-F12;
    other keys require one or more modifiers. Common fixed shortcuts such as
    Ctrl+C are deliberately reserved so they can still reach the phone.
    """
    normalized = _portable_hotkey(value)
    if not normalized:
        if str(value or "").strip():
            return "", "The shortcut could not be read."
        return "", None
    if "," in normalized:
        return "", "Multi-step key sequences are not supported."

    upper = normalized.upper()
    parts = upper.split("+")
    if len(parts) == 1:
        if re.fullmatch(r"F(?:[1-9]|1[0-2])", upper):
            return normalized, None
        return "", "Standalone shortcuts must be F1 through F12."

    modifiers = parts[:-1]
    key_name = parts[-1]
    if not modifiers or any(part not in _HOTKEY_MODIFIERS for part in modifiers):
        return "", "Use Ctrl, Alt, Shift, or Meta with one supported key."
    if len(set(modifiers)) != len(modifiers):
        return "", "A modifier cannot appear more than once."
    if not _HOTKEY_COMBO_KEY_RE.fullmatch(key_name):
        return "", "The combo key must be a letter, number, F-key, or navigation key."
    if upper in _RESERVED_LOCAL_HOTKEYS:
        return "", f"{normalized} is reserved and cannot be assigned."
    return normalized, None


STYLESHEET = """
* { font-family: "Segoe UI", "Inter", Arial, sans-serif; }
QWidget { color: #1f2430; font-size: 13px; }
QMainWindow { background: #eef0f4; }
#sidebar { background: #ffffff; }
#brandHeader { background: #ffffff; border-bottom: 1px solid #e3e6eb; }
#brandTitle { font-size: 22px; font-weight: 700; color: #1f2430; letter-spacing: 2px; }
#brandSubtitle { font-size: 11px; color: #8a93a3; letter-spacing: 1px; }
QLabel#backendDot {
    min-width: 10px; max-width: 10px;
    min-height: 10px; max-height: 10px;
    border-radius: 5px;
    background: #9ca3af;
}
QLabel#backendDot[connected="true"] {
    background: #22c55e;
}

QFrame#card { background: #f7f8fa; border: 1px solid #e3e6eb; border-radius: 10px; }
QLabel#cardTitle { font-size: 11px; font-weight: 700; color: #2f6fed; letter-spacing: 1px; }
QLabel#fieldLabel { color: #6b7280; }
QLabel#statValue { color: #1f2430; }
QLabel#logTitle { font-size: 11px; font-weight: 700; color: #2f6fed; letter-spacing: 1px; }
QLabel#songHeading { font-size: 20px; font-weight: 700; color: #1f2430; letter-spacing: 1px; }
QLabel#songValue { color: #1f2430; font-size: 14px; font-weight: 600; }

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background: #ffffff; border: 1px solid #d7dbe3; border-radius: 6px; color: #1f2430;
    padding: 6px 9px; selection-background-color: #2f6fed; selection-color: #ffffff;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border: 1px solid #2f6fed; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled { background: #f1f2f5; color: #a3a9b3; }
QLineEdit[readOnly="true"] { background: #f1f2f5; color: #5b6474; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView {
    background: #ffffff; border: 1px solid #d7dbe3; selection-background-color: #2f6fed;
    selection-color: #ffffff; outline: none;
}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button { width: 16px; background: #eef0f4; border: none; }

QPlainTextEdit {
    background: #fbfbfc; border: 1px solid #e3e6eb; border-radius: 8px;
    font-family: "Cascadia Mono", Consolas, "Courier New", monospace; font-size: 12px;
    color: #333a46; padding: 6px;
}

QPushButton {
    background: #eef0f4; border: 1px solid #d7dbe3; border-radius: 6px; padding: 7px 12px; color: #1f2430;
}
QPushButton:hover { background: #e3e8fb; border-color: #2f6fed; }
QPushButton:pressed { background: #d7dffb; }
QPushButton:disabled { color: #b0b6c0; background: #f1f2f5; border-color: #e3e6eb; }
QPushButton#primary { background: #2ea043; border: none; font-weight: 600; color: #ffffff; padding: 9px 12px; }
QPushButton#primary:hover { background: #35b34c; }
QPushButton#danger { background: #d1443b; border: none; font-weight: 600; color: #ffffff; padding: 9px 12px; }
QPushButton#danger:hover { background: #dd534a; }
QPushButton#iconBtn { padding: 4px 0; font-weight: 700; }
QPushButton#stepButton {
    min-width: 28px; max-width: 28px; min-height: 30px; max-height: 30px;
    padding: 0; background: #eef0f4; border: 1px solid #d7dbe3;
    border-radius: 6px; color: #263148; font-size: 17px; font-weight: 700;
}
QPushButton#stepButton:hover { background: #e3e8fb; border-color: #2f6fed; color: #214fc7; }
QPushButton#stepButton:pressed { background: #d7dffb; }
QPushButton#ghost { background: transparent; border: 1px solid #d7dbe3; }
QPushButton#ghost:hover { background: #eef0f4; border-color: #2f6fed; }
QPushButton#railBtn {
    background: #eef0f4; border: 1px solid #d7dbe3; border-radius: 6px;
    font-size: 14px; font-weight: 700; color: #2f6fed; padding: 0;
}
QPushButton#railBtn:hover { background: #e3e8fb; border-color: #2f6fed; }
QPushButton#railBtn:pressed { background: #d7dffb; }
#collapsedRail { background: #ffffff; border-right: 1px solid #e3e6eb; }
QWidget#centralSurface { background: #090b0f; }
QLabel#captureStatus {
    color: #4b5563; padding: 0 8px; font-size: 12px; font-weight: 600;
}

QCheckBox { spacing: 8px; }
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #c9cedb; border-radius: 4px; background: #ffffff; }
QCheckBox::indicator:checked { background: #2f6fed; border-color: #2f6fed; }

QSlider::groove:horizontal { height: 4px; background: #dde1e9; border-radius: 2px; }
QSlider::handle:horizontal { width: 14px; height: 14px; margin: -6px 0; border-radius: 7px; background: #2f6fed; }
QSlider::handle:horizontal:hover { background: #5590ff; }
QSlider::sub-page:horizontal { background: #2f6fed; border-radius: 2px; }

QScrollArea { border: none; background: transparent; }
QStatusBar { background: #ffffff; color: #6b7280; border-top: 1px solid #e3e6eb; }
QStatusBar::item { border: none; }
QSplitter::handle { background: #eef0f4; }
QSplitter::handle:horizontal { width: 5px; }
QSplitter::handle:vertical { height: 5px; }

QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: #d7dbe3; border-radius: 5px; min-height: 24px; }
QScrollBar::handle:vertical:hover { background: #b7bdca; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0; }
QScrollBar::handle:horizontal { background: #d7dbe3; border-radius: 5px; min-width: 24px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
"""


class VideoCanvas(QLabel):
    # Emitted on Ctrl+wheel: +1 to zoom in, -1 to zoom out.
    zoom_step = Signal(int)
    # Emitted when the incoming frame's native size changes (e.g. the phone
    # rotates or first connects). Carries width, height in source pixels.
    # The final two values are the rendered phone width/height immediately
    # before the source-size change. They let the main window preserve the
    # phone's physical on-screen size when the device rotates.
    source_size_changed = Signal(int, int, int, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._buffer: bytes | None = None
        self._image: QImage | None = None
        # _zoom <= 0 means "fit to window"; otherwise it is a scale factor.
        self._zoom = 0.0
        self._src_w = 0
        self._src_h = 0
        self._smooth_scaling = True
        self._frame_count = 0
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(180, 200)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("background:#090b0f; color:#6f7b8d; font-size:16px;")
        self.setText(WAITING_TEXT)

    @property
    def is_fit(self) -> bool:
        return self._zoom <= 0.0

    def set_smooth_scaling(self, enabled: bool) -> None:
        self._smooth_scaling = bool(enabled)
        self._update_pixmap()

    def set_zoom(self, factor: float) -> None:
        self._zoom = max(0.0, float(factor))
        self._apply_zoom_geometry()
        self._update_pixmap()

    def _apply_zoom_geometry(self) -> None:
        if self.is_fit:
            self.setMinimumSize(180, 200)
            self.setMaximumSize(_WIDGET_SIZE_MAX, _WIDGET_SIZE_MAX)
        elif self._src_w and self._src_h:
            width = max(2, int(self._src_w * self._zoom))
            height = max(2, int(self._src_h * self._zoom))
            self.setFixedSize(width, height)

    def set_raw_frame(self, frame: RawFrame) -> None:
        t0 = time.perf_counter()
        self._frame_count += 1
        previous_phone_rect = self.phone_content_rect()
        # Keep the Python bytes alive for as long as QImage refers to them. This
        # avoids a multi-megabyte QImage.copy() on every frame.
        self._buffer = frame.data
        size_changed = (frame.width, frame.height) != (self._src_w, self._src_h)
        self._src_w = frame.width
        self._src_h = frame.height
        self._image = QImage(
            self._buffer,
            frame.width,
            frame.height,
            frame.stride,
            QImage.Format.Format_RGB888,
        )
        if not self.is_fit:
            self._apply_zoom_geometry()
        self._update_pixmap()
        if size_changed and frame.width > 0 and frame.height > 0:
            self.source_size_changed.emit(
                frame.width,
                frame.height,
                previous_phone_rect.width(),
                previous_phone_rect.height(),
            )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Per-frame disk flushes noticeably reduce headroom at higher FPS.
        if self._frame_count <= 5 or self._frame_count % 120 == 0 or elapsed_ms > 50:
            trace(
                "gui-frame",
                f"set_raw_frame seq={frame.seq} {frame.width}x{frame.height} "
                f"stride={frame.stride} bytes={len(frame.data)} dt={elapsed_ms:.2f}ms",
            )

    def clear_frame(self, text: str = WAITING_TEXT) -> None:
        self._image = None
        self._buffer = None
        self.clear()
        self.setText(text)

    def capture_phone_image(self) -> QImage | None:
        """Return a copy of the current phone frame at native resolution."""
        if self._image is None or self._image.isNull():
            return None
        return self._image.copy()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        if self.is_fit:
            self._update_pixmap()

    def wheelEvent(self, event) -> None:  # type: ignore[override]
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta:
                self.zoom_step.emit(1 if delta > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)

    def phone_content_rect(self) -> QRect:
        """Return the rendered phone-image rectangle in canvas coordinates.

        The rectangle contains only real phone pixels. Letterbox/pillarbox
        areas painted by the canvas are deliberately excluded.
        """
        pixmap = self.pixmap()
        if pixmap is None or pixmap.isNull():
            return QRect()

        # QPixmap dimensions are normally device-independent here because the
        # pixmap is created from a QImage. Account for an explicit DPR anyway so
        # the hit-test remains correct on high-DPI displays.
        dpr = max(1.0, float(pixmap.devicePixelRatio()))
        width = max(0, int(round(pixmap.width() / dpr)))
        height = max(0, int(round(pixmap.height() / dpr)))
        if width <= 0 or height <= 0:
            return QRect()

        x = (self.width() - width) // 2
        y = (self.height() - height) // 2
        return QRect(x, y, width, height).intersected(self.rect())

    def _update_pixmap(self) -> None:
        if self._image is None or self._image.isNull():
            return
        t0 = time.perf_counter()
        pixmap = QPixmap.fromImage(self._image)
        t1 = time.perf_counter()
        if self.is_fit:
            target = self.size()
        else:
            target = QSize(
                max(2, int(self._src_w * self._zoom)),
                max(2, int(self._src_h * self._zoom)),
            )
        # Skip a needless resample at native size. Otherwise use the
        # user-selected high-quality filter; SmoothTransformation improves text
        # and thin UI lines when a portrait AirPlay frame is enlarged.
        scaled_size = pixmap.size().scaled(target, Qt.AspectRatioMode.KeepAspectRatio)
        if scaled_size != pixmap.size():
            pixmap = pixmap.scaled(
                target,
                Qt.AspectRatioMode.KeepAspectRatio,
                (
                    Qt.TransformationMode.SmoothTransformation
                    if self._smooth_scaling
                    else Qt.TransformationMode.FastTransformation
                ),
            )
        t2 = time.perf_counter()
        self.setPixmap(pixmap)
        total = (t2 - t0) * 1000.0
        if total > 50:
            trace(
                "gui-frame",
                f"slow pixmap fromImage={(t1-t0)*1000:.2f}ms scale={(t2-t1)*1000:.2f}ms total={total:.2f}ms",
            )


def _field_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("fieldLabel")
    return label


class HotkeySettingsDialog(QDialog):
    """English-only editor for IMFW-local action shortcuts."""

    def __init__(self, hotkeys: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Hotkey Settings")
        self.setModal(True)
        self.setMinimumWidth(520)
        self._edits: dict[str, QKeySequenceEdit] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(12)

        note = QLabel(
            "Standalone shortcuts must be F1-F12. Modifier combos such as Ctrl+M "
            "are supported. Single letters and reserved shortcuts such as Ctrl+C "
            "cannot be assigned. Clear a field to disable that action."
        )
        note.setWordWrap(True)
        note.setObjectName("fieldLabel")
        root.addWidget(note)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(9)
        grid.addWidget(_field_label("Action"), 0, 0)
        grid.addWidget(_field_label("Shortcut"), 0, 1)

        for row, (action, label_text) in enumerate(_HOTKEY_ACTIONS, start=1):
            label = QLabel(label_text)
            edit = QKeySequenceEdit()
            if hasattr(edit, "setMaximumSequenceLength"):
                edit.setMaximumSequenceLength(1)
            if hasattr(edit, "setClearButtonEnabled"):
                edit.setClearButtonEnabled(True)
            shortcut = _portable_hotkey(hotkeys.get(action, ""))
            if shortcut:
                edit.setKeySequence(
                    QKeySequence.fromString(
                        shortcut, QKeySequence.SequenceFormat.PortableText
                    )
                )
            edit.setToolTip(
                "Press F1-F12, or a modifier combo such as Ctrl+M. "
                "Backspace/Delete clears the field."
            )
            self._edits[action] = edit
            grid.addWidget(label, row, 0)
            grid.addWidget(edit, row, 1)
        grid.setColumnStretch(1, 1)
        root.addLayout(grid)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        restore_button = buttons.addButton(
            "Restore Defaults", QDialogButtonBox.ButtonRole.ResetRole
        )
        restore_button.clicked.connect(self._restore_defaults)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _restore_defaults(self) -> None:
        for action, edit in self._edits.items():
            edit.setKeySequence(
                QKeySequence.fromString(
                    _DEFAULT_HOTKEYS[action],
                    QKeySequence.SequenceFormat.PortableText,
                )
            )

    def _validate_and_accept(self) -> None:
        used: dict[str, str] = {}
        for action, label_text in _HOTKEY_ACTIONS:
            raw = self._edits[action].keySequence().toString(
                QKeySequence.SequenceFormat.PortableText
            )
            normalized, error = _validate_local_hotkey(raw)
            if error is not None:
                QMessageBox.warning(
                    self,
                    "Invalid Hotkey",
                    f"{label_text}: {error}",
                )
                self._edits[action].setFocus()
                return
            if normalized:
                duplicate_action = used.get(normalized.upper())
                if duplicate_action is not None:
                    QMessageBox.warning(
                        self,
                        "Duplicate Hotkey",
                        f"{normalized} is already assigned to {duplicate_action}.",
                    )
                    self._edits[action].setFocus()
                    return
                used[normalized.upper()] = label_text
        self.accept()

    def hotkeys(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for action, _label_text in _HOTKEY_ACTIONS:
            raw = self._edits[action].keySequence().toString(
                QKeySequence.SequenceFormat.PortableText
            )
            result[action] = _validate_local_hotkey(raw)[0]
        return result


class MainWindow(QMainWindow):
    wsl_backend_launch_finished = Signal(bool, str)
    receiver_stop_finished = Signal(object)

    def __init__(self, project_dir: Path) -> None:
        super().__init__()
        trace("gui", "MainWindow.__init__ begin")
        trace("gui", f"UI build={_UI_BUILD_TAG}")
        self.setWindowTitle(f"IMFW {APP_VERSION}")
        self.resize(1500, 900)
        # A low minimum width lets the window shrink all the way down to a
        # narrow portrait-phone aspect ratio so there are no black bars.
        # The shorter minimum height allows a portrait-sized mirror to rotate
        # into landscape without being forced larger by the control panel.
        self.setMinimumSize(360, 360)
        # Guards re-entrant resize() calls made while matching the phone aspect.
        self._applying_aspect = False
        self.project_dir = Path(project_dir).resolve()
        self.config_store = ConfigStore(
            self.project_dir / "data" / "config.json",
            self._default_config(),
            self.project_dir,
        )
        self._restore_maximized = False
        self.host = ReceiverHost(self)
        database_path = self.config_store.resolve_project_path(
            str(self.config_store.data["paths"]["song_database"])
        )
        self.song_database = SongDatabase(database_path)
        self._ble_token = secrets.token_urlsafe(32)
        self.ble_backend = BleBackendService(self, token=self._ble_token)
        self.song_status_service = SongStatusService(self.ble_backend, self)
        self.song_status_window = SongStatusWindow(
            self.song_database,
            self.song_status_service,
            self,
        )
        self.song_status_service.start()
        self.ble_backend.start()
        self._song_status_opened = False
        self._wsl_backend_starting = False
        self._receiver_stop_in_progress = False
        self._receiver_stop_thread: threading.Thread | None = None
        self._mouse_pending_x = 0.0
        self._mouse_pending_y = 0.0
        self._mouse_pending_wheel = 0.0
        self._mouse_buttons = 0
        self._mouse_report_in_flight = False
        self._mouse_report_dirty = False
        self._mouse_input_events = 0
        self._mouse_reports_sent = 0
        self._keyboard_sequence = 0
        self._hotkeys = dict(_DEFAULT_HOTKEYS)
        self._hotkey_lookup: dict[str, str] = {}
        self._hotkey_dialog_active = False
        self._heartbeat_count = 0
        self._fit_mode = True
        # Aspect ratio (w/h) of the currently connected phone; 0 means unknown.
        self._phone_aspect = 0.0
        # Decoded frames waiting for their presentation time. Entries are
        # (frame, arrival_ns) in decode order.
        self._frame_queue: deque[tuple[RawFrame, int]] = deque()
        self._av_sync_logged = 0
        # -1 = portrait, +1 = landscape, 0 = unknown/square.
        self._phone_orientation = 0
        # Relative HID movement uses the phone's current screen axes. AirPlay
        # reports a landscape stream by swapping width/height, so swap X/Y when
        # forwarding mouse movement while the phone is landscape.
        self._phone_axes_swapped = False
        self._selected_resolution = ""
        self._advertised_resolution = ""
        # Splitter sizes saved before collapsing so expand can restore them.
        self._sidebar_sizes: list[int] | None = None
        self._sidebar_transition = False
        self._sidebar_request_id = 0
        self._sidebar_collapse_delta = 0
        # Coalesce aspect requests and prevent rotation geometry changes from
        # recursively scheduling ordinary aspect matching.
        self._aspect_request_id = 0
        self._rotation_request_id = 0
        self._rotation_resize_active = False

        self.canvas = VideoCanvas()
        self.video_scroll = QScrollArea()

        # Collapse / expand the whole left sidebar.
        self.collapse_button = QPushButton("◀")
        self.collapse_button.setObjectName("railBtn")
        self.collapse_button.setFixedSize(28, 28)
        self.collapse_button.setToolTip("Collapse control panel")
        self.expand_button = QPushButton("▶")
        self.expand_button.setObjectName("railBtn")
        self.expand_button.setFixedSize(28, 28)
        self.expand_button.setToolTip("Expand control panel")

        self.exe_edit = QLineEdit()
        self.exe_edit.setPlaceholderText(r"Path to uxplay_receiver.exe")
        self.msys_edit = QLineEdit()
        self.msys_edit.setPlaceholderText(r"e.g. D:\msys2 (provides GStreamer / glib runtime)")
        self.browse_button = QPushButton("Browse…")
        self.msys_browse_button = QPushButton("Browse…")
        self.wsl_distro_combo = QComboBox()
        self.wsl_distro_combo.setEditable(True)
        self.wsl_distro_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.wsl_distro_combo.setToolTip(
            "Select the WSL distribution that contains /opt/imfw."
        )
        for distro_name in self._list_wsl_distros():
            self.wsl_distro_combo.addItem(distro_name)
        if self.wsl_distro_combo.count() == 0:
            self.wsl_distro_combo.addItem("IMFW")

        self.name_edit = QLineEdit("IMFW")
        self.resolution_edit = QComboBox()
        self.resolution_edit.setEditable(True)
        self.resolution_edit.addItems(
            [
                "1920x1080@30",   # recommended balance
                "2560x1440@30",   # sharper, more bandwidth/CPU
                "1280x720@30",    # compatibility / low load
            ]
        )
        self.resolution_edit.setCurrentText("1920x1080@30")
        self.resolution_edit.setToolTip(
            "Choose the target long-edge resolution and FPS.\n"
            "The app advertises the larger selected edge for both width and height,\n"
            "so portrait and landscape keep the same detail after phone rotation.\n"
            "The FPS suffix is synchronized with the Max FPS control on start."
        )
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Low latency (show ASAP)", LatencyMode.LOW)
        self.mode_combo.addItem("A/V sync (schedule by PTS)", LatencyMode.AV)
        self.fps_spin = QSpinBox()
        self.fps_spin.setRange(5, 60)
        self.fps_spin.setValue(30)
        self.fps_spin.setSuffix(" FPS")
        self.fps_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.fps_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.fps_spin.setToolTip(
            "Passed to the receiver as \"-fps\". Higher values need more decode\n"
            "headroom per second; if the picture stalls, try a lower value first."
        )
        self.fps_minus_button = QPushButton("−")
        self.fps_minus_button.setObjectName("stepButton")
        self.fps_minus_button.setToolTip("Decrease FPS")
        self.fps_plus_button = QPushButton("+")
        self.fps_plus_button.setObjectName("stepButton")
        self.fps_plus_button.setToolTip("Increase FPS")
        self.fps_minus_button.clicked.connect(self.fps_spin.stepDown)
        self.fps_plus_button.clicked.connect(self.fps_spin.stepUp)

        self.fps_control = QWidget()
        fps_control_layout = QHBoxLayout(self.fps_control)
        fps_control_layout.setContentsMargins(0, 0, 0, 0)
        fps_control_layout.setSpacing(6)
        fps_control_layout.addWidget(self.fps_minus_button)
        fps_control_layout.addWidget(self.fps_spin, 1)
        fps_control_layout.addWidget(self.fps_plus_button)

        self.h265_check = QCheckBox("Allow H.265 / HEVC")
        self.audio_check = QCheckBox("Play audio in receiver")
        self.audio_check.setChecked(True)
        self.debug_check = QCheckBox("Enable receiver -d debug output")
        self.capture_check = QCheckBox("Capture first 64 MB of raw stream")
        self.capture_check.setChecked(False)
        self.smooth_scale_check = QCheckBox("High-quality scaling (clearer text)")
        self.smooth_scale_check.setChecked(True)
        self.av_offset_spin = QSpinBox()
        self.av_offset_spin.setRange(-500, 500)
        self.av_offset_spin.setSingleStep(10)
        self.av_offset_spin.setValue(0)
        self.av_offset_spin.setSuffix(" ms")
        self.av_offset_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.av_offset_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.av_offset_spin.setToolTip(
            "Fine-tune audio/video timing.\n"
            "A/V sync mode: display time = phone timestamp + this offset.\n"
            "Low latency mode: a positive value adds video delay.\n"
            "Increase it when video is early; decrease it when video is late."
        )
        self.av_offset_minus_button = QPushButton("−")
        self.av_offset_minus_button.setObjectName("stepButton")
        self.av_offset_plus_button = QPushButton("+")
        self.av_offset_plus_button.setObjectName("stepButton")
        self.av_offset_minus_button.clicked.connect(self.av_offset_spin.stepDown)
        self.av_offset_plus_button.clicked.connect(self.av_offset_spin.stepUp)
        self.av_offset_control = QWidget()
        av_offset_control_layout = QHBoxLayout(self.av_offset_control)
        av_offset_control_layout.setContentsMargins(0, 0, 0, 0)
        av_offset_control_layout.setSpacing(6)
        av_offset_control_layout.addWidget(self.av_offset_minus_button)
        av_offset_control_layout.addWidget(self.av_offset_spin, 1)
        av_offset_control_layout.addWidget(self.av_offset_plus_button)
        self.match_aspect_check = QCheckBox("Match phone aspect (remove black bars)")
        self.match_aspect_check.setChecked(True)
        self.match_aspect_check.setToolTip(
            "Automatically resize the mirror area to the phone's aspect ratio.\n"
            "This removes letterboxing whenever the available screen size permits it."
        )
        self.fixed_height_on_rotate_check = QCheckBox(
            "Keep application height fixed when phone rotates"
        )
        self.fixed_height_on_rotate_check.setChecked(True)
        self.fixed_height_on_rotate_check.setToolTip(
            "Checked: use the previous behavior—keep the application height and recalculate\n"
            "its width from the new phone aspect ratio. Unchecked: resize both dimensions so\n"
            "the phone image's long and short edges keep the same on-screen lengths."
        )

        self.zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self.zoom_slider.setRange(25, 400)
        self.zoom_slider.setValue(100)
        self.zoom_slider.setSingleStep(5)
        self.zoom_slider.setPageStep(25)
        self.zoom_value_label = QLabel("Fit")
        self.zoom_in_button = QPushButton("+")
        self.zoom_out_button = QPushButton("−")
        self.zoom_in_button.setObjectName("iconBtn")
        self.zoom_out_button.setObjectName("iconBtn")
        self.zoom_in_button.setFixedWidth(34)
        self.zoom_out_button.setFixedWidth(34)
        self.fit_button = QPushButton("Fit to window")
        self.fit_button.setObjectName("ghost")
        self.screenshot_button = QPushButton("Screenshot")
        self.screenshot_button.setObjectName("ghost")
        self.screenshot_button.setToolTip("Save the current phone frame as a PNG image")
        self.hotkey_settings_button = QPushButton("Hotkey Settings")
        self.hotkey_settings_button.setObjectName("ghost")
        self.hotkey_settings_button.setToolTip(
            "Configure local F-key and modifier-combo shortcuts"
        )
        self.screenshot_dir_edit = QLineEdit(
            str((self.project_dir / "data" / "screenshots").resolve())
        )
        self.screenshot_browse_button = QPushButton("Browse…")

        self.start_button = QPushButton("Start receiver")
        self.start_button.setObjectName("primary")
        self.start_wsl_backend_button = QPushButton("Start WSL Backend")
        self.start_wsl_backend_button.setObjectName("ghost")
        self.start_wsl_backend_button.setToolTip(
            "Attach the Bluetooth adapter and start the IMFW backend in WSL."
        )
        self.open_song_status_button = QPushButton("Open Status Bar")
        self.open_song_status_button.setObjectName("ghost")

        self.mouse_sensitivity_spin = QDoubleSpinBox()
        self.mouse_sensitivity_spin.setRange(0.10, 5.00)
        self.mouse_sensitivity_spin.setSingleStep(0.10)
        self.mouse_sensitivity_spin.setDecimals(2)
        self.mouse_sensitivity_spin.setValue(1.00)
        self.mouse_sensitivity_spin.setSuffix("×")
        self.mouse_sensitivity_spin.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons
        )
        self.mouse_sensitivity_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mouse_sensitivity_spin.setToolTip(
            "Higher sensitivity sends larger mouse movement values to the iPhone."
        )
        self.mouse_sensitivity_minus_button = QPushButton("−")
        self.mouse_sensitivity_minus_button.setObjectName("stepButton")
        self.mouse_sensitivity_plus_button = QPushButton("+")
        self.mouse_sensitivity_plus_button.setObjectName("stepButton")
        self.mouse_sensitivity_minus_button.clicked.connect(
            self.mouse_sensitivity_spin.stepDown
        )
        self.mouse_sensitivity_plus_button.clicked.connect(
            self.mouse_sensitivity_spin.stepUp
        )
        self.mouse_sensitivity_control = QWidget()
        sensitivity_layout = QHBoxLayout(self.mouse_sensitivity_control)
        sensitivity_layout.setContentsMargins(0, 0, 0, 0)
        sensitivity_layout.setSpacing(6)
        sensitivity_layout.addWidget(self.mouse_sensitivity_minus_button)
        sensitivity_layout.addWidget(self.mouse_sensitivity_spin, 1)
        sensitivity_layout.addWidget(self.mouse_sensitivity_plus_button)

        self.wheel_sensitivity_spin = QDoubleSpinBox()
        self.wheel_sensitivity_spin.setRange(0.10, 10.00)
        self.wheel_sensitivity_spin.setSingleStep(0.10)
        self.wheel_sensitivity_spin.setDecimals(2)
        self.wheel_sensitivity_spin.setValue(1.00)
        self.wheel_sensitivity_spin.setSuffix("×")
        self.wheel_sensitivity_spin.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons
        )
        self.wheel_sensitivity_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.wheel_sensitivity_spin.setToolTip(
            "Higher sensitivity sends more wheel ticks to the iPhone."
        )
        self.wheel_sensitivity_minus_button = QPushButton("−")
        self.wheel_sensitivity_minus_button.setObjectName("stepButton")
        self.wheel_sensitivity_plus_button = QPushButton("+")
        self.wheel_sensitivity_plus_button.setObjectName("stepButton")
        self.wheel_sensitivity_minus_button.clicked.connect(
            self.wheel_sensitivity_spin.stepDown
        )
        self.wheel_sensitivity_plus_button.clicked.connect(
            self.wheel_sensitivity_spin.stepUp
        )
        self.wheel_sensitivity_control = QWidget()
        wheel_sensitivity_layout = QHBoxLayout(self.wheel_sensitivity_control)
        wheel_sensitivity_layout.setContentsMargins(0, 0, 0, 0)
        wheel_sensitivity_layout.setSpacing(6)
        wheel_sensitivity_layout.addWidget(self.wheel_sensitivity_minus_button)
        wheel_sensitivity_layout.addWidget(self.wheel_sensitivity_spin, 1)
        wheel_sensitivity_layout.addWidget(self.wheel_sensitivity_plus_button)
        self.open_diag_button = QPushButton("Open diagnostics folder")
        self.open_diag_button.setObjectName("ghost")
        self.clear_log_button = QPushButton("Clear")
        self.clear_log_button.setObjectName("ghost")

        self.device_label = QLabel("Not connected")
        self.device_label.setObjectName("statValue")
        self.format_label = QLabel("—")
        self.format_label.setObjectName("statValue")
        self.stats_label = QLabel("FPS 0.0   ·   Decoded 0   ·   Dropped 0   ·   Errors 0")
        self.stats_label.setObjectName("statValue")
        # A read-only line edit (rather than a QLabel) lets the user see and
        # copy a long, unbreakable path via the field's own horizontal
        # scrolling/selection instead of the whole sidebar needing to scroll
        # sideways or clipping the text.
        self.diag_label = QLineEdit(str(log_path()))
        self.diag_label.setReadOnly(True)
        self.diag_label.setCursorPosition(0)

        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.document().setMaximumBlockCount(2000)

        self._build_ui()
        self._connect_signals()
        self._restore_settings()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        self.ping_timer = QTimer(self)
        self.ping_timer.setInterval(5000)
        self.ping_timer.timeout.connect(self.host.ping)

        self.frame_timer = QTimer(self)
        self.frame_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.frame_timer.setInterval(33)
        self.frame_timer.timeout.connect(self._pull_frame)

        self.mouse_send_timer = QTimer(self)
        self.mouse_send_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.mouse_send_timer.setInterval(_MOUSE_SEND_INTERVAL_MS)
        self.mouse_send_timer.timeout.connect(self._flush_mouse_report)
        self.mouse_send_timer.start()

        self.log_timer = QTimer(self)
        self.log_timer.setInterval(100)
        self.log_timer.timeout.connect(self._flush_process_logs)
        self.log_timer.start()

        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.setInterval(1000)
        self.heartbeat_timer.timeout.connect(self._gui_heartbeat)
        self.heartbeat_timer.start()
        self._gui_heartbeat()
        trace("gui", "MainWindow.__init__ end")

    # ------------------------------------------------------------------ UI
    def _make_card(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)
        heading = QLabel(title)
        heading.setObjectName("cardTitle")
        layout.addWidget(heading)
        return card, layout

    def _build_ui(self) -> None:
        self.sidebar = self._build_sidebar()

        # ---------- right side: video only ----------
        self.video_scroll.setWidgetResizable(True)
        self.video_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.video_scroll.setWidget(self.canvas)
        self.video_scroll.setStyleSheet("QScrollArea{background:#090b0f;border:none;}")

        # Create the capture controller before installing Qt event filters.
        # Adding widgets to the splitter can synchronously generate resize/move
        # events, so eventFilter() must never run before this attribute exists.
        self.mouse_capture = MouseCaptureController(
            self.video_scroll.viewport(),
            self,
            capture_rect_provider=self.get_phone_view_global_rect,
            on_delta=self._on_raw_mouse_delta,
            on_button=self._on_raw_mouse_button,
            on_wheel=self._on_raw_mouse_wheel,
        )
        self.video_scroll.viewport().installEventFilter(self)
        self.canvas.installEventFilter(self)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.addWidget(self.sidebar)
        self.splitter.addWidget(self.video_scroll)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setCollapsible(0, False)
        self.splitter.setCollapsible(1, False)
        self.splitter.setSizes([380, 1120])

        # A thin rail shown only while the sidebar is collapsed; its button
        # brings the sidebar back.
        self.collapsed_rail = QWidget()
        self.collapsed_rail.setObjectName("collapsedRail")
        self.collapsed_rail.setFixedWidth(36)
        rail_layout = QVBoxLayout(self.collapsed_rail)
        rail_layout.setContentsMargins(4, 12, 4, 12)
        rail_layout.setSpacing(0)
        rail_layout.addWidget(
            self.expand_button,
            0,
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter,
        )
        rail_layout.addStretch(1)
        self.collapsed_rail.hide()

        central = QWidget()
        central.setObjectName("centralSurface")
        central.setAutoFillBackground(True)
        central.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        central_layout = QHBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self.collapsed_rail)
        central_layout.addWidget(self.splitter, 1)
        self.setCentralWidget(central)

        # Capture instructions belong in the bottom status bar, never on top of
        # the mirrored phone picture.
        self.setStatusBar(QStatusBar())
        self.capture_status_label = QLabel()
        self.capture_status_label.setObjectName("captureStatus")
        self.capture_status_label.setVisible(False)
        self.statusBar().addPermanentWidget(self.capture_status_label)
        self.statusBar().showMessage("Idle")

        # Keyboard shortcut without a toolbar so the video keeps the full right side.
        toggle_action = QAction(self)
        toggle_action.setShortcut(QKeySequence("Ctrl+R"))
        toggle_action.triggered.connect(self._toggle_receiver)
        self.addAction(toggle_action)

    def _build_sidebar(self) -> QWidget:
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setMinimumWidth(360)
        sidebar.setMaximumWidth(520)
        outer = QVBoxLayout(sidebar)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Brand header
        header = QWidget()
        header.setObjectName("brandHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(18, 14, 18, 14)
        header_layout.setSpacing(8)
        title = QLabel("IMFW")
        title.setObjectName("brandTitle")
        self.backend_status_dot = QLabel()
        self.backend_status_dot.setObjectName("backendDot")
        self.backend_status_dot.setFixedSize(10, 10)
        self._set_backend_dot_style(self.backend_status_dot, False)
        self.backend_status_dot.setToolTip("BLE backend disconnected")
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_row.addWidget(title)
        title_row.addWidget(
            self.backend_status_dot, 0, Qt.AlignmentFlag.AlignVCenter
        )
        title_row.addStretch(1)
        subtitle = QLabel("iphone mirror for windows")
        subtitle.setObjectName("brandSubtitle")
        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        text_col.addLayout(title_row)
        text_col.addWidget(subtitle)
        header_layout.addLayout(text_col, 1)
        header_layout.addWidget(
            self.collapse_button, 0, Qt.AlignmentFlag.AlignTop
        )
        outer.addWidget(header)

        # Vertical splitter: settings (scrollable) on top, log on the bottom
        self.left_splitter = QSplitter(Qt.Orientation.Vertical)
        self.left_splitter.setChildrenCollapsible(False)
        self.left_splitter.addWidget(self._build_settings_scroll())
        self.left_splitter.addWidget(self._build_log_panel())
        self.left_splitter.setStretchFactor(0, 3)
        self.left_splitter.setStretchFactor(1, 2)
        self.left_splitter.setSizes([560, 300])
        outer.addWidget(self.left_splitter, 1)
        return sidebar

    def _build_settings_scroll(self) -> QScrollArea:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        layout.addWidget(self.start_button)
        layout.addWidget(self.start_wsl_backend_button)
        layout.addWidget(self.open_song_status_button)
        layout.addWidget(self.screenshot_button)
        layout.addWidget(self.hotkey_settings_button)

        # Path settings card
        recv_card, recv = self._make_card("PATH SETTINGS")
        recv.addWidget(_field_label("Receiver executable"))
        exe_row = QHBoxLayout()
        exe_row.setSpacing(8)
        exe_row.addWidget(self.exe_edit, 1)
        exe_row.addWidget(self.browse_button)
        recv.addLayout(exe_row)
        recv.addWidget(_field_label("MSYS2 path"))
        msys_row = QHBoxLayout()
        msys_row.setSpacing(8)
        msys_row.addWidget(self.msys_edit, 1)
        msys_row.addWidget(self.msys_browse_button)
        recv.addLayout(msys_row)
        recv.addWidget(_field_label("WSL distribution"))
        recv.addWidget(self.wsl_distro_combo)
        recv.addWidget(_field_label("Screenshot folder"))
        screenshot_row = QHBoxLayout()
        screenshot_row.setSpacing(8)
        screenshot_row.addWidget(self.screenshot_dir_edit, 1)
        screenshot_row.addWidget(self.screenshot_browse_button)
        recv.addLayout(screenshot_row)
        layout.addWidget(recv_card)

        # Session card
        session_card, session = self._make_card("SESSION")
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        # Drop the field below its label instead of clipping/hiding it when
        # the sidebar is narrower than label+field would need side by side.
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.addRow(_field_label("Name"), self.name_edit)
        form.addRow(_field_label("Resolution"), self.resolution_edit)
        form.addRow(_field_label("Mode"), self.mode_combo)
        form.addRow(_field_label("Max FPS"), self.fps_control)
        session.addLayout(form)
        layout.addWidget(session_card)

        input_card, input_layout = self._make_card("INPUT")
        input_layout.addWidget(_field_label("Mouse sensitivity"))
        input_layout.addWidget(self.mouse_sensitivity_control)
        input_layout.addWidget(_field_label("Wheel sensitivity"))
        input_layout.addWidget(self.wheel_sensitivity_control)
        capture_note = QLabel(
            "Click the AirPlay picture to capture mouse and keyboard. "
            "Press Esc to release."
        )
        capture_note.setWordWrap(True)
        capture_note.setObjectName("fieldLabel")
        input_layout.addWidget(capture_note)
        layout.addWidget(input_card)

        # Options card
        options_card, options = self._make_card("OPTIONS")
        options.addWidget(self.h265_check)
        options.addWidget(self.audio_check)
        options.addWidget(self.debug_check)
        options.addWidget(self.capture_check)
        layout.addWidget(options_card)

        # Display card (zoom)
        display_card, display = self._make_card("DISPLAY")
        zoom_header = QHBoxLayout()
        zoom_header.addWidget(_field_label("Zoom"))
        zoom_header.addStretch(1)
        zoom_header.addWidget(self.zoom_value_label)
        display.addLayout(zoom_header)
        slider_row = QHBoxLayout()
        slider_row.setSpacing(8)
        slider_row.addWidget(self.zoom_out_button)
        slider_row.addWidget(self.zoom_slider, 1)
        slider_row.addWidget(self.zoom_in_button)
        display.addLayout(slider_row)
        display.addWidget(self.fit_button)
        display.addWidget(self.smooth_scale_check)
        display.addWidget(self.match_aspect_check)
        display.addWidget(self.fixed_height_on_rotate_check)
        offset_row = QHBoxLayout()
        offset_row.setSpacing(8)
        offset_row.addWidget(_field_label("A/V offset"))
        offset_row.addStretch(1)
        offset_row.addWidget(self.av_offset_control, 1)
        display.addLayout(offset_row)
        layout.addWidget(display_card)

        # Status card
        status_card, status = self._make_card("STATUS")
        status_form = QFormLayout()
        status_form.setContentsMargins(0, 0, 0, 0)
        status_form.setSpacing(8)
        status_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        status_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        status_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.device_label.setWordWrap(True)
        self.format_label.setWordWrap(True)
        self.stats_label.setWordWrap(True)
        status_form.addRow(_field_label("Device"), self.device_label)
        status_form.addRow(_field_label("Video"), self.format_label)
        status_form.addRow(_field_label("Stats"), self.stats_label)
        status.addLayout(status_form)
        status.addWidget(_field_label("Diagnostics log"))
        status.addWidget(self.diag_label)
        status.addWidget(self.open_diag_button)
        layout.addWidget(status_card)

        layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        return scroll

    def _build_log_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 6, 14, 14)
        layout.setSpacing(8)
        header = QHBoxLayout()
        log_title = QLabel("RUNTIME LOG")
        log_title.setObjectName("logTitle")
        header.addWidget(log_title)
        header.addStretch(1)
        header.addWidget(self.clear_log_button)
        layout.addLayout(header)
        layout.addWidget(self.log_edit, 1)
        return panel

    # -------------------------------------------------------------- signals
    def _connect_signals(self) -> None:
        self.browse_button.clicked.connect(self._browse_receiver)
        self.msys_browse_button.clicked.connect(self._browse_msys)
        self.start_button.clicked.connect(self._toggle_receiver)
        self.start_wsl_backend_button.clicked.connect(self._start_wsl_backend)
        self.open_song_status_button.clicked.connect(self._open_song_status)
        self.ble_backend.connection_changed.connect(
            self._on_ble_connection_changed, Qt.ConnectionType.QueuedConnection
        )
        self.open_diag_button.clicked.connect(self._open_diagnostics)
        self.clear_log_button.clicked.connect(self.log_edit.clear)
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)

        self.zoom_slider.valueChanged.connect(self._on_zoom_slider)
        self.fit_button.clicked.connect(self._set_fit)
        self.zoom_in_button.clicked.connect(lambda: self._zoom_by_step(1))
        self.zoom_out_button.clicked.connect(lambda: self._zoom_by_step(-1))
        self.canvas.zoom_step.connect(self._zoom_by_step)
        self.smooth_scale_check.toggled.connect(self.canvas.set_smooth_scaling)
        self.screenshot_button.clicked.connect(self._take_screenshot)
        self.hotkey_settings_button.clicked.connect(self._open_hotkey_settings)
        self.screenshot_browse_button.clicked.connect(self._browse_screenshot_dir)
        self.wsl_backend_launch_finished.connect(
            self._on_wsl_backend_launch_finished,
            Qt.ConnectionType.QueuedConnection,
        )
        self.receiver_stop_finished.connect(
            self._on_receiver_stop_finished,
            Qt.ConnectionType.QueuedConnection,
        )
        # High-frequency mouse movement is delivered through direct callbacks
        # configured when MouseCaptureController is created. This signal remains
        # for the low-frequency captured/released state only.
        self.mouse_capture.captured_changed.connect(self._on_mouse_capture_changed)

        self.collapse_button.clicked.connect(self._collapse_sidebar)
        self.expand_button.clicked.connect(self._expand_sidebar)
        self.canvas.source_size_changed.connect(self._on_source_size)
        self.match_aspect_check.toggled.connect(self._on_match_aspect_toggled)

        # Force queued delivery. GUI classes are main-thread only; explicit
        # QueuedConnection removes any ambiguity when signals are emitted from
        # Python threading.Thread workers.
        queued = Qt.ConnectionType.QueuedConnection
        self.host.status_changed.connect(self._status_changed, queued)
        self.host.log_message.connect(self._append_log, queued)
        self.host.client_changed.connect(self._client_changed, queued)
        self.host.format_changed.connect(self._format_changed, queued)
        self.host.statistics_changed.connect(self._statistics_changed, queued)
        self.host.running_changed.connect(self._running_changed, queued)
        self.host.fatal_error.connect(self._show_error, queued)
        self.host.diagnostic_path_changed.connect(self._set_diag_path, queued)

    # ------------------------------------------------------------- defaults
    def _default_receiver_path(self) -> str:
        here = Path(__file__).resolve()
        bases = [here.parent, *here.parents]
        candidates: list[Path] = []
        for base in bases:
            candidates.extend(
                [
                    base / "uxplay_receiver.exe",
                    base / "build_receiver" / "uxplay_receiver.exe",
                    base / "build_receiver" / "Release" / "uxplay_receiver.exe",
                    base / "build" / "uxplay_receiver.exe",
                    base / "build" / "Release" / "uxplay_receiver.exe",
                    base / "UxPlay" / "build_receiver" / "uxplay_receiver.exe",
                    base / "UxPlay" / "build" / "receiver" / "uxplay_receiver.exe",
                    base / "IMFW" / "UxPlay" / "build_receiver" / "uxplay_receiver.exe",
                    base / "IMFW" / "UxPlay" / "build" / "receiver" / "uxplay_receiver.exe",
                ]
            )
        for path in dict.fromkeys(candidates):
            if path.is_file():
                return str(path)
        return str(here.parent / "uxplay_receiver.exe")

    def _default_msys_path(self) -> str:
        candidates = [
            Path(r"D:\msys2"),
            Path(r"D:\msys64"),
            Path(r"C:\msys64"),
            Path(r"C:\msys32"),
            Path(r"C:\tools\msys64"),
        ]
        for path in candidates:
            if path.is_dir():
                return str(path)
        return ""

    # ------------------------------------------------------------- settings
    def _default_config(self) -> dict[str, object]:
        return {
            "paths": {
                "receiver_executable": self._default_receiver_path(),
                "msys2_directory": self._default_msys_path(),
                "wsl_distribution": "IMFW",
                "song_database": "data/song_history.db",
                "screenshot_directory": str(
                    (self.project_dir / "data" / "screenshots").resolve()
                ),
            },
            "receiver": {
                "name": "IMFW",
                "resolution": "1920x1080@30",
                "mode": int(LatencyMode.LOW),
                "max_fps": 30,
                "allow_h265": False,
                "play_audio": True,
                "debug_output": False,
                "capture_stream": False,
            },
            "display": {
                "smooth_scaling": True,
                "match_phone_aspect": True,
                "keep_height_on_rotation": True,
                "av_offset_ms": 0,
                "fit_to_window": True,
                "zoom_percent": 100,
            },
            "input": {
                "mouse_sensitivity": 1.0,
                "wheel_sensitivity": 1.0,
                "hotkeys": dict(_DEFAULT_HOTKEYS),
            },
            "windows": {
                "main": {
                    "x": None,
                    "y": None,
                    "width": 1500,
                    "height": 900,
                    "maximized": False,
                    "sidebar_collapsed": False,
                    "main_splitter_sizes": [380, 1120],
                    "sidebar_splitter_sizes": [560, 300],
                },
                "song_status": {
                    "x": None,
                    "y": None,
                    "width": 450,
                    "height": 300,
                },
            },
        }

    @staticmethod
    def _two_sizes(value: object, fallback: list[int]) -> list[int]:
        if isinstance(value, list) and len(value) == 2:
            try:
                return [max(0, int(value[0])), max(0, int(value[1]))]
            except (TypeError, ValueError):
                pass
        return list(fallback)

    def _restore_settings(self) -> None:
        config = self.config_store.data
        config.pop("ble_mouse", None)
        paths = dict(config["paths"])
        receiver = dict(config["receiver"])
        display = dict(config["display"])
        input_settings = dict(config.get("input", {}))
        windows = dict(config["windows"])
        main_window = dict(windows["main"])
        status_window = dict(windows["song_status"])

        self.exe_edit.setText(str(paths["receiver_executable"]))
        self.msys_edit.setText(str(paths["msys2_directory"]))
        distro_name = str(paths.get("wsl_distribution") or "IMFW").strip()
        if self.wsl_distro_combo.findText(
            distro_name, Qt.MatchFlag.MatchFixedString
        ) < 0:
            self.wsl_distro_combo.addItem(distro_name)
        self.wsl_distro_combo.setCurrentText(distro_name)
        screenshot_path = self.config_store.resolve_project_path(
            str(
                paths.get("screenshot_directory")
                or (self.project_dir / "data" / "screenshots")
            )
        )
        self.screenshot_dir_edit.setText(str(screenshot_path))
        self.config_store.data["paths"]["screenshot_directory"] = str(
            screenshot_path
        )
        self.name_edit.setText(str(receiver["name"]))
        self.resolution_edit.setCurrentText(str(receiver["resolution"]))
        self.h265_check.setChecked(bool(receiver["allow_h265"]))
        self.fps_spin.setValue(int(receiver["max_fps"]))
        self.audio_check.setChecked(bool(receiver["play_audio"]))
        self.debug_check.setChecked(bool(receiver["debug_output"]))
        self.capture_check.setChecked(bool(receiver["capture_stream"]))
        self.mouse_sensitivity_spin.setValue(
            max(0.10, min(5.00, float(input_settings.get("mouse_sensitivity", 1.0))))
        )
        self.wheel_sensitivity_spin.setValue(
            max(0.10, min(10.00, float(input_settings.get("wheel_sensitivity", 1.0))))
        )
        self._hotkeys = self._sanitize_hotkeys(input_settings.get("hotkeys"))
        self._rebuild_hotkey_lookup()
        self.config_store.data.setdefault("input", {})["hotkeys"] = dict(
            self._hotkeys
        )

        self.smooth_scale_check.setChecked(bool(display["smooth_scaling"]))
        self.canvas.set_smooth_scaling(self.smooth_scale_check.isChecked())
        self.match_aspect_check.setChecked(bool(display["match_phone_aspect"]))
        self.av_offset_spin.setValue(int(display["av_offset_ms"]))
        self.fixed_height_on_rotate_check.setChecked(
            bool(display["keep_height_on_rotation"])
        )
        mode_value = int(receiver["mode"])
        mode = LatencyMode(mode_value) if mode_value in (0, 1) else LatencyMode.LOW
        self.mode_combo.setCurrentIndex(max(self.mode_combo.findData(mode), 0))

        percent = max(
            self.zoom_slider.minimum(),
            min(self.zoom_slider.maximum(), int(display["zoom_percent"])),
        )
        self.zoom_slider.blockSignals(True)
        self.zoom_slider.setValue(percent)
        self.zoom_slider.blockSignals(False)
        if bool(display["fit_to_window"]):
            self._set_fit()
        else:
            self._on_zoom_slider(percent)

        width = max(self.minimumWidth(), int(main_window["width"]))
        height = max(self.minimumHeight(), int(main_window["height"]))
        x = main_window.get("x")
        y = main_window.get("y")
        if isinstance(x, int) and isinstance(y, int):
            self.setGeometry(x, y, width, height)
        else:
            self.resize(width, height)
        self._restore_maximized = bool(main_window["maximized"])

        self._sidebar_sizes = self._two_sizes(
            main_window.get("main_splitter_sizes"), [380, 1120]
        )
        self.splitter.setSizes(self._sidebar_sizes)
        self.left_splitter.setSizes(
            self._two_sizes(
                main_window.get("sidebar_splitter_sizes"), [560, 300]
            )
        )

        status_width = min(480, max(400, int(status_window["width"])))
        status_height = min(320, max(260, int(status_window["height"])))
        status_x = status_window.get("x")
        status_y = status_window.get("y")
        if isinstance(status_x, int) and isinstance(status_y, int):
            self.song_status_window.setGeometry(
                status_x, status_y, status_width, status_height
            )
        else:
            self.song_status_window.resize(status_width, status_height)

        if bool(main_window["sidebar_collapsed"]):
            self._restore_sidebar_collapsed()

        self._position_capture_hint()
        self.config_store.save()


    def _save_settings(self) -> None:
        config = self.config_store.data
        config["paths"] = {
            "receiver_executable": self.exe_edit.text().strip(),
            "msys2_directory": self.msys_edit.text().strip(),
            "wsl_distribution": self.wsl_distro_combo.currentText().strip() or "IMFW",
            "song_database": str(config["paths"]["song_database"]),
            "screenshot_directory": str(self._screenshot_directory()),
        }
        config["receiver"] = {
            "name": self.name_edit.text().strip() or "IMFW",
            "resolution": self.resolution_edit.currentText().strip(),
            "mode": int(self.mode_combo.currentData()),
            "max_fps": self.fps_spin.value(),
            "allow_h265": self.h265_check.isChecked(),
            "play_audio": self.audio_check.isChecked(),
            "debug_output": self.debug_check.isChecked(),
            "capture_stream": self.capture_check.isChecked(),
        }
        config["input"] = {
            "mouse_sensitivity": self.mouse_sensitivity_spin.value(),
            "wheel_sensitivity": self.wheel_sensitivity_spin.value(),
            "hotkeys": dict(self._hotkeys),
        }
        config["display"] = {
            "smooth_scaling": self.smooth_scale_check.isChecked(),
            "match_phone_aspect": self.match_aspect_check.isChecked(),
            "keep_height_on_rotation": self.fixed_height_on_rotate_check.isChecked(),
            "av_offset_ms": self.av_offset_spin.value(),
            "fit_to_window": self._fit_mode,
            "zoom_percent": self.zoom_slider.value(),
        }

        geometry = self.normalGeometry() if self.isMaximized() else self.geometry()
        main_splitter_sizes = (
            self._sidebar_sizes
            if not self.sidebar.isVisible() and self._sidebar_sizes
            else self.splitter.sizes()
        )
        main_window = {
            "x": geometry.x(),
            "y": geometry.y(),
            "width": geometry.width(),
            "height": geometry.height(),
            "maximized": self.isMaximized(),
            "sidebar_collapsed": not self.sidebar.isVisible(),
            "main_splitter_sizes": main_splitter_sizes,
            "sidebar_splitter_sizes": self.left_splitter.sizes(),
        }

        status_geometry = self.song_status_window.geometry()
        previous_status = dict(config["windows"]["song_status"])
        status_window = {
            "x": (
                status_geometry.x()
                if self._song_status_opened
                else previous_status.get("x")
            ),
            "y": (
                status_geometry.y()
                if self._song_status_opened
                else previous_status.get("y")
            ),
            "width": status_geometry.width(),
            "height": status_geometry.height(),
        }
        config["windows"] = {
            "main": main_window,
            "song_status": status_window,
        }
        self.config_store.save()

    def apply_saved_window_state(self) -> None:
        if self._restore_maximized:
            self.showMaximized()

    @staticmethod
    def _sanitize_hotkeys(value: object) -> dict[str, str]:
        raw = dict(value) if isinstance(value, dict) else {}
        if raw and all(
            _portable_hotkey(raw.get(action, "")).upper() == shortcut.upper()
            for action, shortcut in _LEGACY_MEDIA_HOTKEY_DEFAULTS.items()
        ):
            for action in _LEGACY_MEDIA_HOTKEY_DEFAULTS:
                raw[action] = _DEFAULT_HOTKEYS[action]
        result: dict[str, str] = {}
        used: set[str] = set()
        for action, _label_text in _HOTKEY_ACTIONS:
            candidate = raw.get(action, _DEFAULT_HOTKEYS[action])
            normalized, error = _validate_local_hotkey(candidate)
            if error is not None:
                normalized = _DEFAULT_HOTKEYS[action]
            upper = normalized.upper() if normalized else ""
            if upper and upper in used:
                fallback = _DEFAULT_HOTKEYS[action]
                fallback_upper = fallback.upper()
                if fallback_upper not in used:
                    normalized = fallback
                    upper = fallback_upper
                else:
                    normalized = ""
                    upper = ""
            if upper:
                used.add(upper)
            result[action] = normalized
        return result

    def _rebuild_hotkey_lookup(self) -> None:
        self._hotkey_lookup = {
            shortcut.upper(): action
            for action, shortcut in self._hotkeys.items()
            if shortcut
        }

    def _open_hotkey_settings(self) -> None:
        self._release_mouse_capture(restore_position=True)
        dialog = HotkeySettingsDialog(self._hotkeys, self)
        self._hotkey_dialog_active = True
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self._hotkey_dialog_active = False
        if not accepted:
            return
        self._hotkeys = dialog.hotkeys()
        self._rebuild_hotkey_lookup()
        self._save_settings()
        self.statusBar().showMessage("Hotkey settings saved")

    def _toggle_song_status(self) -> None:
        if self.song_status_window.isVisible():
            self.song_status_window.hide()
            self.statusBar().showMessage("Song Status hidden")
        else:
            self._open_song_status()
            self.statusBar().showMessage("Song Status opened")

    def _run_hotkey_action(self, action: str) -> None:
        self._keyboard_sequence += 1
        tag = f"hotkey:{action}:{self._keyboard_sequence}"
        trace("hotkey", f"trigger action={action} tag={tag}")

        if action == "screenshot":
            self._take_screenshot()
        elif action == "zoom_in":
            self._zoom_by_step(1)
        elif action == "zoom_out":
            self._zoom_by_step(-1)
        elif action == "mute":
            self.ble_backend.consumer("mute", tag=tag)
            self.statusBar().showMessage("Mute")
        elif action == "volume_down":
            self.ble_backend.consumer("volume_down", tag=tag)
            self.statusBar().showMessage("Volume Down")
        elif action == "volume_up":
            self.ble_backend.consumer("volume_up", tag=tag)
            self.statusBar().showMessage("Volume Up")
        elif action == "previous_track":
            self.song_status_service.previous_track()
            self.statusBar().showMessage("Previous Track")
        elif action == "skip_backward":
            self.song_status_service.skip_backward()
            self.statusBar().showMessage("Rewind")
        elif action == "toggle_play_pause":
            self.song_status_service.toggle_play_pause()
            self.statusBar().showMessage("Play / Pause")
        elif action == "skip_forward":
            self.song_status_service.skip_forward()
            self.statusBar().showMessage("Fast Forward")
        elif action == "next_track":
            self.song_status_service.next_track()
            self.statusBar().showMessage("Next Track")
        elif action == "toggle_song_status":
            self._toggle_song_status()

    # -------------------------------------------------------------- browse
    def _open_song_status(self) -> None:
        self._song_status_opened = True
        self.song_status_window.show()
        self.song_status_window.raise_()
        self.song_status_window.activateWindow()

    def _on_ble_connection_changed(self, connected: bool) -> None:
        self._set_backend_dot_connected(connected)
        if connected:
            self.backend_status_dot.setToolTip(
                "BLE backend connected (HID input subscriptions ready)"
            )
        else:
            self.backend_status_dot.setToolTip(
                "BLE backend disconnected or HID subscriptions not ready"
            )
        if not connected:
            self._release_mouse_capture(restore_position=True)
        self._update_capture_hint()

    def _set_backend_dot_connected(self, connected: bool) -> None:
        self._set_backend_dot_style(self.backend_status_dot, connected)

    @staticmethod
    def _set_backend_dot_style(dot: QLabel, connected: bool) -> None:
        # Qt stylesheets match dynamic properties as strings, not Python bools.
        dot.setProperty("connected", "true" if connected else "false")
        color = "#22c55e" if connected else "#9ca3af"
        dot.setStyleSheet(
            "min-width: 10px; max-width: 10px; min-height: 10px; max-height: 10px;"
            f"border-radius: 5px; background: {color};"
        )
        dot.style().unpolish(dot)
        dot.style().polish(dot)

    def _can_capture_mouse(self) -> bool:
        return (
            self.host.running
            and self.ble_backend.connected
            and not self.get_phone_view_global_rect().isEmpty()
        )

    def _position_capture_hint(self) -> None:
        # Kept as a no-op because older resize paths still call this helper.
        # Capture guidance now lives in the status bar and never overlays video.
        return

    def _update_capture_hint(self) -> None:
        label = getattr(self, "capture_status_label", None)
        capture = getattr(self, "mouse_capture", None)
        if label is None or capture is None:
            return
        if capture.captured:
            label.setText("Mouse and keyboard captured · Press Esc to release")
            label.setVisible(True)
        elif self._can_capture_mouse():
            label.setText("Click the phone picture to capture mouse and keyboard")
            label.setVisible(True)
        else:
            label.clear()
            label.setVisible(False)

    def _begin_mouse_capture(self) -> bool:
        if not self._can_capture_mouse():
            if not self.ble_backend.connected:
                self.statusBar().showMessage(
                    "BLE keyboard and mouse are not connected yet."
                )
            elif not self.host.running:
                self.statusBar().showMessage("Start the AirPlay receiver first.")
            else:
                self.statusBar().showMessage("No AirPlay picture is available yet.")
            return False
        self._reset_mouse_stream()
        # Remove any keyboard-focus/pressed visual left on sidebar buttons before
        # the hidden cursor is grabbed by the phone viewport.
        focused = QApplication.focusWidget()
        if focused is not None and focused is not self.video_scroll.viewport():
            focused.clearFocus()
        self.video_scroll.viewport().setFocus(Qt.FocusReason.MouseFocusReason)
        trace(
            "input-capture",
            "capture requested "
            f"phone_rect={self.get_phone_view_global_rect().x()},"
            f"{self.get_phone_view_global_rect().y()},"
            f"{self.get_phone_view_global_rect().width()}x"
            f"{self.get_phone_view_global_rect().height()} "
            f"ble_connected={self.ble_backend.connected}",
        )
        if not self.mouse_capture.capture():
            QMessageBox.warning(
                self,
                "Mouse capture unavailable",
                "Windows Raw Input could not be initialized for this window.",
            )
            return False
        self.video_scroll.viewport().setFocus(
            Qt.FocusReason.MouseFocusReason
        )
        self.statusBar().showMessage(
            "Mouse and keyboard captured · Press Esc to release"
        )
        return True

    def _release_mouse_capture(self, *, restore_position: bool = True) -> None:
        was_captured = self.mouse_capture.captured
        buttons_were_down = bool(self._mouse_buttons)
        self._reset_mouse_stream()
        if buttons_were_down and self.ble_backend.connected:
            self._keyboard_sequence += 1
            self.ble_backend.mouse_report(
                0,
                0,
                0,
                0,
                tag=f"mouse:release:{self._keyboard_sequence}",
            )
        self.mouse_capture.release(restore_position=restore_position)
        if was_captured:
            self.statusBar().showMessage("Mouse capture released")
        self._update_capture_hint()

    def _reset_mouse_stream(self) -> None:
        self._mouse_pending_x = 0.0
        self._mouse_pending_y = 0.0
        self._mouse_pending_wheel = 0.0
        self._mouse_buttons = 0
        self._mouse_report_dirty = False

    def _on_mouse_capture_changed(self, captured: bool) -> None:
        self._update_capture_hint()
        if captured:
            self.statusBar().showMessage("Input capture active")

    def _on_raw_mouse_delta(self, dx: int, dy: int) -> None:
        if not self.mouse_capture.captured:
            return
        self._mouse_input_events += 1
        if self._mouse_input_events <= 5 or self._mouse_input_events % 250 == 0:
            trace(
                "input-capture",
                f"ui delta#{self._mouse_input_events} dx={int(dx)} dy={int(dy)}",
            )
        sensitivity = self.mouse_sensitivity_spin.value()
        self._mouse_pending_x = max(
            -_MAX_PENDING_MOUSE,
            min(_MAX_PENDING_MOUSE, self._mouse_pending_x + dx * sensitivity),
        )
        self._mouse_pending_y = max(
            -_MAX_PENDING_MOUSE,
            min(_MAX_PENDING_MOUSE, self._mouse_pending_y + dy * sensitivity),
        )
        # The precise send timer coalesces movement to the BLE report rate.
        # Do not enqueue one Qt callback per hardware delta.

    def _on_raw_mouse_button(self, mask: int, down: bool) -> None:
        if not self.mouse_capture.captured:
            return
        if down:
            self._mouse_buttons |= int(mask) & 7
        else:
            self._mouse_buttons &= ~(int(mask) & 7)
        self._mouse_report_dirty = True

    def _on_raw_mouse_wheel(self, ticks: int, horizontal: bool) -> None:
        if not self.mouse_capture.captured:
            return
        sensitivity = self.wheel_sensitivity_spin.value()
        if horizontal:
            self._mouse_pending_x = max(
                -_MAX_PENDING_MOUSE,
                min(
                    _MAX_PENDING_MOUSE,
                    self._mouse_pending_x + ticks * 24 * sensitivity,
                ),
            )
        else:
            self._mouse_pending_wheel = max(
                -127.0,
                min(127.0, self._mouse_pending_wheel + ticks * sensitivity),
            )

    @staticmethod
    def _clamp_hid_delta(value: float) -> int:
        return max(-127, min(127, int(round(value))))

    def _flush_mouse_report(self) -> None:
        if (
            not self.mouse_capture.captured
            or not self.ble_backend.connected
            or self._mouse_report_in_flight
        ):
            return
        source_dx = self._clamp_hid_delta(self._mouse_pending_x)
        source_dy = self._clamp_hid_delta(self._mouse_pending_y)
        wheel = self._clamp_hid_delta(self._mouse_pending_wheel)
        if not (source_dx or source_dy or wheel or self._mouse_report_dirty):
            return

        self._mouse_pending_x -= source_dx
        self._mouse_pending_y -= source_dy
        self._mouse_pending_wheel -= wheel
        if self._phone_axes_swapped:
            dx, dy = source_dy, source_dx
        else:
            dx, dy = source_dx, source_dy
        self._mouse_report_dirty = False
        self._mouse_report_in_flight = True
        self._keyboard_sequence += 1
        self._mouse_reports_sent += 1
        tag = f"mouse:stream:{self._keyboard_sequence}"
        if self._mouse_reports_sent <= 5 or self._mouse_reports_sent % 250 == 0:
            trace(
                "input-capture",
                f"send report#{self._mouse_reports_sent} buttons={self._mouse_buttons} "
                f"dx={dx} dy={dy} wheel={wheel} "
                f"axes_swapped={self._phone_axes_swapped}",
            )

        def done(_result: object) -> None:
            self._mouse_report_in_flight = False
            if self._mouse_reports_sent <= 5:
                trace("input-capture", f"report acknowledged tag={tag}")

        def failed(_message: str) -> None:
            # Deliberately do not replay old movement. Real-time control should
            # drop stale deltas instead of making the phone cursor trail behind.
            self._mouse_report_in_flight = False
            trace("input-capture", f"report failed tag={tag}: {_message}")
            if not self.ble_backend.connected:
                self._release_mouse_capture(restore_position=True)

        self.ble_backend.mouse_report(
            self._mouse_buttons,
            dx,
            dy,
            wheel,
            tag=tag,
            on_success=done,
            on_error=failed,
        )

    @staticmethod
    def _key_name_for_event(event: QEvent, *, backend: bool = False) -> str:
        key_map = {
            Qt.Key.Key_Return: "enter",
            Qt.Key.Key_Enter: "enter",
            Qt.Key.Key_Backspace: "backspace",
            Qt.Key.Key_Delete: "delete",
            Qt.Key.Key_Tab: "tab",
            Qt.Key.Key_Space: "space",
            Qt.Key.Key_Left: "left",
            Qt.Key.Key_Right: "right",
            Qt.Key.Key_Up: "up",
            Qt.Key.Key_Down: "down",
            Qt.Key.Key_Home: "home",
            Qt.Key.Key_End: "end",
            Qt.Key.Key_PageUp: "pageup",
            Qt.Key.Key_PageDown: "pagedown",
            Qt.Key.Key_Escape: "esc",
            Qt.Key.Key_Minus: "minus",
            Qt.Key.Key_Equal: "equal",
            Qt.Key.Key_BracketLeft: "leftbracket",
            Qt.Key.Key_BracketRight: "rightbracket",
            Qt.Key.Key_Backslash: "backslash",
            Qt.Key.Key_Semicolon: "semicolon",
            Qt.Key.Key_Apostrophe: "quote",
            Qt.Key.Key_QuoteLeft: "grave",
            Qt.Key.Key_Comma: "comma",
            Qt.Key.Key_Period: "dot",
            Qt.Key.Key_Slash: "slash",
        }
        for number in range(1, 13):
            key_map[getattr(Qt.Key, f"Key_F{number}")] = f"f{number}"

        key = event.key()
        key_name = key_map.get(key)
        if key_name:
            return key_name if backend else key_name.upper()
        if int(Qt.Key.Key_A) <= int(key) <= int(Qt.Key.Key_Z):
            name = chr(ord("A") + int(key) - int(Qt.Key.Key_A))
            return name.lower() if backend else name
        if int(Qt.Key.Key_0) <= int(key) <= int(Qt.Key.Key_9):
            return chr(ord("0") + int(key) - int(Qt.Key.Key_0))
        return ""

    def _event_hotkey(self, event: QEvent) -> str:
        key_name = self._key_name_for_event(event)
        if not key_name:
            try:
                sequence = QKeySequence(event.keyCombination())
                return sequence.toString(
                    QKeySequence.SequenceFormat.PortableText
                ).strip()
            except (AttributeError, TypeError, ValueError):
                return ""

        modifiers = event.modifiers()
        parts: list[str] = []
        for flag, label in (
            (Qt.KeyboardModifier.ControlModifier, "Ctrl"),
            (Qt.KeyboardModifier.AltModifier, "Alt"),
            (Qt.KeyboardModifier.ShiftModifier, "Shift"),
            (Qt.KeyboardModifier.MetaModifier, "Meta"),
        ):
            if modifiers & flag:
                parts.append(label)
        parts.append(key_name)
        return "+".join(parts)

    def _backend_combo_for_event(self, event: QEvent) -> str:
        key_name = self._key_name_for_event(event, backend=True)
        if not key_name:
            return ""
        modifiers = event.modifiers()
        parts: list[str] = []
        for flag, name in (
            (Qt.KeyboardModifier.ControlModifier, "ctrl"),
            (Qt.KeyboardModifier.ShiftModifier, "shift"),
            (Qt.KeyboardModifier.AltModifier, "alt"),
            (Qt.KeyboardModifier.MetaModifier, "gui"),
        ):
            if modifiers & flag:
                parts.append(name)
        parts.append(key_name)
        return "+".join(parts)

    def _matching_hotkey_action(self, event: QEvent) -> str | None:
        if self._hotkey_dialog_active:
            return None
        active = QApplication.activeWindow()
        if active not in (self, self.song_status_window):
            return None
        sequence = self._event_hotkey(event)
        if not sequence:
            return None
        return self._hotkey_lookup.get(sequence.upper())

    def _forward_key_event(self, event: QEvent) -> bool:
        modifiers = event.modifiers()
        ctrl_alt_meta = modifiers & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
        )

        # Ctrl/Alt/Meta combinations are forwarded as one HID combo. This is
        # intentionally evaluated only after local hotkey matching, so a bound
        # Ctrl+M is consumed by IMFW while an unbound/reserved Ctrl+C reaches the
        # phone normally.
        if ctrl_alt_meta:
            combo = self._backend_combo_for_event(event)
            if not combo:
                return True
            self._keyboard_sequence += 1
            self.ble_backend.combo(
                combo, tag=f"keyboard:combo:{self._keyboard_sequence}"
            )
            return True

        # Shift with a non-text key (for example Shift+F1) is also a true combo.
        text = event.text()
        if modifiers & Qt.KeyboardModifier.ShiftModifier and not (
            text and text.isprintable()
        ):
            combo = self._backend_combo_for_event(event)
            if not combo:
                return True
            self._keyboard_sequence += 1
            self.ble_backend.combo(
                combo, tag=f"keyboard:combo:{self._keyboard_sequence}"
            )
            return True

        self._keyboard_sequence += 1
        if text and text.isprintable():
            self.ble_backend.text(
                text, tag=f"keyboard:text:{self._keyboard_sequence}"
            )
            return True

        key_name = self._key_name_for_event(event, backend=True)
        if key_name:
            self.ble_backend.key(
                key_name, tag=f"keyboard:key:{self._keyboard_sequence}"
            )
            return True
        return False

    @staticmethod
    def _list_wsl_distros() -> list[str]:
        if sys.platform != "win32":
            return []
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            completed = subprocess.run(
                ["wsl.exe", "--list", "--quiet"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=8,
                creationflags=creationflags,
            )
            data = completed.stdout or b""
            if b"\x00" in data:
                text = data.decode("utf-16-le", errors="replace")
            else:
                text = data.decode("utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError):
            return []

        result: list[str] = []
        for line in text.replace("\ufeff", "").replace("\x00", "").splitlines():
            name = line.strip()
            if name and name not in result:
                result.append(name)
        if "IMFW" in result:
            result.remove("IMFW")
            result.insert(0, "IMFW")
        return result

    def _wsl_backend_script_path(self) -> Path:
        candidates = (
            self.project_dir / "tools" / "start_wsl_backend.ps1",
            self.project_dir / "start_wsl_backend.ps1",
        )
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return candidates[0]

    def _start_wsl_backend(self) -> None:
        if self._wsl_backend_starting:
            return

        distro = self.wsl_distro_combo.currentText().strip()
        if not distro:
            self.statusBar().showMessage("Select a WSL distribution first")
            self._append_log("WSL backend was not started: no distribution selected")
            return

        script_path = self._wsl_backend_script_path()
        if not script_path.is_file():
            self.statusBar().showMessage("WSL backend startup script was not found")
            self._append_log(f"WSL backend script not found: {script_path}")
            return

        self._save_settings()
        diagnostics_dir = log_path().parent
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
        backend_log = diagnostics_dir / "ble_backend.log"
        runtime_log = diagnostics_dir / "wsl_backend_runtime.log"

        command = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-LogPath",
            str(backend_log),
            "-RuntimeLogPath",
            str(runtime_log),
            "-Token",
            self._ble_token,
            "-Distro",
            distro,
        ]

        self._wsl_backend_starting = True
        self.start_wsl_backend_button.setEnabled(False)
        self.start_wsl_backend_button.setText("Starting WSL Backend…")
        self.statusBar().showMessage(f"Starting WSL backend in {distro}…")
        self._append_log(
            f"Starting WSL backend in {distro}; runtime log: {runtime_log}"
        )
        trace("wsl-backend", f"launch requested distro={distro} runtime_log={runtime_log}")

        def launch() -> None:
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                completed = subprocess.run(
                    command,
                    cwd=str(self.project_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    check=False,
                    timeout=180,
                    creationflags=creationflags,
                )
                output = (completed.stdout or b"").decode(
                    "utf-8", errors="replace"
                ).strip()
                detail = output or f"PowerShell exited with code {completed.returncode}"
                self.wsl_backend_launch_finished.emit(
                    completed.returncode == 0, detail
                )
            except subprocess.TimeoutExpired:
                self.wsl_backend_launch_finished.emit(
                    False, "WSL backend startup timed out"
                )
            except OSError as exc:
                self.wsl_backend_launch_finished.emit(False, str(exc))

        threading.Thread(
            target=launch,
            name="wsl-backend-launch",
            daemon=True,
        ).start()

    def _on_wsl_backend_launch_finished(self, success: bool, detail: str) -> None:
        self._wsl_backend_starting = False
        self.start_wsl_backend_button.setEnabled(True)
        self.start_wsl_backend_button.setText("Start WSL Backend")
        if success:
            self.statusBar().showMessage("WSL backend started")
            self._append_log("WSL backend startup completed")
            trace("wsl-backend", "startup completed")
            return

        message = detail.strip() or "Unknown startup error"
        self.statusBar().showMessage("WSL backend failed to start")
        self._append_log(f"WSL backend startup failed: {message}")
        trace("wsl-backend", f"startup failed: {message}")

    def _browse_receiver(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select uxplay_receiver.exe",
            self.exe_edit.text(),
            "Executable (*.exe);;All files (*)",
        )
        if path:
            self.exe_edit.setText(path)

    def _browse_msys(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self,
            "Select MSYS2 install directory (with ucrt64/mingw64/bin)",
            self.msys_edit.text() or "C:/",
        )
        if path:
            self.msys_edit.setText(str(Path(path)))

    def _screenshot_directory(self) -> Path:
        raw = self.screenshot_dir_edit.text().strip()
        path = (
            Path(raw).expanduser()
            if raw
            else self.project_dir / "data" / "screenshots"
        )
        if not path.is_absolute():
            path = self.project_dir / path
        path = path.resolve()
        if self.screenshot_dir_edit.text() != str(path):
            self.screenshot_dir_edit.setText(str(path))
        return path

    def _browse_screenshot_dir(self) -> None:
        start_dir = str(self._screenshot_directory())
        path = QFileDialog.getExistingDirectory(
            self,
            "Select screenshot folder",
            start_dir,
        )
        if path:
            self.screenshot_dir_edit.setText(str(Path(path).resolve()))

    def _take_screenshot(self) -> None:
        image = self.canvas.capture_phone_image()
        if image is None or image.isNull():
            self.statusBar().showMessage("No phone frame available to screenshot")
            return

        directory = self._screenshot_directory()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "Screenshot", f"Unable to create folder:\n{exc}")
            return

        filename = f"screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]}.png"
        target = directory / filename
        if not image.save(str(target), "PNG"):
            QMessageBox.warning(self, "Screenshot", f"Failed to save image:\n{target}")
            return

        self.statusBar().showMessage(f"Screenshot saved: {target}")
        trace("gui", f"screenshot saved path={target}")

    def _set_diag_path(self, text: str) -> None:
        self.diag_label.setText(text)
        self.diag_label.setCursorPosition(0)

    def _open_diagnostics(self) -> None:
        folder = log_path().parent
        trace("gui", f"open diagnostics folder {folder}")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # ---------------------------------------------------------------- zoom
    def _set_fit(self) -> None:
        self._fit_mode = True
        self.video_scroll.setWidgetResizable(True)
        self.canvas.set_zoom(0.0)
        self.zoom_value_label.setText("Fit")
        self._schedule_phone_aspect()

    def _on_zoom_slider(self, value: int) -> None:
        self._fit_mode = False
        self.video_scroll.setWidgetResizable(False)
        self.canvas.set_zoom(value / 100.0)
        self.zoom_value_label.setText(f"{value}%")

    def _zoom_by_step(self, direction: int) -> None:
        base = 100 if self._fit_mode else self.zoom_slider.value()
        new_value = base + direction * 10
        new_value = max(self.zoom_slider.minimum(), min(self.zoom_slider.maximum(), new_value))
        if new_value == self.zoom_slider.value():
            # setValue won't emit valueChanged, so apply directly (e.g. leaving fit mode).
            self._on_zoom_slider(new_value)
        else:
            self.zoom_slider.setValue(new_value)

    # ------------------------------------------------------------- sidebar
    def _set_sidebar_visible(self, visible: bool) -> None:
        if visible:
            self.collapsed_rail.hide()
            self.sidebar.show()
        else:
            self.sidebar.hide()
            self.collapsed_rail.show()
        self.splitter.updateGeometry()
        layout = self.centralWidget().layout() if self.centralWidget() is not None else None
        if layout is not None:
            layout.invalidate()
            layout.activate()
        # Force the vacated sidebar area to be painted before Windows resizes
        # the top-level window. This prevents stale sidebar pixels from being
        # stretched into the video pane during collapse/expand.
        central = self.centralWidget()
        if central is not None:
            central.repaint()
        self.splitter.repaint()

    def _set_window_width_keep_right(self, width: int) -> None:
        """Set the client width once while keeping the window's right edge fixed."""
        old = self.geometry()
        width = max(self.minimumWidth(), int(width))
        screen = self.screen()
        available = screen.availableGeometry() if screen is not None else QRect()
        if available.isValid():
            width = min(width, available.width())
        right = old.x() + old.width()
        x = right - width
        if available.isValid():
            x = max(available.left(), min(x, available.right() - width + 1))
        self.setGeometry(x, old.y(), width, old.height())

    def _finish_sidebar_transition(self, target_video_size: QSize, request_id: int) -> None:
        if request_id != self._sidebar_request_id:
            return
        # Correct only the small layout-rounding difference after Qt has settled.
        # The right edge remains fixed, so the phone pane does not jump sideways.
        if not self.isMaximized() and not self.isFullScreen():
            current_width = self.video_scroll.viewport().width()
            correction = target_video_size.width() - current_width
            if abs(correction) > 2:
                self._set_window_width_keep_right(self.width() + correction)
        self._sidebar_transition = False
        central = self.centralWidget()
        if central is not None:
            central.updateGeometry()
            central.repaint()
        self.video_scroll.viewport().repaint()
        self.canvas.repaint()
        self.repaint()
        # A second paint on the next display tick clears any DWM resize copy
        # that survived the synchronous repaint above.
        QTimer.singleShot(16, self.repaint)
        self._position_capture_hint()

    def _collapse_sidebar(self) -> None:
        if not self.sidebar.isVisible() or self._sidebar_transition:
            return
        self._sidebar_transition = True
        self._sidebar_request_id += 1
        request_id = self._sidebar_request_id
        target_video_size = QSize(self.video_scroll.viewport().size())
        self._sidebar_sizes = self.splitter.sizes()

        sidebar_width = max(self.sidebar.width(), self._sidebar_sizes[0] if self._sidebar_sizes else 0)
        handle_width = self.splitter.handleWidth() if self.splitter.count() > 1 else 0
        rail_width = self.collapsed_rail.width()
        collapse_delta = max(0, sidebar_width + handle_width - rail_width)

        self._set_sidebar_visible(False)
        self.splitter.setSizes([0, max(1, self.splitter.width())])

        if not self.isMaximized() and not self.isFullScreen():
            old_width = self.width()
            self._set_window_width_keep_right(old_width - collapse_delta)
            self._sidebar_collapse_delta = max(0, old_width - self.width())
        else:
            self._sidebar_collapse_delta = collapse_delta

        QTimer.singleShot(0, lambda: self._finish_sidebar_transition(target_video_size, request_id))

    def _expand_sidebar(self) -> None:
        if self.sidebar.isVisible() or self._sidebar_transition:
            return
        self._sidebar_transition = True
        self._sidebar_request_id += 1
        request_id = self._sidebar_request_id
        target_video_size = QSize(self.video_scroll.viewport().size())

        sizes = self._sidebar_sizes
        sidebar_width = sizes[0] if sizes and sizes[0] > 50 else 380
        handle_width = self.splitter.handleWidth() if self.splitter.count() > 1 else 0
        rail_width = self.collapsed_rail.width()
        expand_delta = max(0, sidebar_width + handle_width - rail_width)

        self._set_sidebar_visible(True)
        self.splitter.setSizes(
            sizes if sizes and sizes[0] > 50 else [sidebar_width, max(400, self.splitter.width() - sidebar_width)]
        )

        if not self.isMaximized() and not self.isFullScreen():
            self._set_window_width_keep_right(self.width() + (self._sidebar_collapse_delta or expand_delta))

        QTimer.singleShot(0, lambda: self._finish_sidebar_transition(target_video_size, request_id))

    def _restore_sidebar_collapsed(self) -> None:
        # The saved geometry is already the collapsed width. Keep the stored
        # expanded splitter sizes so the sidebar can return to its last width.
        if not self._sidebar_sizes or self._sidebar_sizes[0] <= 50:
            self._sidebar_sizes = [380, max(400, self.width() - 380)]
        sidebar_width = self._sidebar_sizes[0]
        self._sidebar_collapse_delta = max(
            0,
            sidebar_width
            + self.splitter.handleWidth()
            - self.collapsed_rail.width(),
        )
        self._set_sidebar_visible(False)
        self.splitter.setSizes([0, max(1, self.splitter.width())])

    # -------------------------------------------------------- phone aspect
    @staticmethod
    def _orientation_for_size(width: int, height: int) -> int:
        if width > height:
            return 1
        if height > width:
            return -1
        return 0

    def _schedule_phone_aspect(self, delay_ms: int = 0) -> None:
        self._aspect_request_id += 1
        request_id = self._aspect_request_id

        def apply_if_current() -> None:
            if request_id == self._aspect_request_id:
                self._apply_phone_aspect()

        QTimer.singleShot(max(0, int(delay_ms)), apply_if_current)

    def _on_source_size(
        self,
        width: int,
        height: int,
        previous_phone_width: int,
        previous_phone_height: int,
    ) -> None:
        previous_orientation = self._phone_orientation
        new_orientation = self._orientation_for_size(width, height)
        self._phone_aspect = (width / height) if (width > 0 and height > 0) else 0.0
        if new_orientation:
            self._phone_orientation = new_orientation
            axes_swapped = new_orientation > 0
            if axes_swapped != self._phone_axes_swapped:
                self._phone_axes_swapped = axes_swapped
                trace(
                    "input-capture",
                    f"phone orientation changed; axes_swapped={axes_swapped} "
                    f"source={width}x{height}",
                )

        rotated = bool(
            previous_orientation
            and new_orientation
            and previous_orientation != new_orientation
        )
        if not self.match_aspect_check.isChecked() or not self._fit_mode:
            return

        if rotated:
            if self.fixed_height_on_rotate_check.isChecked():
                trace("gui-layout", "phone rotated; keep application height fixed")
                self._schedule_phone_aspect(10)
                return
            if previous_phone_width > 0 and previous_phone_height > 0:
                target = QSize(previous_phone_height, previous_phone_width)
                trace(
                    "gui-layout",
                    "phone rotated; preserve rendered phone size "
                    f"target={target.width()}x{target.height()}",
                )
                self._rotation_request_id += 1
                request_id = self._rotation_request_id
                self._rotation_resize_active = True
                QTimer.singleShot(
                    0,
                    lambda target=QSize(target), request_id=request_id: self._resize_video_viewport_to(
                        target, request_id, False
                    ),
                )
                return

        self._schedule_phone_aspect(10)

    def _on_match_aspect_toggled(self, enabled: bool) -> None:
        if enabled:
            self._schedule_phone_aspect()

    def _apply_phone_aspect(self) -> None:
        """Resize the window width so the fitted video pane matches the phone."""
        if self._applying_aspect or self._rotation_resize_active or self._sidebar_transition:
            return
        if not self.match_aspect_check.isChecked():
            return
        if not self._phone_aspect or not self._fit_mode:
            return
        if self.isMaximized() or self.isFullScreen():
            return
        viewport = self.video_scroll.viewport()
        pane_h = viewport.height()
        pane_w = viewport.width()
        if pane_h <= 40 or pane_w <= 0:
            return
        target_w = int(round(pane_h * self._phone_aspect))
        delta = target_w - pane_w
        if abs(delta) < 6:
            return
        new_width = max(self.minimumWidth(), self.width() + delta)
        screen = self.screen()
        if screen is not None:
            new_width = min(new_width, screen.availableGeometry().width())
        if new_width != self.width():
            self._applying_aspect = True
            try:
                self.resize(new_width, self.height())
            finally:
                self._applying_aspect = False

    def _resize_video_viewport_to(
        self, target: QSize, request_id: int, correction_pass: bool
    ) -> None:
        """Resize once per event-loop turn to preserve phone edge lengths.

        A single delayed correction replaces the previous chain of immediate
        resize calls, which could make Windows and Qt repeatedly relayout while
        high-resolution frames were being painted.
        """
        if request_id != self._rotation_request_id:
            return
        if self._applying_aspect or not target.isValid():
            self._rotation_resize_active = False
            return
        if self.isMaximized() or self.isFullScreen() or not self._fit_mode:
            self._rotation_resize_active = False
            return

        viewport = self.video_scroll.viewport()
        current = viewport.size()
        delta_w = target.width() - current.width()
        delta_h = target.height() - current.height()
        tolerance = 3 if correction_pass else 1
        if abs(delta_w) <= tolerance and abs(delta_h) <= tolerance:
            self._rotation_resize_active = False
            return

        old_frame = self.frameGeometry()
        old_center = old_frame.center()
        requested_w = max(self.minimumWidth(), self.width() + delta_w)
        requested_h = max(self.minimumHeight(), self.height() + delta_h)

        screen = self.screen()
        available = screen.availableGeometry() if screen is not None else QRect()
        if available.isValid():
            frame_extra_w = max(0, old_frame.width() - self.width())
            frame_extra_h = max(0, old_frame.height() - self.height())
            requested_w = min(requested_w, max(self.minimumWidth(), available.width() - frame_extra_w))
            requested_h = min(requested_h, max(self.minimumHeight(), available.height() - frame_extra_h))

        self._applying_aspect = True
        self.setUpdatesEnabled(False)
        try:
            # One native geometry operation avoids a resize-then-move repaint.
            frame_width = requested_w + max(0, old_frame.width() - self.width())
            frame_height = requested_h + max(0, old_frame.height() - self.height())
            new_left = old_center.x() - frame_width // 2
            new_top = old_center.y() - frame_height // 2
            if available.isValid():
                new_left = max(available.left(), min(new_left, available.right() - frame_width + 1))
                new_top = max(available.top(), min(new_top, available.bottom() - frame_height + 1))
            self.setGeometry(new_left, new_top, requested_w, requested_h)
        finally:
            self.setUpdatesEnabled(True)
            self.update()
            self._applying_aspect = False

        if not correction_pass:
            QTimer.singleShot(
                35,
                lambda target=QSize(target), request_id=request_id: self._resize_video_viewport_to(
                    target, request_id, True
                ),
            )
        else:
            self._rotation_resize_active = False

    # --------------------------------------------------- phone hit testing
    @staticmethod
    def _global_widget_rect(widget: QWidget) -> QRect:
        return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())

    def get_phone_view_global_rect(self) -> QRect:
        """Return the visible phone-image rectangle in global coordinates.

        Black bars are excluded. In manual zoom mode, the result is clipped to
        the currently visible scroll-area viewport.
        """
        content = self.canvas.phone_content_rect()
        if content.isEmpty():
            return QRect()
        global_rect = QRect(self.canvas.mapToGlobal(content.topLeft()), content.size())
        return global_rect.intersected(self._global_widget_rect(self.video_scroll.viewport()))

    def get_phone_view_rect(self, relative_to: QWidget | None = None) -> QRect:
        """Return the visible phone-image rect relative to a widget.

        ``relative_to`` defaults to the main window. The returned rectangle never
        includes letterbox or pillarbox pixels.
        """
        global_rect = self.get_phone_view_global_rect()
        if global_rect.isEmpty():
            return QRect()
        target = relative_to or self
        return QRect(target.mapFromGlobal(global_rect.topLeft()), global_rect.size())

    def is_point_over_phone(
        self, point: QPoint, relative_to: QWidget | None = None
    ) -> bool:
        """Return True when point is over real, currently visible phone pixels.

        ``point`` is interpreted in ``relative_to`` coordinates, or main-window
        coordinates when ``relative_to`` is omitted.
        """
        return self.get_phone_view_rect(relative_to).contains(point)

    def is_mouse_over_phone(self) -> bool:
        """Return True when the system cursor is over the phone image, not bars."""
        return self.get_phone_view_global_rect().contains(QCursor.pos())

    def is_phone_view_focused(self) -> bool:
        """Return whether the last active in-app click targeted the phone image.

        A click on the control panel, collapsed rail, scroll bars, or black bars
        clears this state. Deactivating the application clears it as well.
        """
        capture = getattr(self, "mouse_capture", None)
        return bool(self.isActiveWindow() and capture is not None and capture.captured)

    def eventFilter(self, watched, event) -> bool:  # type: ignore[override]
        event_type = event.type()
        capture = getattr(self, "mouse_capture", None)

        # Qt can dispatch events while MainWindow is still being constructed or
        # while it is being torn down.  During those short windows the capture
        # controller may not exist, so fall back to normal Qt handling.
        if capture is None:
            return super().eventFilter(watched, event)

        if event_type in (
            QEvent.Type.ShortcutOverride,
            QEvent.Type.KeyPress,
        ):
            hotkey_action = self._matching_hotkey_action(event)
            if hotkey_action is not None:
                event.accept()
                if event_type == QEvent.Type.KeyPress and not event.isAutoRepeat():
                    self._run_hotkey_action(hotkey_action)
                return True

        if event_type == QEvent.Type.WindowDeactivate:
            self._release_mouse_capture(restore_position=True)

        if watched in (self.video_scroll.viewport(), self.canvas):
            if event_type == QEvent.Type.Resize:
                self._position_capture_hint()
                capture.reclip()
            elif event_type == QEvent.Type.MouseButtonPress:
                if capture.captured:
                    return True
                if event.button() == Qt.MouseButton.LeftButton:
                    try:
                        global_point = event.globalPosition().toPoint()
                    except AttributeError:
                        global_point = QCursor.pos()
                    if self.get_phone_view_global_rect().contains(global_point):
                        self._begin_mouse_capture()
                        return True
            elif capture.captured and event_type in (
                QEvent.Type.MouseMove,
                QEvent.Type.MouseButtonRelease,
                QEvent.Type.Wheel,
                QEvent.Type.MouseButtonDblClick,
            ):
                return True

        if capture.captured:
            if event_type == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event_type == QEvent.Type.KeyPress:
                if event.key() == Qt.Key.Key_Escape:
                    self._release_mouse_capture(restore_position=True)
                    return True
                if event.isAutoRepeat():
                    return True
                return self._forward_key_event(event)
            if event_type == QEvent.Type.KeyRelease:
                return True

        return super().eventFilter(watched, event)

    @staticmethod
    def _resolution_with_fps(value: str, fps: int) -> str:
        import re

        base = value.strip().split("@", 1)[0].strip()
        if not base:
            base = "1920x1080"
        if not re.fullmatch(r"\d{2,5}x\d{2,5}", base, re.IGNORECASE):
            raise ValueError(
                f"Invalid resolution '{value}'. Use a form such as 1920x1080@30."
            )
        return f"{base}@{max(5, min(60, int(fps)))}"

    @staticmethod
    def _rotation_safe_resolution(value: str) -> str:
        """Advertise the selected long edge in both orientations.

        AirPlay treats ``-s WxH`` as a fixed display bounding box. A portrait
        phone fitted into a landscape-only box such as 2560x1440 therefore
        becomes only about 664x1440. Advertising a square box using the larger
        selected edge preserves the requested detail in portrait and landscape.
        """
        base, separator, fps = value.partition("@")
        width_text, height_text = base.lower().split("x", 1)
        edge = max(int(width_text), int(height_text))
        return f"{edge}x{edge}{separator}{fps}" if separator else f"{edge}x{edge}"

    # -------------------------------------------------------------- runtime
    def _gui_heartbeat(self) -> None:
        self._heartbeat_count += 1
        arm_gui_watchdog(5.0)
        if self._heartbeat_count <= 5 or self._heartbeat_count % 10 == 0:
            trace("gui-heartbeat", f"alive count={self._heartbeat_count}")

    def _is_av_mode(self) -> bool:
        return LatencyMode(self.mode_combo.currentData()) == LatencyMode.AV

    def _pull_frame(self) -> None:
        now = time.time_ns()
        frame = self.host.take_latest_frame()
        if frame is not None:
            self._frame_queue.append((frame, now))
            # Bound memory if display falls far behind (raw frames are large).
            while len(self._frame_queue) > 32:
                self._frame_queue.popleft()

        if not self._frame_queue:
            return

        av_mode = self._is_av_mode()
        offset_ns = self.av_offset_spin.value() * 1_000_000
        show: RawFrame | None = None
        lead_ns = 0
        while self._frame_queue:
            candidate, arrival = self._frame_queue[0]
            if av_mode and candidate.pts_ns:
                due = candidate.pts_ns + offset_ns
                # Guard against a broken clock mapping: never hold a frame
                # more than 2 s, that would look like a freeze.
                if due > now and due - now <= 2_000_000_000:
                    break
            elif offset_ns > 0:
                # Low-latency mode: optional manual video delay for the case
                # where the audio chain lags behind the video chain.
                due = arrival + offset_ns
                if due > now:
                    break
            self._frame_queue.popleft()
            show = candidate  # newest due frame wins; older due frames drop
            lead_ns = (candidate.pts_ns + offset_ns - now) if candidate.pts_ns else 0

        if show is None:
            return
        try:
            self.canvas.set_raw_frame(show)
            self._update_capture_hint()
        except BaseException as exc:
            trace_exception("gui-frame", exc)
            self._append_log(f"Failed to display frame: {exc}")
            return
        if av_mode:
            self._av_sync_logged += 1
            if self._av_sync_logged <= 5 or self._av_sync_logged % 300 == 0:
                trace(
                    "gui-avsync",
                    f"displayed seq={show.seq} lead={lead_ns / 1e6:.1f}ms "
                    f"queued={len(self._frame_queue)}",
                )

    def _flush_process_logs(self) -> None:
        lines = self.host.take_process_logs(200)
        if lines:
            self.log_edit.appendPlainText("\n".join(lines))

    def _begin_receiver_stop(self) -> None:
        """Stop the native receiver outside the Qt GUI thread.

        ReceiverHost.stop() intentionally waits for a graceful native shutdown
        and then joins decoder/pipe threads.  That cleanup can take several
        seconds when the native process ignores SHUTDOWN, so calling it from a
        button handler freezes repainting and input.
        """
        if self._receiver_stop_in_progress:
            return

        self._receiver_stop_in_progress = True
        self.start_button.setEnabled(False)
        self.start_button.setText("Stopping receiver…")
        # This UI uses QMainWindow.statusBar(); there is no status_label.
        # Status text is informational only and must never prevent shutdown.
        try:
            self.statusBar().showMessage("Stopping receiver in the background…")
        except BaseException as exc:
            trace_exception("receiver-stop-status", exc)

        def worker() -> None:
            error: str | None = None
            try:
                self.host.stop()
            except BaseException as exc:
                trace_exception("receiver-stop-worker", exc)
                error = f"Failed to stop receiver: {exc}"
            self.receiver_stop_finished.emit(error)

        thread = threading.Thread(
            target=worker,
            name="receiver-stop-worker",
            daemon=True,
        )
        self._receiver_stop_thread = thread
        thread.start()

    def _on_receiver_stop_finished(self, error: object) -> None:
        self._receiver_stop_in_progress = False
        self._receiver_stop_thread = None
        self.start_button.setEnabled(True)
        self.start_button.setText(
            "Stop receiver" if self.host.running else "Start receiver"
        )
        self._set_start_button_role("danger" if self.host.running else "primary")
        if error:
            self.statusBar().showMessage("Receiver stop failed")
            self._show_error(str(error))
        elif not self.host.running:
            self.statusBar().showMessage("Stopped")

    def _stop_receiver_for_close(self) -> None:
        """Avoid racing application shutdown with an active stop worker."""
        thread = self._receiver_stop_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
            if thread.is_alive():
                trace("gui", "receiver stop worker still active during close")
            return
        self.host.stop()

    def _toggle_receiver(self) -> None:
        trace(
            "gui",
            f"toggle receiver; running={self.host.running} "
            f"stopping={self._receiver_stop_in_progress}",
        )
        if self._receiver_stop_in_progress:
            return
        if self.host.running:
            self._begin_receiver_stop()
            return
        try:
            selected_resolution = self._resolution_with_fps(
                self.resolution_edit.currentText(), self.fps_spin.value()
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid resolution", str(exc))
            return
        # Keep the editable preset text normalized while the receiver receives
        # a rotation-safe square bounding box derived from it.
        self.resolution_edit.setCurrentText(selected_resolution)
        advertised_resolution = self._rotation_safe_resolution(selected_resolution)
        self._selected_resolution = selected_resolution
        self._advertised_resolution = advertised_resolution
        self._save_settings()
        self._append_log(
            "Resolution: selected "
            f"{selected_resolution}; advertised {advertised_resolution} "
            "to preserve detail after phone rotation"
        )
        trace(
            "gui",
            f"resolution selected={selected_resolution} advertised={advertised_resolution}",
        )
        executable_text = self.exe_edit.text().strip()
        msys_text = self.msys_edit.text().strip()
        options = ReceiverOptions(
            executable=self.config_store.resolve_project_path(executable_text),
            name=self.name_edit.text().strip() or "IMFW",
            resolution=advertised_resolution,
            mode=LatencyMode(self.mode_combo.currentData()),
            allow_h265=self.h265_check.isChecked(),
            audio_enabled=self.audio_check.isChecked(),
            debug_console=self.debug_check.isChecked(),
            msys_path=(
                str(self.config_store.resolve_project_path(msys_text))
                if msys_text
                else ""
            ),
            max_fps=self.fps_spin.value(),
            pipeline_mode=PIPELINE_FULL,
            capture_stream=self.capture_check.isChecked(),
        )
        self.canvas.clear_frame("Starting AirPlay receiver…")
        self.host.start(options)

    def _mode_changed(self) -> None:
        # Frames held for PTS display belong to the previous mode's schedule.
        self._frame_queue.clear()
        if self.host.running:
            self.host.set_mode(LatencyMode(self.mode_combo.currentData()))

    def update_song_status(
        self,
        title: str,
        artist: str,
        album: str,
        *,
        count_as_play: bool = True,
    ) -> None:
        """Entry point for future receiver metadata integration."""
        self.song_status_window.update_song(
            title, artist, album, count_as_play=count_as_play
        )

    def _status_changed(self, text: str) -> None:
        trace("gui-slot", f"status={text}")
        self.statusBar().showMessage(text)

    def _append_log(self, text: str) -> None:
        self.log_edit.appendPlainText(text)

    def _client_changed(self, info: object) -> None:
        if not info:
            self._release_mouse_capture(restore_position=True)
            self._frame_queue.clear()
            self.host.clear_latest_frame()
            self.canvas.clear_frame()
            self.device_label.setText("Not connected")
            self.format_label.setText("—")
            self._phone_aspect = 0.0
            self._phone_orientation = 0
            self._phone_axes_swapped = False
            self._update_capture_hint()
            return
        data = dict(info)  # type: ignore[arg-type]
        display = data.get("name") or data.get("model") or "Unknown device"
        details = " / ".join(x for x in (data.get("model"), data.get("device_id")) if x)
        self.device_label.setText(f"{display} ({details})" if details else display)

    def _format_changed(self, fmt: VideoFormat) -> None:
        codec = "H.264" if fmt.codec == 0 else "H.265/HEVC"
        mode = "Low latency" if fmt.mode == 0 else "A/V sync"
        fps = f" @{fmt.fps}fps" if fmt.fps else ""
        rotation = f" / rot {fmt.rotation}°" if fmt.rotation else ""
        clarity = ""
        if max(fmt.width, fmt.height) <= 720:
            clarity = " · 720p source"
        elif max(fmt.width, fmt.height) <= 1080:
            clarity = " · 1080p source"
        else:
            clarity = " · high-resolution source"
        requested = self._selected_resolution or self.resolution_edit.currentText().strip()
        requested_base = requested.split("@", 1)[0] if requested else ""
        requested_text = f" · selected {requested_base}" if requested_base else ""
        advertised_base = self._advertised_resolution.split("@", 1)[0]
        advertised_text = f" · AirPlay max {advertised_base}" if advertised_base else ""
        orientation = "landscape" if fmt.width > fmt.height else "portrait"
        self.format_label.setText(
            f"{codec}  {fmt.width}×{fmt.height}{fps}{rotation} · {orientation} · "
            f"{mode}{clarity}{requested_text}{advertised_text}"
        )
        axes_swapped = fmt.rotation in (90, 270) or fmt.width > fmt.height
        if axes_swapped != self._phone_axes_swapped:
            self._phone_axes_swapped = axes_swapped
            trace(
                "input-capture",
                f"format orientation; axes_swapped={axes_swapped} "
                f"format={fmt.width}x{fmt.height} rotation={fmt.rotation}",
            )
        # width/height here are the phone's real screen size (the receiver sends
        # width_source/height_source from the AirPlay mirror stream). Use it as
        # the authoritative source for the "no black bars" aspect matching.
        if fmt.width > 0 and fmt.height > 0:
            self._phone_aspect = fmt.width / fmt.height
        index = self.mode_combo.findData(LatencyMode(fmt.mode)) if fmt.mode in (0, 1) else -1
        if index >= 0 and index != self.mode_combo.currentIndex():
            self.mode_combo.blockSignals(True)
            self.mode_combo.setCurrentIndex(index)
            self.mode_combo.blockSignals(False)

    def _statistics_changed(self, stats: object) -> None:
        data = dict(stats)  # type: ignore[arg-type]
        self.stats_label.setText(
            f"FPS {data.get('fps', 0):.1f}   ·   Decoded {data.get('decoded', 0)}"
            f"   ·   Dropped {data.get('dropped', 0)}   ·   Errors {data.get('errors', 0)}"
        )

    def _set_start_button_role(self, role: str) -> None:
        self.start_button.setObjectName(role)
        self.start_button.style().unpolish(self.start_button)
        self.start_button.style().polish(self.start_button)

    def _running_changed(self, running: bool) -> None:
        trace("gui-slot", f"running={running}")
        self.start_button.setText("Stop receiver" if running else "Start receiver")
        self._set_start_button_role("danger" if running else "primary")
        for widget in (
            self.exe_edit,
            self.browse_button,
            self.msys_edit,
            self.msys_browse_button,
            self.name_edit,
            self.resolution_edit,
            self.fps_spin,
            self.h265_check,
            self.audio_check,
            self.debug_check,
            self.capture_check,
        ):
            widget.setEnabled(not running)
        if running:
            self.ping_timer.start()
            # A short, precise tick both pulls decoded frames promptly (low
            # latency) and gives PTS-scheduled display ~8 ms accuracy in
            # A/V-sync mode. The tick is cheap when no frame is pending.
            self.frame_timer.setInterval(8)
            self.frame_timer.start()
            self._update_capture_hint()
        else:
            self.ping_timer.stop()
            self.frame_timer.stop()
            self._frame_queue.clear()
            self.canvas.clear_frame()
            self.device_label.setText("Not connected")
            self._phone_aspect = 0.0
            self._phone_orientation = 0
            self._release_mouse_capture(restore_position=True)
            self._update_capture_hint()

    def _show_error(self, message: str) -> None:
        trace("gui-slot", f"fatal_error={message}")
        QMessageBox.critical(self, "IMFW error", message)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._position_capture_hint()
        if hasattr(self, "mouse_capture"):
            self.mouse_capture.reclip()
        # Coalesce user-driven resize events. Internal rotation/sidebar geometry
        # changes are handled by their own one-shot correction paths.
        if (
            not self._applying_aspect
            and not self._rotation_resize_active
            and not self._sidebar_transition
            and self._phone_aspect
        ):
            self._schedule_phone_aspect(35)

    def closeEvent(self, event: QCloseEvent) -> None:
        trace("gui", "closeEvent begin")
        cleanup_steps = (
            ("release mouse capture", lambda: self._release_mouse_capture(restore_position=False)),
            ("close raw input", self.mouse_capture.close),
            ("save settings", self._save_settings),
            ("stop song status service", self.song_status_service.stop),
            ("stop AirPlay receiver", self._stop_receiver_for_close),
            ("close song database", self.song_database.close),
            # Stop the shared command worker before sending quit through a fresh
            # socket. This guarantees that no queued poll/input/media request can
            # be transmitted after the final backend quit command.
            ("stop BLE command worker", self.ble_backend.stop),
        )
        for label, action in cleanup_steps:
            try:
                action()
            except BaseException as exc:
                trace_exception(f"close-{label}", exc)

        # The backend quit request is intentionally the final backend command.
        # request_backend_quit() uses a fresh socket after the normal command
        # worker has stopped, so no command can race behind it.
        quit_ok, quit_detail = self.ble_backend.request_backend_quit(timeout=3.0)
        if not quit_ok:
            QMessageBox.warning(
                self,
                "Backend shutdown warning",
                "The backend may not have shut down correctly. "
                "Please check whether the Bluetooth adapter was detached.\n\n"
                f"Details: {quit_detail}",
            )
        trace("gui", "closeEvent end")
        event.accept()


def run_app(project_dir: Path) -> int:
    trace("gui", "QApplication create")
    # Stop Windows from throttling us (and our decoder child) to a crawl when
    # the window is unfocused or occluded, which otherwise freezes/smears video.
    for note in apply_high_performance_profile():
        trace("gui", note)
    app = QApplication(sys.argv)
    app.setApplicationName("IMFW")
    app.setApplicationDisplayName(f"IMFW {APP_VERSION}")
    app.setApplicationVersion(APP_VERSION)
    app.setStyleSheet(STYLESHEET)
    window = MainWindow(project_dir)
    window.show()
    window.apply_saved_window_state()
    trace("gui", "enter app.exec")
    result = app.exec()
    trace("gui", f"app.exec returned {result}")
    return result