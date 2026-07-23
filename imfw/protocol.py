"""Binary protocol definitions for uxplay_receiver <-> Python host."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import struct

MAGIC = 0x49584657  # 'IMFW'
VERSION = 1

CTRL_HEADER = struct.Struct("<IHHI")
VIDEO_HEADER = struct.Struct("<IHHIIQQII")
HELLO_PAYLOAD = struct.Struct("<I64s")
CLIENT_INFO_PAYLOAD = struct.Struct("<64s64s128s")
MODE_PAYLOAD = struct.Struct("<I")
VIDEO_FORMAT_PAYLOAD = struct.Struct("<HHIIIIII")

MAX_CONTROL_PAYLOAD = 32 * 1024 * 1024
MAX_VIDEO_PAYLOAD = 32 * 1024 * 1024


class MessageType(IntEnum):
    HELLO = 1
    READY = 2
    CLIENT_CONNECT = 3
    CLIENT_DROP = 4
    MIRROR_START = 5
    MIRROR_STOP = 6
    ERROR = 7
    LOG = 8
    SHUTDOWN = 9
    SET_MODE = 10
    PING = 11
    PONG = 12
    VIDEO_FORMAT = 13
    VIDEO_FLUSH = 14
    STREAM_RESET = 15
    VIDEO_CONFIG = 16
    REQUEST_VIDEO_RESYNC = 19


class LatencyMode(IntEnum):
    LOW = 0
    AV = 1


VFLAG_KEYFRAME = 0x1


def decode_c_string(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("utf-8", errors="replace")


@dataclass(slots=True, frozen=True)
class ControlHeader:
    message_type: int
    payload_len: int

    @classmethod
    def unpack(cls, raw: bytes) -> "ControlHeader":
        magic, version, message_type, payload_len = CTRL_HEADER.unpack(raw)
        if magic != MAGIC:
            raise ValueError(f"invalid control magic: 0x{magic:08X}")
        if version != VERSION:
            raise ValueError(f"unsupported control version: {version}")
        if payload_len > MAX_CONTROL_PAYLOAD:
            raise ValueError(f"control payload too large: {payload_len}")
        return cls(message_type=message_type, payload_len=payload_len)

    def pack(self) -> bytes:
        return CTRL_HEADER.pack(MAGIC, VERSION, self.message_type, self.payload_len)


@dataclass(slots=True, frozen=True)
class VideoHeader:
    codec: int
    width: int
    height: int
    pts_ns: int
    seq: int
    flags: int
    payload_len: int

    @property
    def is_keyframe(self) -> bool:
        return bool(self.flags & VFLAG_KEYFRAME)

    @classmethod
    def unpack(cls, raw: bytes) -> "VideoHeader":
        (
            magic,
            version,
            codec,
            width,
            height,
            pts_ns,
            seq,
            flags,
            payload_len,
        ) = VIDEO_HEADER.unpack(raw)
        if magic != MAGIC:
            raise ValueError(f"invalid video magic: 0x{magic:08X}")
        if version != VERSION:
            raise ValueError(f"unsupported video version: {version}")
        if codec not in (0, 1):
            raise ValueError(f"unsupported codec id: {codec}")
        if payload_len > MAX_VIDEO_PAYLOAD:
            raise ValueError(f"video payload too large: {payload_len}")
        return cls(codec, width, height, pts_ns, seq, flags, payload_len)


@dataclass(slots=True, frozen=True)
class VideoFormat:
    codec: int
    rotation: int
    width: int
    height: int
    fps: int
    profile: int
    color: int
    mode: int

    @classmethod
    def unpack(cls, payload: bytes) -> "VideoFormat":
        if len(payload) < VIDEO_FORMAT_PAYLOAD.size:
            raise ValueError("VIDEO_FORMAT payload is truncated")
        return cls(*VIDEO_FORMAT_PAYLOAD.unpack_from(payload))


def pack_control(message_type: int | MessageType, payload: bytes = b"") -> bytes:
    payload = bytes(payload)
    return CTRL_HEADER.pack(MAGIC, VERSION, int(message_type), len(payload)) + payload
