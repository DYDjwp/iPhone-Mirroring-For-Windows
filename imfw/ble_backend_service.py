"""Async BLE backend client shared by Song Status and phone input control."""
from __future__ import annotations

from dataclasses import dataclass
import itertools
import queue
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal

_APP_DIR = Path(__file__).resolve().parent / "app"
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from imfw_ble_client import (  # noqa: E402
    DEFAULT_DEV_TOKEN,
    DEFAULT_HOST,
    DEFAULT_PORT,
    IMFWBleClient,
    IMFWBleError,
)


@dataclass(slots=True)
class BleTask:
    tag: str
    action: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]


def is_hid_input_ready(status: object) -> bool:
    """True when backend status reports all HID input subscriptions are active."""
    if not isinstance(status, dict):
        return False

    hid = dict(status.get("hid") or {})

    def _flag(name: str) -> bool:
        if name in hid:
            return bool(hid[name])
        return bool(status.get(name))

    return (
        _flag("mouse_report_notifying")
        and _flag("keyboard_notifying")
        and _flag("consumer_notifying")
        and _flag("input_subscription_ready")
    )


def _is_transport_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, OSError, TimeoutError)):
        return True
    message = str(exc).lower()
    return any(
        token in message
        for token in (
            "socket closed",
            "auth required",
            "refused",
            "not connected",
            "10061",
            "timed out",
            "timeout",
        )
    )


