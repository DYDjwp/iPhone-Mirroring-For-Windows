#!/usr/bin/env python3
"""Windows-side TCP client for the IMFW BLE HID + Apple Media Service backend.

Protocol (matches backend/imfw_ble_hid_backend.py):
  TCP 127.0.0.1:8765
  4-byte big-endian length + UTF-8 JSON payload

Request:
  {"id": 1, "cmd": "status", ...}

Response:
  {"ok": true, "id": 1, "result": {...}}
  {"ok": false, "id": 1, "error": "..."}
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import struct
from typing import Any

DEFAULT_DEV_TOKEN = "devtoken"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class IMFWBleError(RuntimeError):
    """Raised when the backend rejects a command or the socket fails."""


class LengthPrefixedJson:
    MAX_MESSAGE = 1024 * 1024

    @staticmethod
    def recv_exact(sock: socket.socket, n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("socket closed")
            data.extend(chunk)
        return bytes(data)

    @classmethod
    def recv_msg(cls, sock: socket.socket) -> dict[str, Any]:
        header = cls.recv_exact(sock, 4)
        (length,) = struct.unpack(">I", header)
        if length <= 0 or length > cls.MAX_MESSAGE:
            raise ValueError(f"invalid message length: {length}")
        payload = cls.recv_exact(sock, length)
        obj = json.loads(payload.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("response is not a JSON object")
        return obj

    @staticmethod
    def send_msg(sock: socket.socket, obj: dict[str, Any]) -> None:
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sock.sendall(struct.pack(">I", len(payload)) + payload)


class IMFWBleClient:
    """Strict protocol client for imfw_ble_hid_backend.py."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str = DEFAULT_DEV_TOKEN,
        timeout: float = 3.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.token = token
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.next_id = 1
        self._authed = False

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def __enter__(self) -> IMFWBleClient:
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def connect(self) -> None:
        self.close()
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)
        self._authed = False
        if self.token:
            result = self.request({"cmd": "auth", "token": self.token})
            self._authed = bool(result.get("auth"))

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None
        self._authed = False

    def request(self, msg: dict[str, Any]) -> dict[str, Any]:
        if self.sock is None:
            raise IMFWBleError("client is not connected")

        msg = dict(msg)
        msg.setdefault("id", self.next_id)
        self.next_id += 1

        LengthPrefixedJson.send_msg(self.sock, msg)
        resp = LengthPrefixedJson.recv_msg(self.sock)

        if not resp.get("ok", False):
            error = str(resp.get("error", "backend command failed"))
            if "auth required" in error.lower():
                self._authed = False
            raise IMFWBleError(error)

        result = resp.get("result")
        if result is None:
            return {}
        if not isinstance(result, dict):
            raise IMFWBleError("bad backend response: result is not an object")
        return result

    # ---------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        """Full backend status including HID subscriptions and AMS snapshot."""
        return self.request({"cmd": "status"})

    def ams_status(self) -> dict[str, Any]:
        """Apple Media Service state only."""
        return self.request({"cmd": "ams_status"})

    def ams_rescan(self) -> dict[str, Any]:
        return self.request({"cmd": "ams_rescan"})

    def ams_refresh(self) -> dict[str, Any]:
        return self.request({"cmd": "ams_refresh"})

    def media_command(self, action: str) -> dict[str, Any]:
        return self.request({"cmd": "media_command", "action": action})

    # ---------------------------------------------------------------- pointer
    def move(self, dx: int, dy: int) -> dict[str, Any]:
        return self.request({"cmd": "move", "dx": int(dx), "dy": int(dy)})

    def mouse_report(self, buttons: int, dx: int = 0, dy: int = 0, wheel: int = 0) -> dict[str, Any]:
        return self.request({
            "cmd": "mouse_report",
            "buttons": int(buttons),
            "dx": int(dx),
            "dy": int(dy),
            "wheel": int(wheel),
        })

    def holdmove(self, dx: int, dy: int) -> dict[str, Any]:
        return self.request({"cmd": "holdmove", "dx": int(dx), "dy": int(dy)})

    def down(self) -> dict[str, Any]:
        return self.request({"cmd": "down"})

    def up(self) -> dict[str, Any]:
        return self.request({"cmd": "up"})

    def button(self, down: bool) -> dict[str, Any]:
        return self.request({"cmd": "button", "down": bool(down)})

    def click(self, hold_ms: int = 80) -> dict[str, Any]:
        return self.request({"cmd": "click", "hold_ms": int(hold_ms)})

    def wheel(self, ticks: int, interval_ms: int = 20) -> dict[str, Any]:
        return self.request(
            {"cmd": "wheel", "ticks": int(ticks), "interval_ms": int(interval_ms)}
        )

    def drag(
        self,
        dx: int,
        dy: int,
        steps: int | None = None,
        interval_ms: int = 20,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "cmd": "drag",
            "dx": int(dx),
            "dy": int(dy),
            "interval_ms": int(interval_ms),
        }
        if steps is not None:
            req["steps"] = int(steps)
        return self.request(req)

    def corner(self, steps: int = 30) -> dict[str, Any]:
        return self.request({"cmd": "corner", "steps": int(steps)})

    # ---------------------------------------------------------------- keyboard
    def key(self, key: str) -> dict[str, Any]:
        return self.request({"cmd": "key", "key": key})

    def combo(self, keys: str) -> dict[str, Any]:
        return self.request({"cmd": "combo", "keys": keys})

    def text(self, text: str) -> dict[str, Any]:
        return self.request({"cmd": "text", "text": text})

    # ----------------------------------------------------------- consumer / HID
    def consumer(self, usage: str) -> dict[str, Any]:
        return self.request({"cmd": "consumer", "usage": usage})

    def volup(self) -> dict[str, Any]:
        return self.consumer("volume_up")

    def voldown(self) -> dict[str, Any]:
        return self.consumer("volume_down")

    def mute(self) -> dict[str, Any]:
        return self.consumer("mute")

    def playpause(self) -> dict[str, Any]:
        return self.consumer("play_pause")

    def next(self) -> dict[str, Any]:
        return self.consumer("next")

    def prev(self) -> dict[str, Any]:
        return self.consumer("prev")

    # ------------------------------------------------------------- AMS remote
    def media_play(self) -> dict[str, Any]:
        return self.request({"cmd": "media_play"})

    def media_pause(self) -> dict[str, Any]:
        return self.request({"cmd": "media_pause"})

    def media_toggle(self) -> dict[str, Any]:
        return self.request({"cmd": "media_toggle"})

    def media_next(self) -> dict[str, Any]:
        return self.request({"cmd": "media_next"})

    def media_previous(self) -> dict[str, Any]:
        return self.request({"cmd": "media_previous"})

    def media_skip_forward(self) -> dict[str, Any]:
        return self.request({"cmd": "media_skip_forward"})

    def media_skip_backward(self) -> dict[str, Any]:
        return self.request({"cmd": "media_skip_backward"})

    def media_volume_up(self) -> dict[str, Any]:
        return self.request({"cmd": "media_volume_up"})

    def media_volume_down(self) -> dict[str, Any]:
        return self.request({"cmd": "media_volume_down"})

    def quit_backend(self) -> dict[str, Any]:
        return self.request({"cmd": "quit"})

    def shutdown(self) -> dict[str, Any]:
        return self.quit_backend()


