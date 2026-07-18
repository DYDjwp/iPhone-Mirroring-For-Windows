"""Poll BLE AMS state through the shared async backend service."""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QObject, QTimer, Signal

from .ble_backend_service import BleBackendService


@dataclass(slots=True)
class SongStatusSnapshot:
    title: str = ""
    artist: str = ""
    album: str = ""
    playback_state: str = "unknown"
    backend_connected: bool = False
    ams_ready: bool = False
    status_text: str = "BACKEND OFFLINE"


class SongStatusService(QObject):
    """Background AMS poller used exclusively by Song Status."""

    snapshot_changed = Signal(object)
    backend_error = Signal(str)

    def __init__(
        self,
        backend: BleBackendService,
        parent: QObject | None = None,
        *,
        poll_ms: int = 2000,
    ) -> None:
        super().__init__(parent)
        self._backend = backend
        self._snapshot = SongStatusSnapshot()
        self._poll_pending = False
        self._media_pending = False

        self._timer = QTimer(self)
        self._timer.setInterval(max(500, int(poll_ms)))
        self._timer.timeout.connect(self._poll_once)

        backend.connection_changed.connect(self._on_connection_changed)
        backend.task_failed.connect(self._on_task_failed)

    @property
    def snapshot(self) -> SongStatusSnapshot:
        return self._snapshot

    def start(self) -> None:
        self._poll_once()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def _on_connection_changed(self, connected: bool) -> None:
        if connected:
            self._poll_once()
        else:
            self._apply_offline("backend disconnected")

    def _on_task_failed(self, tag: str, message: str) -> None:
        if tag.startswith("media:") or tag == "ams_poll":
            self.backend_error.emit(message)
            if tag.startswith("media:"):
                self._media_pending = False
            if not self._backend.connected:
                self._apply_offline(message)

    def _poll_once(self) -> None:
        if self._poll_pending or not self._backend.connected:
            return
        self._poll_pending = True
        self._backend.ams_status(
            tag="ams_poll",
            on_success=self._on_ams_result,
            on_error=self._on_ams_error,
        )

    def _on_ams_result(self, result: object) -> None:
        self._poll_pending = False
        if not self._backend.connected:
            self._apply_offline("backend disconnected")
            return
        if not isinstance(result, dict):
            self._apply_ams({}, backend_connected=True)
            return
        self._apply_ams(result, backend_connected=self._backend.connected)

    def _on_ams_error(self, message: str) -> None:
        self._poll_pending = False
        self.backend_error.emit(message)
        if not self._backend.connected:
            self._apply_offline(message)
            return
        self._set_snapshot(
            SongStatusSnapshot(
                title=self._snapshot.title,
                artist=self._snapshot.artist,
                album=self._snapshot.album,
                playback_state=self._snapshot.playback_state,
                backend_connected=True,
                ams_ready=False,
                status_text="WAITING FOR IPHONE BLE",
            )
        )

    def _apply_offline(self, message: str) -> None:
        status_text = "BACKEND OFFLINE"
        lowered = message.lower()
        if "auth required" in lowered:
            status_text = "AUTH FAILED"
        elif "refused" in lowered or "10061" in message:
            status_text = "WAITING FOR BLE BACKEND"
        self._set_snapshot(
            SongStatusSnapshot(
                title=self._snapshot.title,
                artist=self._snapshot.artist,
                album=self._snapshot.album,
                playback_state=self._snapshot.playback_state,
                backend_connected=False,
                ams_ready=False,
                status_text=status_text,
            )
        )

    def _apply_ams(self, ams: dict, *, backend_connected: bool) -> None:
        track = dict(ams.get("track") or {})
        title = str(track.get("Title") or track.get("title") or "").strip()
        artist = str(track.get("Artist") or track.get("artist") or "").strip()
        album = str(track.get("Album") or track.get("album") or "").strip()

        if not title and ams.get("last_nonempty_track"):
            fallback = dict(ams["last_nonempty_track"])
            title = str(fallback.get("Title") or fallback.get("title") or "").strip()
            artist = artist or str(
                fallback.get("Artist") or fallback.get("artist") or ""
            ).strip()
            album = album or str(
                fallback.get("Album") or fallback.get("album") or ""
            ).strip()

        ready = bool(ams.get("ready"))
        available = bool(ams.get("available"))
        playback_state = str(ams.get("status") or "unknown").strip().lower()

        if ready and title:
            status_text = "NOW PLAYING"
        elif ready:
            status_text = "AMS READY"
        elif available:
            status_text = "WAITING FOR IPHONE MEDIA"
        else:
            status_text = "WAITING FOR IPHONE BLE"

        self._set_snapshot(
            SongStatusSnapshot(
                title=title,
                artist=artist,
                album=album,
                playback_state=playback_state,
                backend_connected=backend_connected,
                ams_ready=ready,
                status_text=status_text,
            )
        )

    def _set_snapshot(self, snapshot: SongStatusSnapshot) -> None:
        changed = (
            snapshot.title != self._snapshot.title
            or snapshot.artist != self._snapshot.artist
            or snapshot.album != self._snapshot.album
            or snapshot.playback_state != self._snapshot.playback_state
            or snapshot.backend_connected != self._snapshot.backend_connected
            or snapshot.ams_ready != self._snapshot.ams_ready
            or snapshot.status_text != self._snapshot.status_text
        )
        self._snapshot = snapshot
        if changed:
            self.snapshot_changed.emit(snapshot)

    def _run_media(self, action: str) -> None:
        if not self._backend.connected:
            self.backend_error.emit("BLE backend is offline")
            return
        if self._media_pending:
            return
        self._media_pending = True

        def on_done(_: object) -> None:
            self._media_pending = False
            QTimer.singleShot(250, self._poll_once)

        def on_error(_: str) -> None:
            self._media_pending = False

        self._backend.media_command(
            action,
            on_success=on_done,
            on_error=on_error,
        )

    def previous_track(self) -> None:
        self._run_media("previous_track")

    def skip_backward(self) -> None:
        self._run_media("skip_backward")

    def toggle_play_pause(self) -> None:
        state = self._snapshot.playback_state
        if state == "playing":
            self._run_media("pause")
        elif state == "paused":
            self._run_media("play")
        else:
            self._run_media("toggle_play_pause")

    def skip_forward(self) -> None:
        self._run_media("skip_forward")

    def next_track(self) -> None:
        self._run_media("next_track")