class BleBackendService(QObject):
    """GUI-facing BLE API. All socket I/O runs on one background thread."""

    connection_changed = Signal(bool)
    task_finished = Signal(str, object)
    task_failed = Signal(str, str)
    _connection_update_requested = Signal(bool)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str = DEFAULT_DEV_TOKEN,
        poll_ms: int = 2000,
    ) -> None:
        super().__init__(parent)
        self._host = host
        self._port = int(port)
        self._token = token
        self._connected = False
        self._poll_pending = False
        self._callbacks: dict[str, Callable[[object], None]] = {}
        self._error_callbacks: dict[str, Callable[[str], None]] = {}
        self._client = IMFWBleClient(self._host, self._port, self._token)

        # The currently deployed Linux backend exposes move/down/up/wheel, not a
        # single "mouse_report" TCP command. Track the left-button state here so
        # a combined Windows report can be translated into those supported calls.
        self._sent_mouse_buttons = 0

        self._task_sequence = itertools.count()
        self._tasks: queue.PriorityQueue[tuple[int, int, BleTask | None]] = (
            queue.PriorityQueue()
        )
        self._stop = threading.Event()
        self._worker = threading.Thread(
            target=self._worker_loop, name="ble-backend", daemon=True
        )
        self._worker.start()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(max(1000, int(poll_ms)))
        self._poll_timer.timeout.connect(self._schedule_poll)

        queued = Qt.ConnectionType.QueuedConnection
        self.task_finished.connect(self._on_task_finished, queued)
        self.task_failed.connect(self._on_task_failed, queued)
        self._connection_update_requested.connect(
            self._apply_connected_state, queued
        )

    @property
    def connected(self) -> bool:
        return self._connected

    def _client_is_connected(self) -> bool:
        value = getattr(self._client, "connected", None)
        if value is not None:
            return bool(value)
        return getattr(self._client, "sock", None) is not None

    def start(self) -> None:
        self._schedule_poll()
        self._poll_timer.start()

    def stop(self) -> None:
        self._poll_timer.stop()
        self._stop.set()
        self._tasks.put((-100, next(self._task_sequence), None))
        self._worker.join(timeout=2.0)
        self._client.close()
        self._sent_mouse_buttons = 0

    def enqueue(
        self,
        tag: str,
        action: str,
        *args: Any,
        on_success: Callable[[object], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> None:
        if on_success is not None:
            self._callbacks[tag] = on_success
        if on_error is not None:
            self._error_callbacks[tag] = on_error
        self._tasks.put(
            (
                self._task_priority(action),
                next(self._task_sequence),
                BleTask(tag, action, args, kwargs),
            )
        )

    @staticmethod
    def _task_priority(action: str) -> int:
        if action in {"mouse_report", "move", "down", "up", "click"}:
            return 0
        if action in {"key", "combo", "text"}:
            return 1
        if action == "corner":
            return 2
        if action in {"media_command", "consumer"}:
            return 5
        return 10

    def _schedule_poll(self) -> None:
        if self._poll_pending:
            return
        self._poll_pending = True
        self.enqueue("poll", "status")

    def corner(self, tag: str = "corner", **handlers: Any) -> None:
        self.enqueue(tag, "corner", **handlers)

    def move(self, dx: int, dy: int, tag: str = "move", **handlers: Any) -> None:
        self.enqueue(tag, "move", dx, dy, **handlers)

    def down(self, tag: str = "down", **handlers: Any) -> None:
        self.enqueue(tag, "down", **handlers)

    def up(self, tag: str = "up", **handlers: Any) -> None:
        self.enqueue(tag, "up", **handlers)

    def mouse_report(
        self,
        buttons: int,
        dx: int,
        dy: int,
        wheel: int,
        tag: str = "mouse_report",
        **handlers: Any,
    ) -> None:
        self.enqueue(tag, "mouse_report", buttons, dx, dy, wheel, **handlers)

    def key(self, key_name: str, tag: str = "key", **handlers: Any) -> None:
        self.enqueue(tag, "key", key_name, **handlers)

    def combo(self, keys: str, tag: str = "combo", **handlers: Any) -> None:
        self.enqueue(tag, "combo", keys, **handlers)

    def text(self, value: str, tag: str = "text", **handlers: Any) -> None:
        self.enqueue(tag, "text", value, **handlers)

    def consumer(
        self, usage: str, tag: str | None = None, **handlers: Any
    ) -> None:
        self.enqueue(tag or f"consumer:{usage}", "consumer", usage, **handlers)

    def ams_status(self, tag: str = "ams_status", **handlers: Any) -> None:
        self.enqueue(tag, "ams_status", **handlers)

    def media_command(
        self, action: str, tag: str | None = None, **handlers: Any
    ) -> None:
        self.enqueue(tag or f"media:{action}", "media_command", action, **handlers)

    def request_backend_quit(self, timeout: float = 3.0) -> tuple[bool, object]:
        """Send the final quit command over a fresh socket after stop()."""
        client = IMFWBleClient(
            self._host, self._port, self._token, timeout=float(timeout)
        )
        try:
            client.connect()
            result = client.shutdown()
            return True, result
        except Exception as exc:  # shutdown must report, not crash closeEvent
            return False, str(exc)
        finally:
            client.close()

    def _on_task_finished(self, tag: str, result: object) -> None:
        if tag == "poll":
            self._apply_connected_state(is_hid_input_ready(result))
        callback = self._callbacks.pop(tag, None)
        self._error_callbacks.pop(tag, None)
        if callback is not None:
            callback(result)

    def _on_task_failed(self, tag: str, message: str) -> None:
        if tag == "poll":
            self._apply_connected_state(False)
        error_cb = self._error_callbacks.pop(tag, None)
        callback = self._callbacks.pop(tag, None)
        if error_cb is not None:
            error_cb(message)
        elif callback is not None:
            callback(None)

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                _priority, _sequence, task = self._tasks.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                break
            self._run_task(task)

    def _ensure_socket(self) -> None:
        if not self._client_is_connected():
            self._client.connect()

    def _schedule_connected_update(self, connected: bool) -> None:
        self._connection_update_requested.emit(bool(connected))

    def _apply_connected_state(self, connected: bool) -> None:
        if self._connected == connected:
            return
        self._connected = connected
        self.connection_changed.emit(connected)

    def _mark_disconnected(self) -> None:
        self._client.close()
        self._sent_mouse_buttons = 0
        self._schedule_connected_update(False)

    def _run_task(self, task: BleTask) -> None:
        try:
            self._ensure_socket()
            result = self._dispatch(task)
            self.task_finished.emit(task.tag, result)
        except (
            IMFWBleError,
            RuntimeError,
            ConnectionError,
            OSError,
            TimeoutError,
            ValueError,
        ) as exc:
            if _is_transport_error(exc):
                self._mark_disconnected()
            self.task_failed.emit(task.tag, str(exc))
        finally:
            if task.tag == "poll":
                self._poll_pending = False

    def _dispatch_mouse_report(
        self, buttons: int, dx: int, dy: int, wheel: int
    ) -> dict[str, Any]:
        buttons = int(buttons) & 0x07
        dx = max(-127, min(127, int(dx)))
        dy = max(-127, min(127, int(dy)))
        wheel = max(-127, min(127, -int(wheel)))
        result: dict[str, Any] = {
            "buttons": buttons,
            "dx": dx,
            "dy": dy,
            "wheel": wheel,
        }

        wanted_left = bool(buttons & 0x01)
        sent_left = bool(self._sent_mouse_buttons & 0x01)
        if wanted_left != sent_left:
            result["button"] = (
                self._client.down() if wanted_left else self._client.up()
            )
            self._sent_mouse_buttons = (
                self._sent_mouse_buttons | 0x01
                if wanted_left
                else self._sent_mouse_buttons & ~0x01
            )

        # The Linux backend's move command uses its persistent button_state, so
        # movement while left-down still produces dragging.
        if dx or dy:
            result["move"] = self._client.move(dx, dy)
        if wheel:
            result["wheel_result"] = self._client.wheel(wheel)

        # Current backend protocol has only the primary button state. Preserve
        # left click/drag and explicitly report ignored extra buttons.
        ignored = buttons & 0x06
        if ignored:
            result["ignored_buttons"] = ignored
        return result

    def _dispatch(self, task: BleTask) -> dict[str, Any]:
        action = task.action
        args = task.args
        kwargs = task.kwargs
        if action == "status":
            return self._client.status()
        if action == "ams_status":
            return self._client.ams_status()
        if action == "ams_refresh":
            return self._client.ams_refresh()
        if action == "media_command":
            return self._client.media_command(str(args[0]))
        if action == "corner":
            return self._client.corner()
        if action == "mouse_report":
            return self._dispatch_mouse_report(
                int(args[0]), int(args[1]), int(args[2]), int(args[3])
            )
        if action == "move":
            return self._client.move(int(args[0]), int(args[1]))
        if action == "down":
            result = self._client.down()
            self._sent_mouse_buttons |= 0x01
            return result
        if action == "up":
            result = self._client.up()
            self._sent_mouse_buttons &= ~0x01
            return result
        if action == "click":
            return self._client.click(hold_ms=int(kwargs.get("hold_ms", 80)))
        if action == "key":
            return self._client.key(str(args[0]))
        if action == "combo":
            return self._client.combo(str(args[0]))
        if action == "text":
            return self._client.text(str(args[0]))
        if action == "consumer":
            return self._client.consumer(str(args[0]))
        raise ValueError(f"unsupported BLE action: {action}")