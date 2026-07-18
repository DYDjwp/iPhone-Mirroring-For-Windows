"""SQLite storage for song history shown by the Song Status window."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3


@dataclass(slots=True, frozen=True)
class SongRecord:
    track_key: str
    title: str
    artist: str
    album: str
    first_listened_at: str
    last_listened_at: str
    play_count: int


class SongDatabase:
    """Store first-listened time and cumulative play count locally."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path)
        self._connection.row_factory = sqlite3.Row
        # WAL intentionally creates .db-wal and .db-shm while the database is
        # open. A previous crash can leave those files behind. Checkpoint any
        # existing WAL once, then use DELETE journaling because this app has one
        # local connection and does not need concurrent writers.
        try:
            self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError:
            pass
        self._connection.execute("PRAGMA journal_mode=DELETE")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS songs (
                track_key TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT NOT NULL,
                first_listened_at TEXT NOT NULL,
                last_listened_at TEXT NOT NULL,
                play_count INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        self._connection.commit()

    @staticmethod
    def make_track_key(title: str, artist: str, album: str) -> str:
        normalized = "\x1f".join(
            " ".join(value.strip().casefold().split())
            for value in (title, artist, album)
        )
        if not normalized.replace("\x1f", ""):
            return ""
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def get_song(self, title: str, artist: str, album: str) -> SongRecord | None:
        return self.get_by_key(self.make_track_key(title, artist, album))

    def get_by_key(self, track_key: str) -> SongRecord | None:
        if not track_key:
            return None
        row = self._connection.execute(
            "SELECT * FROM songs WHERE track_key = ?", (track_key,)
        ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def record_play(self, title: str, artist: str, album: str) -> SongRecord | None:
        title = title.strip()
        artist = artist.strip()
        album = album.strip()
        track_key = self.make_track_key(title, artist, album)
        if not track_key:
            return None

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._connection.execute(
            """
            INSERT INTO songs (
                track_key, title, artist, album,
                first_listened_at, last_listened_at, play_count
            ) VALUES (?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(track_key) DO UPDATE SET
                title = excluded.title,
                artist = excluded.artist,
                album = excluded.album,
                last_listened_at = excluded.last_listened_at,
                play_count = songs.play_count + 1
            """,
            (track_key, title, artist, album, now, now),
        )
        self._connection.commit()
        return self.get_by_key(track_key)

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> SongRecord:
        return SongRecord(
            track_key=str(row["track_key"]),
            title=str(row["title"]),
            artist=str(row["artist"]),
            album=str(row["album"]),
            first_listened_at=str(row["first_listened_at"]),
            last_listened_at=str(row["last_listened_at"]),
            play_count=int(row["play_count"]),
        )

    def close(self) -> None:
        try:
            self._connection.commit()
            self._connection.execute("PRAGMA optimize")
        finally:
            self._connection.close()