def run_interactive(client: IMFWBleClient) -> None:
    print("Interactive mode. Examples:")
    print("  move 0 10")
    print("  down / up / click / drag 300 0 20 / wheel -1")
    print("  key enter / combo ctrl+c / text hello")
    print("  volup / voldown / mute / playpause / next / prev")
    print("  ams_status / ams_refresh / media_toggle")
    print("  status")
    print("  quit        # tell backend to restore and exit")
    print("  localquit   # only exit this client")
    while True:
        try:
            line = input("> ").strip()
        except EOFError:
            break
        if not line:
            continue
        if line.lower() in ("localquit", "localexit"):
            break
        try:
            result = send_line(client, line)
            print(result)
            if line.lower() in ("quit", "exit", "shutdown"):
                break
        except Exception as exc:
            print("error:", exc)


def send_line(client: IMFWBleClient, line: str) -> dict[str, Any]:
    parts = line.strip().split()
    if not parts:
        return {}

    cmd = parts[0].lower()

    if cmd == "move" and len(parts) == 3:
        return client.move(int(parts[1]), int(parts[2]))
    if cmd == "holdmove" and len(parts) == 3:
        return client.holdmove(int(parts[1]), int(parts[2]))
    if cmd == "down":
        return client.down()
    if cmd == "up":
        return client.up()
    if cmd == "button" and len(parts) == 2:
        return client.button(parts[1].lower() in ("1", "true", "yes", "down", "on"))
    if cmd == "click":
        return client.click()
    if cmd == "wheel" and len(parts) == 2:
        return client.wheel(int(parts[1]))
    if cmd == "drag" and len(parts) in (3, 4):
        return client.drag(
            int(parts[1]),
            int(parts[2]),
            None if len(parts) == 3 else int(parts[3]),
        )
    if cmd == "corner":
        return client.corner()
    if cmd == "key" and len(parts) == 2:
        return client.key(parts[1])
    if cmd == "combo" and len(parts) == 2:
        return client.combo(parts[1])
    if cmd == "text":
        return client.text(line.strip()[len("text") :].lstrip())
    if cmd == "consumer" and len(parts) == 2:
        return client.consumer(parts[1])
    if cmd in ("volup", "voldown", "mute", "playpause", "next", "prev", "volume_up", "volume_down", "play_pause"):
        if cmd == "volup":
            return client.volup()
        if cmd == "voldown":
            return client.voldown()
        if cmd == "playpause":
            return client.playpause()
        return client.consumer(cmd)
    if cmd in ("ams_status", "media_status"):
        return client.ams_status()
    if cmd in ("ams_rescan", "media_rescan"):
        return client.ams_rescan()
    if cmd in ("ams_refresh", "media_refresh"):
        return client.ams_refresh()
    if cmd == "media_command" and len(parts) >= 2:
        return client.media_command(" ".join(parts[1:]))
    if cmd == "media_play":
        return client.media_play()
    if cmd == "media_pause":
        return client.media_pause()
    if cmd == "media_toggle":
        return client.media_toggle()
    if cmd == "media_next":
        return client.media_next()
    if cmd in ("media_previous", "media_prev"):
        return client.media_previous()
    if cmd == "media_skip_forward":
        return client.media_skip_forward()
    if cmd == "media_skip_backward":
        return client.media_skip_backward()
    if cmd == "status":
        return client.status()
    if cmd in ("quit", "exit", "shutdown"):
        return client.quit_backend()

    raise ValueError("unknown command")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.environ.get("IMFW_BLE_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("IMFW_BLE_PORT", DEFAULT_PORT)))
    parser.add_argument(
        "--token",
        default=os.environ.get("IMFW_BLE_TOKEN", DEFAULT_DEV_TOKEN),
        help="Auth token; defaults to dev token until backend startup integration",
    )
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("command", nargs=argparse.REMAINDER, help="optional one-shot command")
    args = parser.parse_args()

    client = IMFWBleClient(args.host, args.port, args.token, args.timeout)
    client.connect()
    try:
        if args.command:
            print(send_line(client, " ".join(args.command)))
        else:
            run_interactive(client)
    finally:
        client.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
