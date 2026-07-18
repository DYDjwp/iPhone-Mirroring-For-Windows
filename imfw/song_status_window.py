"""Compact Song Status window wired to the BLE backend AMS feed."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QCloseEvent, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .song_database import SongDatabase, SongRecord

if TYPE_CHECKING:
    from .song_status_service import SongStatusService, SongStatusSnapshot


SONG_STATUS_STYLE = """
QWidget#songStatusWindow {
    background: #f3f5f9;
    color: #182033;
    font-family: "Segoe UI", "Inter", Arial, sans-serif;
}
QFrame#playerCard {
    background: #ffffff;
    border: 1px solid #e3e7ef;
    border-radius: 18px;
}
QFrame#artworkPlaceholder {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 1,
        stop: 0 #5477f5,
        stop: 1 #7857d8
    );
    border: none;
    border-radius: 14px;
}
QLabel#artworkNote {
    color: #ffffff;
    font-size: 28px;
    font-weight: 700;
}
QLabel#eyebrow {
    color: #64718a;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1.5px;
}
QLabel#trackTitle {
    color: #182033;
    font-size: 18px;
    font-weight: 700;
}
QLabel#trackArtist {
    color: #3f4b63;
    font-size: 13px;
    font-weight: 600;
}
QLabel#trackAlbum {
    color: #7b8598;
    font-size: 11px;
}
QPushButton#mediaButton {
    min-width: 38px;
    min-height: 38px;
    max-width: 38px;
    max-height: 38px;
    padding: 0;
    background: #f0f3f8;
    border: 1px solid #e1e6ef;
    border-radius: 19px;
}
QPushButton#mediaButton:hover {
    background: #e6ebf6;
    border-color: #bdc9e8;
}
QPushButton#mediaButton:pressed {
    background: #d9e1f2;
}
QPushButton#playPauseButton {
    min-width: 48px;
    min-height: 48px;
    max-width: 48px;
    max-height: 48px;
    padding: 0;
    background: #315fe7;
    border: none;
    border-radius: 24px;
}
QPushButton#playPauseButton:hover {
    background: #3f6df0;
}
QPushButton#playPauseButton:pressed {
    background: #294fca;
}
QFrame#statCard {
    background: #f7f8fb;
    border: 1px solid #e6e9f0;
    border-radius: 11px;
}
QLabel#statCaption {
    color: #8a93a5;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 1px;
}
QLabel#statData {
    color: #263148;
    font-size: 12px;
    font-weight: 600;
}
"""


def _media_icon(kind: str, color: str) -> QIcon:
    """Create crisp vector-like media icons without external image files."""
    pixmap = QPixmap(24, 24)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color), 2.2)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(QColor(color))

    def triangle(points: list[tuple[float, float]]) -> None:
        painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))

    if kind == "previous":
        painter.drawLine(QPointF(5.5, 5.5), QPointF(5.5, 18.5))
        triangle([(18.0, 5.5), (18.0, 18.5), (7.5, 12.0)])
    elif kind == "rewind":
        triangle([(12.0, 5.5), (12.0, 18.5), (3.5, 12.0)])
        triangle([(20.5, 5.5), (20.5, 18.5), (12.0, 12.0)])
    elif kind == "pause":
        painter.drawRoundedRect(QRectF(6.5, 5.0, 4.0, 14.0), 1.2, 1.2)
        painter.drawRoundedRect(QRectF(13.5, 5.0, 4.0, 14.0), 1.2, 1.2)
    elif kind == "play":
        triangle([(8.0, 5.5), (8.0, 18.5), (18.5, 12.0)])
    elif kind == "forward":
        triangle([(3.5, 5.5), (3.5, 18.5), (12.0, 12.0)])
        triangle([(12.0, 5.5), (12.0, 18.5), (20.5, 12.0)])
    elif kind == "next":
        triangle([(6.0, 5.5), (6.0, 18.5), (16.5, 12.0)])
        painter.drawLine(QPointF(18.5, 5.5), QPointF(18.5, 18.5))

    painter.end()
    return QIcon(pixmap)


def _track_label(text: str, object_name: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName(object_name)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(False)
    return label


def _stat_card(caption: str) -> tuple[QFrame, QLabel]:
    card = QFrame()
    card.setObjectName("statCard")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(11, 8, 11, 9)
    layout.setSpacing(2)

    caption_label = QLabel(caption)
    caption_label.setObjectName("statCaption")
    value_label = QLabel("—")
    value_label.setObjectName("statData")
    value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    layout.addWidget(caption_label)
    layout.addWidget(value_label)
    return card, value_label


class SongStatusWindow(QWidget):
    """Display current song data and BLE-backed media controls."""

    def __init__(
        self,
        database: SongDatabase,
        service: SongStatusService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.database = database
        self._service = service
        self._current_track_key = ""
        self._playback_state = "unknown"

        self.setObjectName("songStatusWindow")
        self.setStyleSheet(SONG_STATUS_STYLE)
        self.setWindowTitle("Song Status")
        self.setMinimumSize(400, 260)
        self.resize(450, 300)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(0)

        player_card = QFrame()
        player_card.setObjectName("playerCard")
        root.addWidget(player_card)

        card_layout = QVBoxLayout(player_card)
        card_layout.setContentsMargins(16, 15, 16, 15)
        card_layout.setSpacing(13)

        top_row = QHBoxLayout()
        top_row.setSpacing(13)

        artwork = QFrame()
        artwork.setObjectName("artworkPlaceholder")
        artwork.setFixedSize(68, 68)
        artwork_layout = QVBoxLayout(artwork)
        artwork_layout.setContentsMargins(0, 0, 0, 0)
        artwork_note = QLabel("♪")
        artwork_note.setObjectName("artworkNote")
        artwork_note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        artwork_layout.addWidget(artwork_note)
        top_row.addWidget(artwork, 0, Qt.AlignmentFlag.AlignTop)

        track_layout = QVBoxLayout()
        track_layout.setContentsMargins(0, 1, 0, 0)
        track_layout.setSpacing(3)

        self.eyebrow_label = QLabel("BACKEND OFFLINE")
        self.eyebrow_label.setObjectName("eyebrow")
        self.title_value = _track_label("—", "trackTitle")
        self.artist_value = _track_label("Artist —", "trackArtist")
        self.album_value = _track_label("Album —", "trackAlbum")

        track_layout.addWidget(self.eyebrow_label)
        track_layout.addWidget(self.title_value)
        track_layout.addWidget(self.artist_value)
        track_layout.addWidget(self.album_value)
        track_layout.addStretch(1)
        top_row.addLayout(track_layout, 1)
        card_layout.addLayout(top_row)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(10)
        controls.addStretch(1)

        self.previous_button = self._media_button("previous", "Previous")
        self.rewind_button = self._media_button("rewind", "Rewind")
        self.pause_button = self._media_button("pause", "Pause", primary=True)
        self.fast_forward_button = self._media_button("forward", "Fast Forward")
        self.next_button = self._media_button("next", "Next")

        for button in (
            self.previous_button,
            self.rewind_button,
            self.pause_button,
            self.fast_forward_button,
            self.next_button,
        ):
            controls.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        controls.addStretch(1)
        card_layout.addLayout(controls)

        stats_row = QHBoxLayout()
        stats_row.setSpacing(9)
        first_card, self.first_listened_value = _stat_card("FIRST LISTENED")
        plays_card, self.total_plays_value = _stat_card("TOTAL PLAYS")
        stats_row.addWidget(first_card, 2)
        stats_row.addWidget(plays_card, 1)
        card_layout.addLayout(stats_row)

        self.previous_button.clicked.connect(self.on_previous)
        self.rewind_button.clicked.connect(self.on_rewind)
        self.pause_button.clicked.connect(self.on_pause)
        self.fast_forward_button.clicked.connect(self.on_fast_forward)
        self.next_button.clicked.connect(self.on_next)

        if self._service is not None:
            self.bind_service(self._service)
        self._set_media_controls_enabled(False)

    def bind_service(self, service: SongStatusService) -> None:
        self._service = service
        service.snapshot_changed.connect(self._on_snapshot)
        self._on_snapshot(service.snapshot)

    def _on_snapshot(self, snapshot: SongStatusSnapshot) -> None:
        self._playback_state = snapshot.playback_state
        self.eyebrow_label.setText(snapshot.status_text.upper())
        self._update_playback_button()
        self._set_media_controls_enabled(snapshot.backend_connected)
        if snapshot.title:
            self.update_song(snapshot.title, snapshot.artist, snapshot.album)
        elif snapshot.backend_connected and snapshot.ams_ready:
            self.clear_song()

    def _set_media_controls_enabled(self, enabled: bool) -> None:
        for button in (
            self.previous_button,
            self.rewind_button,
            self.pause_button,
            self.fast_forward_button,
            self.next_button,
        ):
            button.setEnabled(enabled)

    def _update_playback_button(self) -> None:
        if self._playback_state == "playing":
            icon_kind = "pause"
            tooltip = "Pause"
        else:
            icon_kind = "play"
            tooltip = "Play"
        self.pause_button.setIcon(_media_icon(icon_kind, "#ffffff"))
        self.pause_button.setToolTip(tooltip)
        self.pause_button.setAccessibleName(tooltip)

    def _media_button(
        self,
        icon_kind: str,
        tooltip: str,
        *,
        primary: bool = False,
    ) -> QPushButton:
        button = QPushButton()
        button.setObjectName("playPauseButton" if primary else "mediaButton")
        button.setIcon(_media_icon(icon_kind, "#ffffff" if primary else "#34415b"))
        button.setIconSize(QSize(24, 24) if primary else QSize(19, 19))
        button.setToolTip(tooltip)
        button.setAccessibleName(tooltip)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        return button

    def on_previous(self) -> None:
        if self._service is not None:
            self._service.previous_track()

    def on_rewind(self) -> None:
        if self._service is not None:
            self._service.skip_backward()

    def on_pause(self) -> None:
        if self._service is not None:
            self._service.toggle_play_pause()

    def on_fast_forward(self) -> None:
        if self._service is not None:
            self._service.skip_forward()

    def on_next(self) -> None:
        if self._service is not None:
            self._service.next_track()

    def update_song(
        self,
        title: str,
        artist: str,
        album: str,
        *,
        count_as_play: bool = True,
    ) -> None:
        """Future metadata integration point for the receiver core."""
        title = title.strip()
        artist = artist.strip()
        album = album.strip()
        self.title_value.setText(title or "Unknown Title")
        self.artist_value.setText(f"Artist · {artist or 'Unknown'}")
        self.album_value.setText(f"Album · {album or 'Unknown'}")

        track_key = self.database.make_track_key(title, artist, album)
        if not track_key:
            self._current_track_key = ""
            self._show_history(None)
            return

        if count_as_play and track_key != self._current_track_key:
            record = self.database.record_play(title, artist, album)
        else:
            record = self.database.get_by_key(track_key)
        self._current_track_key = track_key
        self._show_history(record)

    def clear_song(self) -> None:
        self._current_track_key = ""
        self.title_value.setText("—")
        self.artist_value.setText("Artist —")
        self.album_value.setText("Album —")
        self._show_history(None)

    def _show_history(self, record: SongRecord | None) -> None:
        if record is None:
            self.first_listened_value.setText("—")
            self.total_plays_value.setText("0")
            return
        self.first_listened_value.setText(
            self._format_timestamp(record.first_listened_at)
        )
        self.total_plays_value.setText(str(record.play_count))

    @staticmethod
    def _format_timestamp(value: str) -> str:
        try:
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is not None:
                timestamp = timestamp.astimezone()
            return timestamp.strftime("%b %d, %Y · %I:%M %p")
        except ValueError:
            return value or "—"

    def closeEvent(self, event: QCloseEvent) -> None:
        self.hide()
        event.ignore()