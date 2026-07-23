"""Windows named-pipe host for uxplay_receiver.exe.

Key diagnostic change: PyAV/FFmpeg decoding runs in a spawned process rather
than in the Qt process. A decoder hang can therefore no longer freeze the UI,
and every boundary is written to a disk log with immediate flush.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import multiprocessing
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import uuid
from typing import Any

from PySide6.QtCore import QObject, Signal

from .diagnostics import log_path, trace, trace_exception
from .winperf import apply_to_pid
from .protocol import (
    CLIENT_INFO_PAYLOAD,
    CTRL_HEADER,
    HELLO_PAYLOAD,
    MODE_PAYLOAD,
    VIDEO_HEADER,
    ControlHeader,
    LatencyMode,
    MessageType,
    VideoFormat,
    VideoHeader,
    decode_c_string,
    pack_control,
)

if os.name == "nt":
    import ntsecuritycon
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32pipe
    import win32security
else:
    ntsecuritycon = pywintypes = win32api = win32con = None
    win32file = win32pipe = win32security = None


FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
ERROR_PIPE_CONNECTED = 535

PIPELINE_FULL = "full"
PIPELINE_DECODE_ONLY = "decode_only"
PIPELINE_TRANSPORT_ONLY = "transport_only"


@dataclass(slots=True)
class ReceiverOptions:
    executable: Path
    name: str = "IMFW"
    resolution: str = "1920x1080@30"
    mode: LatencyMode = LatencyMode.LOW
    allow_h265: bool = False
    audio_enabled: bool = True
    debug_console: bool = False
    msys_path: str = ""
    max_fps: int = 30
    pipeline_mode: str = PIPELINE_FULL
    capture_stream: bool = True


@dataclass(slots=True)
class RawFrame:
    data: bytes
    width: int
    height: int
    stride: int
    seq: int
    # Presentation time mapped to the local Unix wall clock (ns), same domain
    # as time.time_ns(). The receiver schedules audio to this same clock in
    # A/V-sync mode, so displaying the frame at pts_ns gives lip sync. 0 if
    # unknown.
    pts_ns: int = 0


def _build_receiver_environment(msys_path: str) -> dict[str, str] | None:
    if not msys_path.strip():
        return None
    base = Path(msys_path.strip()).expanduser()
    candidates = [
        base / "ucrt64" / "bin",
        base / "mingw64" / "bin",
        base / "mingw32" / "bin",
        base / "usr" / "bin",
        base / "bin",
        base,
    ]
    bin_dirs = [str(path) for path in candidates if path.is_dir()]
    if not bin_dirs:
        return None
    env = os.environ.copy()
    existing = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(bin_dirs + ([existing] if existing else []))
    return env


class ReceiverHost(QObject):
    status_changed = Signal(str)
    log_message = Signal(str)
    client_changed = Signal(object)
    format_changed = Signal(object)
    statistics_changed = Signal(object)
    running_changed = Signal(bool)
    fatal_error = Signal(str)
    diagnostic_path_changed = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        trace("host", "ReceiverHost.__init__")
        self._ctrl_pipe: Any = None
        self._cmd_pipe: Any = None
        self._video_pipe: Any = None
        self._process: subprocess.Popen[str] | None = None
        self._stop_event = threading.Event()
        self._stopping = threading.Event()
        self._ctrl_connected = threading.Event()
        self._cmd_connected = threading.Event()
        self._video_connected = threading.Event()
        self._write_lock = threading.Lock()
        self._write_queue: queue.SimpleQueue[
            tuple[MessageType, bytes] | None
        ] = queue.SimpleQueue()
        self._writer_thread: threading.Thread | None = None
        self._shutdown_sent = threading.Event()
        self._threads: list[threading.Thread] = []
        self._mode = LatencyMode.LOW
        self._running = False
        self._ctrl_name = ""
        self._cmd_name = ""
        self._video_name = ""
        self._max_fps = 30
        self._preview_max_width = 2560
        self._preview_max_height = 1440
        self._decoder_thread_count = 2
        self._pipeline_mode = PIPELINE_FULL
        self._capture_stream = True
        self._receiver_output_enabled = False
        self._process_log_lock = threading.Lock()
        self._process_log_buffer: deque[str] = deque(maxlen=2000)

        self._frame_lock = threading.Lock()
        self._latest_frame: RawFrame | None = None
        # Some UxPlay builds emit CLIENT_DROP when a second device is rejected
        # even though the original mirror is still streaming. Debounce teardown
        # and cancel it as soon as another video packet proves the stream alive.
        self._stream_state_lock = threading.Lock()
        self._stream_generation = 0
        self._mirror_active = False
        self._disconnect_pending = False
        self._client_info: dict[str, str] | None = None
        self._decoder_commands: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()

        self._mp_ctx = multiprocessing.get_context("spawn")
        self._decoder_in: Any = None
        self._decoder_ctrl: Any = None
        self._decoder_status_out: Any = None
        self._decoder_frame_out: Any = None
        self._decoder_process: multiprocessing.Process | None = None
        self._decoder_generation = 0
        self._decoder_ready = threading.Event()
        self._decoder_needs_keyframe = threading.Event()
        self._decoder_last_progress = time.monotonic()
        self._decoder_last_enqueue = 0.0
        self._decoder_last_seq = 0
        self._decoder_done_seq = 0
        # Decoder output older than this sequence belongs to a previous stream
        # geometry and must never replace the post-rotation frame.
        self._decoder_preview_min_seq = 0
        self._decoder_restart_lock = threading.Lock()
        self._decoder_state_lock = threading.Lock()
        self._video_resync_lock = threading.Lock()
        self._last_video_resync_request = 0.0
        self._video_resync_cooldown = 3.0
        self._decoder_pending_since = 0.0
        self._decoder_config = b""
        self._last_codec: int | None = None
        self._decode_errors = 0
        self._decoder_error_streak = 0
        self._decoded_frames = 0
        self._dropped_frames = 0

        self._capture_fp: Any = None
        self._capture_bytes = 0
        self._capture_codec: int | None = None
        self._capture_limit = 64 * 1024 * 1024
        self._capture_since_flush = 0

    @property
    def running(self) -> bool:
        return self._running

    @property
    def diagnostic_log_path(self) -> str:
        return str(log_path())

    def _emit_log(self, message: str) -> None:
        trace("host", message)
        self.log_message.emit(message)

    def _store_frame(self, frame: RawFrame) -> None:
        with self._frame_lock:
            self._latest_frame = frame

    def take_latest_frame(self) -> RawFrame | None:
        with self._frame_lock:
            frame = self._latest_frame
            self._latest_frame = None
            return frame

    def clear_latest_frame(self) -> None:
        with self._frame_lock:
            self._latest_frame = None

    def _mark_stream_alive(self) -> None:
        with self._stream_state_lock:
            self._stream_generation += 1
            self._mirror_active = True
            self._disconnect_pending = False

    def _schedule_possible_disconnect(self, reason: str, delay: float = 0.18) -> None:
        with self._stream_state_lock:
            self._stream_generation += 1
            generation = self._stream_generation
            self._disconnect_pending = True

        def finalize() -> None:
            with self._stream_state_lock:
                if generation != self._stream_generation or self._stop_event.is_set():
                    return
                self._mirror_active = False
                self._disconnect_pending = False
                self._client_info = None
            trace("control", f"confirmed stream disconnect after debounce: {reason}")
            self.clear_latest_frame()
            self._decoder_commands.put(("reset", None))
            self.client_changed.emit(None)
            self.status_changed.emit(
                "Device disconnected — waiting for a new AirPlay connection"
            )

        timer = threading.Timer(max(0.05, delay), finalize)
        timer.daemon = True
        timer.start()

    def take_process_logs(self, limit: int = 200) -> list[str]:
        output: list[str] = []
        with self._process_log_lock:
            for _ in range(min(max(1, limit), len(self._process_log_buffer))):
                output.append(self._process_log_buffer.popleft())
        return output

    def start(self, options: ReceiverOptions) -> None:
        trace("host.start", f"called options={options}")
        if os.name != "nt":
            self.fatal_error.emit("This front-end only runs on Windows, because UxPlay IPC uses Windows named pipes.")
            return
        if self._running:
            trace("host.start", "ignored: already running")
            return
        executable = options.executable.expanduser().resolve()
        if not executable.is_file():
            self.fatal_error.emit(f"uxplay_receiver.exe not found:\n{executable}")
            return

        self._stop_event.clear()
        self._stopping.clear()
        with self._stream_state_lock:
            self._stream_generation += 1
            self._mirror_active = False
            self._disconnect_pending = False
            self._client_info = None
        self._ctrl_connected.clear()
        self._cmd_connected.clear()
        self._video_connected.clear()
        self._shutdown_sent.clear()
        self._decoder_ready.clear()
        self._decoder_needs_keyframe.set()
        self._last_video_resync_request = 0.0
        self._decoder_commands = queue.SimpleQueue()
        self._write_queue = queue.SimpleQueue()
        self._mode = options.mode
        self._max_fps = max(5, min(60, int(options.max_fps)))
        resolution_base = (options.resolution or "").split("@", 1)[0].lower()
        try:
            preview_w_text, preview_h_text = resolution_base.split("x", 1)
            preview_w = int(preview_w_text)
            preview_h = int(preview_h_text)
        except (TypeError, ValueError):
            preview_w, preview_h = 2560, 1440
        self._preview_max_width = max(640, min(4096, preview_w))
        self._preview_max_height = max(640, min(4096, preview_h))
        cpu_count = os.cpu_count() or 4
        self._decoder_thread_count = max(2, min(4, cpu_count // 2))
        trace(
            "decoder-parent",
            f"preview bounds={self._preview_max_width}x{self._preview_max_height} "
            f"decoder_threads={self._decoder_thread_count}",
        )
        self._pipeline_mode = options.pipeline_mode
        self._capture_stream = bool(options.capture_stream)
        self._receiver_output_enabled = bool(options.debug_console)
        self._decoder_config = b""
        self._last_codec = None
        self._decode_errors = 0
        self._decoder_error_streak = 0
        self._decoded_frames = 0
        self._dropped_frames = 0
        self._decoder_last_progress = time.monotonic()
        self._decoder_last_enqueue = 0.0
        self._decoder_last_seq = 0
        self._decoder_done_seq = 0
        self._decoder_preview_min_seq = 0
        self._decoder_pending_since = 0.0
        with self._process_log_lock:
            self._process_log_buffer.clear()

        try:
            trace("pipe", "creating named pipes")
            self._create_pipes()
            trace(
                "pipe",
                f"created ctrl={self._ctrl_name} cmd={self._cmd_name} "
                f"video={self._video_name}",
            )
        except Exception as exc:
            trace_exception("pipe", exc)
            self._close_pipe_handles()
            self.fatal_error.emit(f"Failed to create secure named pipes: {exc}")
            return

        if self._pipeline_mode != PIPELINE_TRANSPORT_ONLY:
            try:
                self._start_decoder_process()
            except Exception as exc:
                trace_exception("decoder-parent", exc)
                self._close_pipe_handles()
                self.fatal_error.emit(f"Failed to start the standalone decoder process: {exc}")
                return
        else:
            trace("decoder-parent", "transport-only mode: decoder process disabled")

        command = [
            str(executable),
            "-n",
            options.name.strip() or "IMFW",
            "-nh",
            "-s",
            options.resolution.strip() or "1920x1080@30",
            "-fps",
            str(self._max_fps),
            "-mode",
            "low" if options.mode == LatencyMode.LOW else "av",
            "-ipc",
            "-ctrl-pipe",
            self._ctrl_name,
            "-cmd-pipe",
            self._cmd_name,
            "-video-pipe",
            self._video_name,
        ]
        if options.allow_h265:
            command.append("-h265")
        if not options.audio_enabled:
            command.extend(["-as", "0"])
        if options.debug_console:
            command.append("-d")

        creationflags = 0 if options.debug_console else getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            environment = _build_receiver_environment(options.msys_path)
        except Exception as exc:
            self._stop_decoder_process()
            self._close_pipe_handles()
            self.fatal_error.emit(f"Failed to resolve the MSYS2 path: {exc}")
            return
        if options.msys_path.strip() and environment is None:
            self._emit_log(f"Warning: no bin directory found under the MSYS2 path; falling back to system PATH: {options.msys_path}")

        trace("receiver", f"Popen command={command!r}")
        try:
            self._process = subprocess.Popen(
                command,
                cwd=str(executable.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
                env=environment,
            )
        except Exception as exc:
            trace_exception("receiver", exc)
            self._stop_decoder_process()
            self._close_pipe_handles()
            self.fatal_error.emit(f"Failed to start the receiver: {exc}")
            return

        trace("receiver", f"started pid={self._process.pid}")
        # The native receiver is throttled independently by Windows when our
        # window is backgrounded; opt it out too so capture/forwarding threads
        # keep running at full speed.
        for note in apply_to_pid(self._process.pid):
            trace("receiver", note)
        self._running = True
        self.running_changed.emit(True)
        self.diagnostic_path_changed.emit(str(log_path()))
        self.status_changed.emit("Waiting for the receiver to connect to the named pipes…")

        self._writer_thread = threading.Thread(
            target=self._control_writer_loop, name="uxplay-ctrl-writer", daemon=True
        )
        self._threads = [
            self._writer_thread,
            threading.Thread(target=self._control_loop, name="uxplay-control", daemon=True),
            threading.Thread(target=self._video_loop, name="uxplay-video", daemon=True),
            threading.Thread(target=self._process_log_loop, name="uxplay-log", daemon=True),
            threading.Thread(target=self._process_watch_loop, name="uxplay-watch", daemon=True),
        ]
        if self._pipeline_mode != PIPELINE_TRANSPORT_ONLY:
            self._threads.extend(
                [
                    threading.Thread(
                        target=self._decoder_output_loop, name="uxplay-decoder-output", daemon=True
                    ),
                    threading.Thread(
                        target=self._decoder_watchdog_loop, name="uxplay-decoder-watchdog", daemon=True
                    ),
                ]
            )
        for thread in self._threads:
            trace("thread", f"starting {thread.name}")
            thread.start()

    def stop(self) -> None:
        trace("host.stop", "called")
        if not self._running and self._process is None:
            return
        if self._stopping.is_set():
            trace("host.stop", "ignored: stop already in progress")
            return
        self._stopping.set()

        if self._cmd_connected.is_set():
            try:
                # Drop stale PING/mode/resync requests. SHUTDOWN must be the
                # next command written, otherwise a blocked/slow receiver could
                # spend the graceful-stop window draining irrelevant messages.
                while True:
                    try:
                        self._write_queue.get_nowait()
                    except queue.Empty:
                        break
                self.send_control(MessageType.SHUTDOWN)
                # The command writer owns the command pipe. Wait briefly for
                # it to confirm that SHUTDOWN actually reached the native
                # receiver before closing handles or falling back to terminate.
                self._shutdown_sent.wait(timeout=0.75)
            except Exception as exc:
                trace("host.stop", f"shutdown control failed: {exc}")
        self._write_queue.put(None)
        writer = self._writer_thread
        if writer is not None and writer is not threading.current_thread():
            writer.join(timeout=1.0)
        self._stop_event.set()

        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                trace("receiver", "terminate after graceful timeout")
                process.terminate()
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    trace("receiver", "kill after terminate timeout")
                    process.kill()

        with self._stream_state_lock:
            self._stream_generation += 1
            self._mirror_active = False
            self._disconnect_pending = False
            self._client_info = None
        self._stop_decoder_process()
        self._close_capture()
        self._close_pipe_handles()
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout=0.35)
        self._threads.clear()
        self._process = None
        with self._frame_lock:
            self._latest_frame = None
        self._set_not_running("Stopped")
        trace("host.stop", "completed")

    def set_mode(self, mode: LatencyMode) -> None:
        self._mode = LatencyMode(mode)
        self._decoder_commands.put(("mode", self._mode))
        if self._cmd_connected.is_set():
            self.send_control(MessageType.SET_MODE, MODE_PAYLOAD.pack(int(self._mode)))
        self._emit_log(f"Mode switched: {'Low latency' if self._mode == LatencyMode.LOW else 'A/V sync'}")

    def ping(self) -> None:
        if self._cmd_connected.is_set():
            self.send_control(MessageType.PING)

    def request_video_resync(self, reason: str) -> bool:
        """Ask the native receiver to rebuild the active mirror session.

        Legacy AirPlay mirroring does not expose a WebRTC-style PLI/FIR packet
        through this codebase.  The reliable recovery path is therefore to
        reset the current mirror session so iOS performs SETUP again and emits
        fresh parameter sets followed by an IDR frame.
        """
        if self._stop_event.is_set() or not self._cmd_connected.is_set():
            trace("video-resync", f"request unavailable; reason={reason}")
            return False

        now = time.monotonic()
        with self._video_resync_lock:
            elapsed = now - self._last_video_resync_request
            if elapsed < self._video_resync_cooldown:
                trace(
                    "video-resync",
                    f"request suppressed by cooldown elapsed={elapsed:.3f}s reason={reason}",
                )
                # A recent request is already rebuilding the mirror session;
                # treat this wait cycle as covered so every P-frame does not
                # enqueue another identical control message.
                return True
            self._last_video_resync_request = now

        self._decoder_needs_keyframe.set()
        trace("video-resync", f"requesting mirror resync: {reason}")
        self.send_control(MessageType.REQUEST_VIDEO_RESYNC)
        self.status_changed.emit(
            "Video stream lost synchronization — requesting a fresh keyframe…"
        )
        return True

    def send_control(self, message_type: MessageType, payload: bytes = b"") -> None:
        if self._stopping.is_set() and message_type != MessageType.SHUTDOWN:
            trace("control-write", f"drop type={message_type.name}: stop in progress")
            return
        trace("control-write", f"queue type={message_type.name} payload={len(payload)}")
        self._write_queue.put((message_type, pack_control(message_type, payload)))

    def _control_writer_loop(self) -> None:
        trace("control-write", "loop enter")
        try:
            self._connect_pipe(self._cmd_pipe, "command")
            self._cmd_connected.set()
            self._update_pipe_status()
            while True:
                item = self._write_queue.get()
                if item is None:
                    break
                message_type, data = item
                handle = self._cmd_pipe
                if handle is None:
                    continue
                try:
                    t0 = time.perf_counter()
                    with self._write_lock:
                        win32file.WriteFile(handle, data)
                    trace(
                        "control-write",
                        f"WriteFile end type={message_type.name} bytes={len(data)} "
                        f"dt={(time.perf_counter()-t0)*1000:.2f}ms",
                    )
                    if message_type == MessageType.SHUTDOWN:
                        self._shutdown_sent.set()
                except Exception as exc:
                    if self._stop_event.is_set() or self._stopping.is_set():
                        trace("control-write", f"pipe closed during shutdown: {exc}")
                    else:
                        trace_exception("control-write", exc)
                        self.log_message.emit(f"Command pipe write failed: {exc}")
                    break
        except Exception as exc:
            if self._stop_event.is_set() or self._stopping.is_set():
                trace("control-write", f"command pipe closed during shutdown: {exc}")
            else:
                trace_exception("control-write", exc)
                self.log_message.emit(f"Command pipe disconnected: {exc}")
        finally:
            self._cmd_connected.clear()
            trace("control-write", "loop exit")

    def _create_pipes(self) -> None:
        suffix = uuid.uuid4().hex
        self._ctrl_name = rf"\\.\pipe\IMFW_UxPlayCtrl_{suffix}"
        self._cmd_name = rf"\\.\pipe\IMFW_UxPlayCmd_{suffix}"
        self._video_name = rf"\\.\pipe\IMFW_UxPlayVideo_{suffix}"
        security_attributes = self._make_security_attributes()
        common_mode = (
            win32pipe.PIPE_TYPE_BYTE
            | win32pipe.PIPE_READMODE_BYTE
            | win32pipe.PIPE_WAIT
            | PIPE_REJECT_REMOTE_CLIENTS
        )
        self._ctrl_pipe = win32pipe.CreateNamedPipe(
            self._ctrl_name,
            win32pipe.PIPE_ACCESS_INBOUND | FILE_FLAG_FIRST_PIPE_INSTANCE,
            common_mode,
            1,
            4 * 1024,
            64 * 1024,
            0,
            security_attributes,
        )
        try:
            self._cmd_pipe = win32pipe.CreateNamedPipe(
                self._cmd_name,
                win32pipe.PIPE_ACCESS_OUTBOUND | FILE_FLAG_FIRST_PIPE_INSTANCE,
                common_mode,
                1,
                64 * 1024,
                4 * 1024,
                0,
                security_attributes,
            )
            self._video_pipe = win32pipe.CreateNamedPipe(
                self._video_name,
                win32pipe.PIPE_ACCESS_INBOUND | FILE_FLAG_FIRST_PIPE_INSTANCE,
                common_mode,
                1,
                # Extra headroom above the previous 4 MiB so a brief decoder
                # slowdown at higher FPS/resolution absorbs into the pipe
                # buffer instead of the native receiver blocking on WriteFile.
                8 * 1024 * 1024,
                8 * 1024 * 1024,
                0,
                security_attributes,
            )
        except Exception:
            win32file.CloseHandle(self._ctrl_pipe)
            self._ctrl_pipe = None
            if self._cmd_pipe is not None:
                win32file.CloseHandle(self._cmd_pipe)
                self._cmd_pipe = None
            raise

    @staticmethod
    def _make_security_attributes() -> Any:
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        user_sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        system_sid = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)
        admins_sid = win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid, None)
        dacl = win32security.ACL()
        for sid in (user_sid, system_sid, admins_sid):
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.GENERIC_ALL, sid)
        attributes = pywintypes.SECURITY_ATTRIBUTES()
        attributes.SetSecurityDescriptorDacl(True, dacl, False)
        return attributes

    @staticmethod
    def _connect_pipe(handle: Any, label: str) -> None:
        trace("pipe", f"ConnectNamedPipe begin {label}")
        try:
            result = win32pipe.ConnectNamedPipe(handle, None)
        except pywintypes.error as exc:
            if exc.winerror != ERROR_PIPE_CONNECTED:
                trace_exception("pipe", exc)
                raise
            result = ERROR_PIPE_CONNECTED
        trace("pipe", f"ConnectNamedPipe end {label} result={result}")

    def _read_exact(self, handle: Any, size: int, label: str, *, noisy: bool = False) -> bytes:
        chunks = bytearray()
        if noisy:
            trace("pipe-read", f"begin {label} want={size}")
        while len(chunks) < size and not self._stop_event.is_set():
            _, data = win32file.ReadFile(handle, size - len(chunks))
            if not data:
                raise EOFError("named pipe closed")
            chunks.extend(data)
        if len(chunks) != size:
            raise EOFError("named pipe closed while reading")
        if noisy:
            trace("pipe-read", f"end {label} got={len(chunks)}")
        return bytes(chunks)

    def _control_loop(self) -> None:
        trace("control", "loop enter")
        try:
            self._connect_pipe(self._ctrl_pipe, "control")
            self._ctrl_connected.set()
            self._update_pipe_status()
            while not self._stop_event.is_set():
                raw_header = self._read_exact(self._ctrl_pipe, CTRL_HEADER.size, "ctrl-header")
                header = ControlHeader.unpack(raw_header)
                trace("control", f"header type={header.message_type} payload={header.payload_len}")
                payload = (
                    self._read_exact(self._ctrl_pipe, header.payload_len, "ctrl-payload")
                    if header.payload_len
                    else b""
                )
                self._handle_control_message(header.message_type, payload)
        except Exception as exc:
            if self._stop_event.is_set() or self._stopping.is_set():
                trace("control", f"pipe closed during shutdown: {exc}")
            else:
                trace_exception("control", exc)
                self.log_message.emit(f"Control pipe disconnected: {exc}")
                self.status_changed.emit("Control pipe disconnected")
        finally:
            trace("control", "loop exit")

    def _handle_control_message(self, raw_type: int, payload: bytes) -> None:
        try:
            message_type = MessageType(raw_type)
        except ValueError:
            self._emit_log(f"Received unknown control message: {raw_type} ({len(payload)} bytes)")
            return
        trace("control", f"handle {message_type.name} payload={len(payload)}")

        if message_type == MessageType.HELLO:
            if len(payload) >= HELLO_PAYLOAD.size:
                proto, raw_name = HELLO_PAYLOAD.unpack_from(payload)
                self._emit_log(f"receiver HELLO: protocol {proto}, name {decode_c_string(raw_name)}")
        elif message_type == MessageType.READY:
            self.status_changed.emit("AirPlay service ready — waiting for iPhone/iPad to mirror")
        elif message_type == MessageType.CLIENT_CONNECT:
            if len(payload) >= CLIENT_INFO_PAYLOAD.size:
                device_id, model, name = CLIENT_INFO_PAYLOAD.unpack_from(payload)
                info = {
                    "device_id": decode_c_string(device_id),
                    "model": decode_c_string(model),
                    "name": decode_c_string(name),
                }
                with self._stream_state_lock:
                    self._stream_generation += 1
                    self._disconnect_pending = False
                    self._client_info = dict(info)
                self.client_changed.emit(info)
                self.status_changed.emit(f"Device connected: {info['name'] or info['model']}")
        elif message_type == MessageType.CLIENT_DROP:
            self._schedule_possible_disconnect("CLIENT_DROP")
        elif message_type == MessageType.MIRROR_START:
            trace("milestone", "MIRROR_START received; next expected stages: VIDEO_CONFIG/VIDEO_FORMAT/video header")
            self._mark_stream_alive()
            self.status_changed.emit("Mirror video stream started")
        elif message_type == MessageType.MIRROR_STOP:
            self._schedule_possible_disconnect("MIRROR_STOP")
        elif message_type in (MessageType.ERROR, MessageType.LOG):
            text = payload.decode("utf-8", errors="replace")
            prefix = "receiver error" if message_type == MessageType.ERROR else "receiver"
            self._emit_log(f"{prefix}: {text}")
        elif message_type == MessageType.PING:
            self.send_control(MessageType.PONG)
        elif message_type == MessageType.PONG:
            trace("control", "PONG received")
        elif message_type == MessageType.VIDEO_FORMAT:
            try:
                fmt = VideoFormat.unpack(payload)
            except ValueError as exc:
                self._emit_log(f"Invalid VIDEO_FORMAT: {exc}")
            else:
                trace("milestone", f"VIDEO_FORMAT codec={fmt.codec} size={fmt.width}x{fmt.height} fps={fmt.fps}")
                self._mode = LatencyMode(fmt.mode) if fmt.mode in (0, 1) else self._mode
                self._decoder_commands.put(("format", fmt))
                self.format_changed.emit(fmt)
        elif message_type == MessageType.VIDEO_CONFIG:
            new_config = bytes(payload)
            old_config = self._decoder_config
            # The first VIDEO_CONFIG often races the first keyframe by only a
            # few microseconds.  Treat only a later, genuinely different
            # parameter set as a stream reconfiguration.  The initial/duplicate
            # config must not tear down a decoder that has already accepted the
            # self-contained first IDR frame.
            config_changed = bool(old_config) and old_config != new_config
            self._decoder_config = new_config
            self._decoder_commands.put(("config", (new_config, config_changed)))
            trace(
                "milestone",
                f"VIDEO_CONFIG bytes={len(payload)} changed={config_changed}",
            )
            self.log_message.emit(f"Received decoder parameter sets: {len(payload)} bytes")
        elif message_type == MessageType.VIDEO_FLUSH:
            with self._stream_state_lock:
                disconnect_pending = self._disconnect_pending
            if disconnect_pending:
                trace("control", "ignored VIDEO_FLUSH during tentative disconnect")
            else:
                self._decoder_commands.put(("flush", None))
        elif message_type == MessageType.STREAM_RESET:
            self._schedule_possible_disconnect("STREAM_RESET")

    def _video_loop(self) -> None:
        trace("video", "loop enter")
        need_keyframe = True
        keyframe_wait_started: float | None = None
        resync_sent_for_current_wait = False
        expected_seq: int | None = None
        fps_window_start = time.monotonic()
        fps_window_frames = 0
        last_preview_pts_ns: int | None = None
        last_preview_wall = 0.0
        adaptive_preview_fps = self._max_fps
        first_packet_logged = False
        packet_counter = 0
        active_stream_size: tuple[int, int] | None = None
        pending_changed_config: bytes | None = None
        last_hard_reconfigure_at = 0.0
        last_hard_reconfigure_seq = 0

        def decoder_queue_item(command: str, value: Any) -> tuple[Any, ...] | None:
            if command == "config":
                config_bytes, force_reopen = value
                return ("config", bytes(config_bytes), self._last_codec, bool(force_reopen))
            if command == "reconfigure":
                config_bytes, codec_hint, minimum_seq = value
                return (
                    "reconfigure",
                    bytes(config_bytes),
                    codec_hint,
                    int(minimum_seq),
                )
            if command in ("reset", "flush"):
                return (command,)
            return None

        def purge_decoder_input(reason: str) -> int:
            input_queue = self._decoder_in
            if input_queue is None:
                return 0
            dropped_packets = 0
            dropped_commands = 0
            # multiprocessing.Queue uses a feeder thread. A few empty polls let
            # already-buffered items become visible without blocking video input.
            empty_polls = 0
            deadline = time.monotonic() + 0.060
            while empty_polls < 3 and time.monotonic() < deadline:
                try:
                    item = input_queue.get_nowait()
                except queue.Empty:
                    empty_polls += 1
                    time.sleep(0.002)
                    continue
                except (EOFError, OSError, ValueError):
                    break
                empty_polls = 0
                if item and item[0] == "packet":
                    dropped_packets += 1
                else:
                    dropped_commands += 1
            if dropped_packets:
                self._dropped_frames += dropped_packets
            trace(
                "decoder-parent",
                f"purged decoder input for {reason}: packets={dropped_packets} "
                f"commands={dropped_commands}",
            )
            return dropped_packets

        def send_decoder_command(command: str, value: Any, *, urgent: bool = False) -> bool:
            if self._pipeline_mode == PIPELINE_TRANSPORT_ONLY:
                return True
            control_queue = self._decoder_ctrl
            if control_queue is None:
                return False
            item = decoder_queue_item(command, value)
            if item is None:
                return True
            try:
                if urgent:
                    control_queue.put(item, timeout=0.250)
                else:
                    control_queue.put_nowait(item)
                return True
            except queue.Full:
                trace("decoder-parent", f"command queue full: {command}")
                return False
            except (EOFError, OSError, ValueError) as exc:
                trace("decoder-parent", f"cannot send decoder command {command}: {exc}")
                return False

        def hard_reconfigure(seq: int, codec: int, reason: str) -> bool:
            nonlocal pending_changed_config, last_hard_reconfigure_at
            nonlocal last_hard_reconfigure_seq, expected_seq
            nonlocal last_preview_pts_ns, last_preview_wall

            config_bytes = (
                pending_changed_config
                if pending_changed_config is not None
                else self._decoder_config
            )
            # Reconfiguration travels through a dedicated priority queue. The
            # decoder applies it before taking another compressed packet and
            # skips every queued packet older than this keyframe, so rotation
            # cannot sit behind seconds of stale video work.
            if not send_decoder_command(
                "reconfigure", (config_bytes, codec, seq), urgent=True
            ):
                trace("decoder-parent", f"hard reconfigure failed at seq={seq}: {reason}")
                return False

            pending_changed_config = None
            last_hard_reconfigure_at = time.monotonic()
            last_hard_reconfigure_seq = seq
            expected_seq = None
            last_preview_pts_ns = None
            last_preview_wall = 0.0
            with self._frame_lock:
                self._latest_frame = None
            with self._decoder_state_lock:
                self._decoder_preview_min_seq = max(self._decoder_preview_min_seq, seq)
                self._decoder_last_progress = last_hard_reconfigure_at
                self._decoder_last_enqueue = 0.0
                self._decoder_last_seq = seq - 1
                self._decoder_done_seq = seq - 1
                self._decoder_pending_since = 0.0
            trace(
                "decoder-parent",
                f"hard reconfigure queued seq={seq} codec={codec} reason={reason} "
                f"config={len(config_bytes)} bytes",
            )
            return True

        def drain_decoder_commands() -> None:
            nonlocal need_keyframe, expected_seq, last_preview_pts_ns, last_preview_wall
            nonlocal pending_changed_config
            while True:
                try:
                    command, value = self._decoder_commands.get_nowait()
                except queue.Empty:
                    break
                trace("video", f"decoder command {command}")
                if command == "config":
                    config_bytes, config_changed = value
                    self._decoder_config = bytes(config_bytes)
                    if config_changed:
                        # Hold changed parameter sets until the new keyframe so
                        # they can jump ahead of queued old-orientation packets.
                        # If the keyframe already forced a reset, only refresh
                        # the stored parameter sets without reopening again.
                        if (
                            last_hard_reconfigure_seq
                            and time.monotonic() - last_hard_reconfigure_at < 1.5
                        ):
                            send_decoder_command("config", (config_bytes, False))
                            pending_changed_config = None
                            trace(
                                "decoder-parent",
                                f"late config accepted after reconfigure seq={last_hard_reconfigure_seq}",
                            )
                        else:
                            pending_changed_config = bytes(config_bytes)
                            trace(
                                "decoder-parent",
                                f"changed config deferred until keyframe bytes={len(config_bytes)}",
                            )
                    else:
                        send_decoder_command("config", (config_bytes, False))
                elif command in ("reset", "flush"):
                    purge_decoder_input(command)
                    send_decoder_command(command, value, urgent=True)
                    need_keyframe = True
                    expected_seq = None
                    last_preview_pts_ns = None
                    last_preview_wall = 0.0
                elif command == "format":
                    fmt: VideoFormat = value
                    if self._last_codec is not None and fmt.codec != self._last_codec:
                        purge_decoder_input("codec change")
                        send_decoder_command("reset", None, urgent=True)
                        need_keyframe = True
                    self._last_codec = fmt.codec
                    self._mode = LatencyMode(fmt.mode) if fmt.mode in (0, 1) else self._mode
                    last_preview_pts_ns = None
                    last_preview_wall = 0.0
                elif command == "mode":
                    last_preview_pts_ns = None
                    last_preview_wall = 0.0

        try:
            self._connect_pipe(self._video_pipe, "video")
            self._video_connected.set()
            self._update_pipe_status()
            trace("video", "connected; waiting for first 40-byte video header")

            while not self._stop_event.is_set():
                if self._decoder_needs_keyframe.is_set():
                    need_keyframe = True
                drain_decoder_commands()
                packet_counter += 1
                noisy = packet_counter <= 5
                raw_header = self._read_exact(
                    self._video_pipe, VIDEO_HEADER.size, f"video-header#{packet_counter}", noisy=noisy
                )
                header = VideoHeader.unpack(raw_header)
                self._mark_stream_alive()
                log_packet = packet_counter <= 10 or header.is_keyframe or packet_counter % 120 == 0
                if log_packet:
                    trace(
                        "video",
                        f"header#{packet_counter} seq={header.seq} codec={header.codec} "
                        f"size={header.width}x{header.height} flags=0x{header.flags:x} payload={header.payload_len}",
                    )
                payload = (
                    self._read_exact(
                        self._video_pipe,
                        header.payload_len,
                        f"video-payload seq={header.seq}",
                        noisy=noisy,
                    )
                    if header.payload_len
                    else b""
                )
                if log_packet:
                    trace("video", f"payload complete seq={header.seq} bytes={len(payload)}")
                drain_decoder_commands()
                # A decoder error/restart can occur while this packet is being
                # read. Re-check the barrier immediately before deciding
                # whether the packet may enter the decoder.
                if self._decoder_needs_keyframe.is_set():
                    need_keyframe = True

                header_size = (int(header.width), int(header.height))
                size_changed = (
                    active_stream_size is not None
                    and header_size != active_stream_size
                )
                if size_changed:
                    need_keyframe = True
                    trace(
                        "video",
                        f"stream size change {active_stream_size[0]}x{active_stream_size[1]} "
                        f"-> {header.width}x{header.height} seq={header.seq} "
                        f"key={header.is_keyframe}",
                    )

                if header.is_keyframe and (size_changed or pending_changed_config is not None):
                    reasons: list[str] = []
                    if size_changed:
                        reasons.append(
                            f"size {active_stream_size[0]}x{active_stream_size[1]}"
                            f"->{header.width}x{header.height}"
                        )
                    if pending_changed_config is not None:
                        reasons.append("changed config")
                    if hard_reconfigure(
                        int(header.seq), int(header.codec), ", ".join(reasons)
                    ):
                        active_stream_size = header_size
                        need_keyframe = False
                    else:
                        need_keyframe = True
                elif active_stream_size is None:
                    active_stream_size = header_size

                # Control and video travel on different named pipes.  On some
                # runs the first IDR arrives a fraction of a millisecond before
                # VIDEO_CONFIG.  Give the control pipe a tiny one-time grace
                # period so config is normally queued ahead of frame 1.  The
                # decoder also handles a late initial config safely, so this is
                # latency smoothing rather than a correctness dependency.
                if packet_counter == 1 and header.is_keyframe and not self._decoder_config:
                    config_deadline = time.monotonic() + 0.050
                    while (
                        not self._decoder_config
                        and time.monotonic() < config_deadline
                        and not self._stop_event.is_set()
                    ):
                        time.sleep(0.001)
                        drain_decoder_commands()
                    drain_decoder_commands()

                self._last_codec = header.codec
                self._capture_packet(payload, header.codec)

                if not first_packet_logged:
                    first_packet_logged = True
                    codec_name = "H.264" if header.codec == 0 else "H.265/HEVC"
                    self._emit_log(
                        f"First video packet received: {codec_name} {header.width}x{header.height}, "
                        f"{header.payload_len} bytes, keyframe={header.is_keyframe}"
                    )
                    trace("milestone", "FIRST_VIDEO_PACKET fully read")

                if expected_seq is not None and header.seq != expected_seq:
                    gap = header.seq - expected_seq
                    self._dropped_frames += gap if gap > 0 else 1
                    need_keyframe = True
                    trace("video", f"sequence gap expected={expected_seq} actual={header.seq}")
                expected_seq = header.seq + 1

                if need_keyframe and not header.is_keyframe:
                    now = time.monotonic()
                    if keyframe_wait_started is None:
                        keyframe_wait_started = now
                        resync_sent_for_current_wait = False
                    wait_age = now - keyframe_wait_started
                    if packet_counter <= 10 or packet_counter % 120 == 0:
                        trace(
                            "video",
                            f"skip non-keyframe seq={header.seq}; "
                            f"waiting_for_keyframe={wait_age:.3f}s",
                        )
                    if wait_age >= 1.0 and not resync_sent_for_current_wait:
                        resync_sent_for_current_wait = self.request_video_resync(
                            f"no keyframe for {wait_age:.3f}s; latest_seq={header.seq}"
                        )
                    continue
                if header.is_keyframe:
                    if need_keyframe:
                        trace(
                            "video-resync",
                            f"keyframe recovery completed at seq={header.seq}",
                        )
                    need_keyframe = False
                    keyframe_wait_started = None
                    resync_sent_for_current_wait = False
                    self._decoder_needs_keyframe.clear()

                if self._pipeline_mode == PIPELINE_TRANSPORT_ONLY:
                    fps_window_frames += 1
                    self._decoded_frames += 1  # packets accepted in transport mode
                else:
                    now = time.monotonic()
                    make_preview = False
                    if self._pipeline_mode == PIPELINE_FULL:
                        # RGB previews are much larger than compressed packets.
                        # At full 2560-pixel resolution, converting/copying every
                        # 60 fps frame can very gradually outrun real time. Drop
                        # preview work (not decode work) to 30 fps whenever the
                        # decoder is several packets behind, and restore the
                        # selected rate after it catches up.
                        with self._decoder_state_lock:
                            decoder_backlog = max(
                                0, self._decoder_last_seq - self._decoder_done_seq
                            )
                        desired_preview_fps = self._max_fps
                        if self._mode == LatencyMode.LOW and self._max_fps > 30:
                            if adaptive_preview_fps == self._max_fps:
                                if decoder_backlog >= 6:
                                    desired_preview_fps = 30
                            elif decoder_backlog > 1:
                                desired_preview_fps = 30
                        if desired_preview_fps != adaptive_preview_fps:
                            adaptive_preview_fps = desired_preview_fps
                            trace(
                                "decoder-parent",
                                f"adaptive preview fps={adaptive_preview_fps} "
                                f"backlog={decoder_backlog}",
                            )
                            last_preview_pts_ns = None
                            last_preview_wall = 0.0

                        # Select preview frames by media PTS rather than packet
                        # arrival time. AirPlay packets often arrive in short
                        # bursts; a wall-clock limiter can then discard every
                        # other frame and turn a nominal 30 fps stream into
                        # roughly 15 fps even though decoding keeps up.
                        interval_ns = int(
                            1_000_000_000 / max(1, adaptive_preview_fps)
                        )
                        tolerance_ns = max(1, int(interval_ns * 0.80))
                        if header.is_keyframe or last_preview_pts_ns is None:
                            make_preview = True
                        elif header.pts_ns > last_preview_pts_ns:
                            make_preview = (header.pts_ns - last_preview_pts_ns) >= tolerance_ns
                        else:
                            # Missing/non-monotonic PTS: use a tolerant wall
                            # clock fallback.
                            make_preview = (
                                now - last_preview_wall
                                >= (0.80 / max(1, adaptive_preview_fps))
                            )

                    accepted = self._enqueue_decoder_packet(
                        header.seq,
                        header.codec,
                        header.is_keyframe,
                        payload,
                        make_preview,
                        header.pts_ns,
                    )
                    if not accepted:
                        need_keyframe = True
                    else:
                        fps_window_frames += 1
                        if make_preview:
                            if header.pts_ns > 0:
                                last_preview_pts_ns = header.pts_ns
                            last_preview_wall = now

                now = time.monotonic()
                elapsed = now - fps_window_start
                if elapsed >= 1.0:
                    stats = {
                        "fps": fps_window_frames / elapsed,
                        "decoded": self._decoded_frames,
                        "dropped": self._dropped_frames,
                        "errors": self._decode_errors,
                        "seq": header.seq,
                        "pipeline": self._pipeline_mode,
                    }
                    self.statistics_changed.emit(stats)
                    fps_window_start = now
                    fps_window_frames = 0
        except Exception as exc:
            if self._stop_event.is_set() or self._stopping.is_set():
                trace("video", f"pipe closed during shutdown: {exc}")
            else:
                trace_exception("video", exc)
                self.log_message.emit(f"Video pipe disconnected: {exc}")
                self.status_changed.emit("Video pipe disconnected")
        finally:
            trace("video", "loop exit")
            self._close_capture()

    def _start_decoder_process(self) -> None:
        from .decoder_worker import worker_main

        with self._decoder_restart_lock:
            self._decoder_generation += 1
            generation = self._decoder_generation
            # ~2 seconds of 60fps video. Windows can stall the decoder process
            # for around a second when the GUI window loses focus or becomes
            # occluded (observed: colour conversion jumping 4ms -> 160ms). A
            # deep queue absorbs that transient entirely; compressed AirPlay
            # packets are small (typically <50 KB), so the memory cost is tiny.
            # Dropping mid-GOP instead would freeze the picture until the next
            # keyframe, which AirPlay mirroring almost never sends.
            self._decoder_in = self._mp_ctx.Queue(maxsize=128)
            self._decoder_ctrl = self._mp_ctx.Queue(maxsize=32)
            # Completion/error state must never be evicted by large RGB
            # previews.  Keep watchdog-driving messages on their own queue and
            # make the preview queue deliberately disposable.
            self._decoder_status_out = self._mp_ctx.Queue(maxsize=512)
            self._decoder_frame_out = self._mp_ctx.Queue(maxsize=1)
            process = self._mp_ctx.Process(
                target=worker_main,
                args=(
                    self._decoder_in,
                    self._decoder_ctrl,
                    self._decoder_status_out,
                    self._decoder_frame_out,
                    str(log_path()),
                    "full" if self._pipeline_mode == PIPELINE_FULL else "decode_only",
                    self._preview_max_width,
                    self._preview_max_height,
                    self._decoder_thread_count,
                ),
                name=f"uxplay-decoder-{generation}",
                daemon=True,
            )
            trace("decoder-parent", f"starting decoder generation={generation}")
            process.start()
            self._decoder_process = process
            self._decoder_ready.clear()
            now = time.monotonic()
            # A new decoder generation must not inherit pending packet counters
            # from the process it replaced. Otherwise the watchdog sees a
            # phantom outstanding frame and enters a restart loop while the
            # host is waiting for the next keyframe.
            with self._decoder_state_lock:
                self._decoder_last_progress = now
                self._decoder_last_enqueue = 0.0
                self._decoder_last_seq = 0
                self._decoder_done_seq = 0
                self._decoder_preview_min_seq = 0
                self._decoder_pending_since = 0.0
            trace("decoder-parent", f"decoder pid={process.pid}")

    def _stop_decoder_process(self) -> None:
        with self._decoder_restart_lock:
            process = self._decoder_process
            control_queue = self._decoder_ctrl
            self._decoder_process = None
            self._decoder_in = None
            self._decoder_ctrl = None
            self._decoder_status_out = None
            self._decoder_frame_out = None
            if control_queue is not None:
                try:
                    control_queue.put_nowait(("stop",))
                except Exception:
                    pass
            if process is not None:
                process.join(timeout=1.0)
                if process.is_alive():
                    trace("decoder-parent", f"terminate decoder pid={process.pid}")
                    process.terminate()
                    process.join(timeout=1.0)
                try:
                    process.close()
                except Exception:
                    pass

    def _restart_decoder_process(self, reason: str) -> None:
        if self._stop_event.is_set() or self._pipeline_mode == PIPELINE_TRANSPORT_ONLY:
            return
        trace("decoder-parent", f"RESTART reason={reason}")
        self.log_message.emit(f"Decoder process unresponsive; isolated and restarted: {reason}")
        # Set the barrier before stopping the old worker. Otherwise the video
        # thread can enqueue a P-frame into the newly-created decoder during
        # the small restart window.
        self._decoder_needs_keyframe.set()
        self._stop_decoder_process()
        if self._stop_event.is_set():
            return
        self._start_decoder_process()
        if self._decoder_config and self._decoder_ctrl is not None:
            try:
                self._decoder_ctrl.put_nowait(
                    ("config", self._decoder_config, self._last_codec, False)
                )
            except Exception as exc:
                trace("decoder-parent", f"failed to resend config: {exc}")

    def _enqueue_decoder_packet(
        self,
        seq: int,
        codec: int,
        keyframe: bool,
        payload: bytes,
        make_preview: bool,
        pts_ns: int = 0,
    ) -> bool:
        # Last-chance race barrier: a decoder error may be reported after the
        # video thread checked its local state but before it enqueues this
        # packet. Never feed a P-frame into a fresh decoder generation.
        if self._decoder_needs_keyframe.is_set() and not keyframe:
            self._dropped_frames += 1
            trace(
                "decoder-parent",
                f"reject non-keyframe seq={seq}: decoder awaiting IDR",
            )
            return False
        input_queue = self._decoder_in
        process = self._decoder_process
        if input_queue is None or process is None or not process.is_alive():
            trace("decoder-parent", f"cannot enqueue seq={seq}: decoder unavailable")
            self._decoder_needs_keyframe.set()
            return False
        item = ("packet", seq, codec, keyframe, payload, make_preview, pts_ns)
        try:
            # Block briefly instead of dropping immediately: backpressure moves
            # into the 8 MiB video pipe buffer, which is harmless, whereas any
            # dropped packet freezes the picture until the next keyframe (which
            # AirPlay mirroring rarely sends). Never remove already-queued
            # packets here — punching a hole mid-GOP makes the decoder smear.
            input_queue.put(item, timeout=0.5)
        except queue.Full:
            self._dropped_frames += 1
            trace("decoder-parent", f"input queue full; dropping seq={seq}")
            self._decoder_needs_keyframe.set()
            return False
        now = time.monotonic()
        with self._decoder_state_lock:
            # Start the timeout clock when the first outstanding packet is
            # actually enqueued, not when the decoder process was launched.
            # AirPlay may connect many seconds after the receiver becomes
            # READY; using process-ready time caused an immediate false
            # timeout on frame 1.
            was_idle = self._decoder_last_seq <= self._decoder_done_seq
            self._decoder_last_enqueue = now
            self._decoder_last_seq = seq
            if was_idle or self._decoder_pending_since <= 0.0:
                self._decoder_pending_since = now
        if seq <= 5 or keyframe:
            trace(
                "decoder-parent",
                f"enqueued seq={seq} codec={codec} key={keyframe} bytes={len(payload)} preview={make_preview}",
            )
        return True

    def _decoder_output_loop(self) -> None:
        trace("decoder-parent", "output loop enter")
        first_preview_logged = False

        def handle_message(message: tuple[Any, ...], source_queue: Any, source: str) -> None:
            nonlocal first_preview_logged
            if not message:
                return
            current_queue = (
                self._decoder_status_out if source == "status" else self._decoder_frame_out
            )
            # A restart may leave a late item in a previous generation's queue.
            if source_queue is not current_queue:
                trace(
                    "decoder-parent",
                    f"discard stale decoder {source} message kind={message[0]}",
                )
                return

            kind = message[0]
            if kind in ("frame", "done", "error"):
                seq = int(message[1])
                with self._decoder_state_lock:
                    minimum_seq = self._decoder_preview_min_seq
                if seq < minimum_seq:
                    trace(
                        "decoder-parent",
                        f"discard pre-reconfigure {kind} seq={seq} minimum={minimum_seq}",
                    )
                    return

            if source == "status":
                with self._decoder_state_lock:
                    self._decoder_last_progress = time.monotonic()

            if kind == "ready":
                _, version, pid = message
                self._decoder_ready.set()
                self._emit_log(f"Standalone decoder process ready: PID {pid}, PyAV {version}")
                trace("milestone", "DECODER_PROCESS_READY")
            elif kind == "frame":
                _, seq, width, height, stride, raw, decode_ms, convert_ms, pts_ns = message
                self._store_frame(RawFrame(raw, width, height, stride, seq, pts_ns))
                if seq <= 5 or seq % 120 == 0 or decode_ms > 50 or convert_ms > 50:
                    trace(
                        "milestone",
                        f"DECODED_FRAME seq={seq} {width}x{height} "
                        f"decode={decode_ms:.2f}ms convert={convert_ms:.2f}ms",
                    )
                if not first_preview_logged:
                    first_preview_logged = True
                    self.log_message.emit(f"First frame decoded: preview {width}x{height}")
            elif kind == "done":
                _, seq, frame_count, decode_ms = message
                with self._decoder_state_lock:
                    self._decoder_done_seq = max(self._decoder_done_seq, int(seq))
                    if self._decoder_done_seq >= self._decoder_last_seq:
                        self._decoder_pending_since = 0.0
                self._decoded_frames += int(frame_count)
                self._decoder_error_streak = 0
                if seq <= 5 or decode_ms > 250:
                    trace(
                        "decoder-parent",
                        f"done seq={seq} frames={frame_count} dt={decode_ms:.2f}ms",
                    )
            elif kind == "error":
                _, seq, text, dt = message
                with self._decoder_state_lock:
                    self._decoder_done_seq = max(self._decoder_done_seq, int(seq))
                    if self._decoder_done_seq >= self._decoder_last_seq:
                        self._decoder_pending_since = 0.0
                self._decode_errors += 1
                self._decoder_error_streak += 1
                trace("decoder-parent", f"error seq={seq} dt={dt:.2f}ms text={text}")
                if self._decode_errors <= 5 or self._decode_errors % 30 == 0:
                    self.log_message.emit(
                        f"Video decode failed (error #{self._decode_errors}): {text}"
                    )
                # A single corrupt packet in an established decoder can often
                # recover on the next frame. Reformat failures do not damage
                # the compressed reference chain at all. Enter IDR recovery
                # only when the decoder could not open or errors repeat.
                requires_keyframe = text.startswith("decoder open:") or (
                    not text.startswith("reformat:")
                    and self._decoder_error_streak >= 3
                )
                if requires_keyframe:
                    trace(
                        "decoder-parent",
                        f"enter keyframe recovery after error streak={self._decoder_error_streak}",
                    )
                    self._decoder_needs_keyframe.set()
            elif kind == "fatal":
                trace("decoder-parent", f"fatal: {message[1]}")
                self.fatal_error.emit(f"Decoder process error: {message[1]}")

        while not self._stop_event.is_set():
            status_queue = self._decoder_status_out
            frame_queue = self._decoder_frame_out
            if status_queue is None or frame_queue is None:
                time.sleep(0.1)
                continue

            try:
                message = status_queue.get(timeout=0.05)
                handle_message(message, status_queue, "status")
                # Drain status promptly so the watchdog counters cannot lag
                # behind simply because previews are being copied to the GUI.
                while True:
                    message = status_queue.get_nowait()
                    handle_message(message, status_queue, "status")
            except queue.Empty:
                pass
            except (EOFError, OSError, ValueError) as exc:
                trace("decoder-parent", f"status queue closed: {exc}")
                time.sleep(0.1)
                continue

            # The preview queue has size one, but drain defensively and display
            # only the newest frame if a platform briefly exposes more than one.
            latest_frame_message: tuple[Any, ...] | None = None
            try:
                while True:
                    latest_frame_message = frame_queue.get_nowait()
            except queue.Empty:
                pass
            except (EOFError, OSError, ValueError) as exc:
                trace("decoder-parent", f"frame queue closed: {exc}")
            if latest_frame_message is not None:
                handle_message(latest_frame_message, frame_queue, "frame")

        trace("decoder-parent", "output loop exit")

    def _decoder_watchdog_loop(self) -> None:
        trace("decoder-watchdog", "loop enter")
        while not self._stop_event.wait(1.0):
            process = self._decoder_process
            if process is None:
                continue
            if not process.is_alive():
                exitcode = process.exitcode
                self._restart_decoder_process(f"process exited, code {exitcode}")
                continue
            now = time.monotonic()
            with self._decoder_state_lock:
                last_seq = self._decoder_last_seq
                done_seq = self._decoder_done_seq
                pending_since = self._decoder_pending_since
                last_progress = self._decoder_last_progress
            pending = last_seq > done_seq and pending_since > 0.0
            # The timeout begins no earlier than the first outstanding packet.
            # Any result from the decoder refreshes last_progress. This detects
            # a real native-code stall without firing merely because the user
            # waited on the AirPlay picker before starting mirroring.
            reference = max(pending_since, last_progress)
            age = now - reference
            outstanding = max(0, last_seq - done_seq)
            # A single frame may legitimately spend longer in an expensive
            # Windows colour conversion.  Multiple outstanding frames still
            # use the shorter timeout so a true native decoder stall recovers
            # promptly.
            timeout = 12.0 if outstanding == 1 else 6.0
            if pending and age > timeout:
                self._restart_decoder_process(
                    f"no decode progress for {age:.1f}s; last_enqueued={last_seq}, "
                    f"last_done={done_seq}, outstanding={outstanding}"
                )
        trace("decoder-watchdog", "loop exit")

    def _capture_packet(self, payload: bytes, codec: int) -> None:
        if not self._capture_stream or not payload or self._capture_bytes >= self._capture_limit:
            return
        if self._capture_fp is None or self._capture_codec != codec:
            self._close_capture()
            suffix = "h264" if codec == 0 else "h265"
            path = log_path().parent / f"captured_stream_{int(time.time())}.{suffix}"
            try:
                self._capture_fp = path.open("wb")
                self._capture_codec = codec
                self._capture_bytes = 0
                self._capture_since_flush = 0
                trace("capture", f"opened {path}")
            except Exception as exc:
                trace("capture", f"open failed: {exc}")
                self._capture_fp = None
                return
        try:
            remaining = self._capture_limit - self._capture_bytes
            chunk = payload[:remaining]
            self._capture_fp.write(chunk)
            self._capture_bytes += len(chunk)
            self._capture_since_flush += len(chunk)
            # Flush in batches so diagnostics do not perturb every incoming frame.
            if self._capture_since_flush >= 1024 * 1024:
                self._capture_fp.flush()
                self._capture_since_flush = 0
        except Exception as exc:
            trace("capture", f"write failed: {exc}")
            self._close_capture()

    def _close_capture(self) -> None:
        if self._capture_fp is not None:
            try:
                self._capture_fp.flush()
                self._capture_fp.close()
            except Exception:
                pass
            trace("capture", f"closed bytes={self._capture_bytes}")
        self._capture_fp = None
        self._capture_codec = None
        self._capture_since_flush = 0

    def _process_log_loop(self) -> None:
        trace("receiver-stdout", "loop enter")
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            line_count = 0
            for line in process.stdout:
                if self._stop_event.is_set():
                    break
                line = line.rstrip()
                if not line:
                    continue
                line_count += 1
                if line_count <= 500 or line_count % 100 == 0 or "[IMFW-TRACE]" in line:
                    trace("receiver-stdout", line)
                if self._receiver_output_enabled:
                    with self._process_log_lock:
                        self._process_log_buffer.append(line)
        except Exception as exc:
            if self._stop_event.is_set() or self._stopping.is_set():
                trace("receiver-stdout", f"stdout closed during shutdown: {exc}")
            else:
                trace_exception("receiver-stdout", exc)
        trace("receiver-stdout", "loop exit")

    def _process_watch_loop(self) -> None:
        process = self._process
        if process is None:
            return
        return_code = process.wait()
        trace("receiver", f"process exited code={return_code}")
        if not self._stop_event.is_set() and not self._stopping.is_set():
            self._stop_event.set()
            self._write_queue.put(None)
            self._stop_decoder_process()
            self._close_pipe_handles()
            self._set_not_running(f"receiver exited, code {return_code}")
            if return_code != 0:
                self.fatal_error.emit(f"uxplay_receiver.exe exited abnormally, return code: {return_code}")

    def _update_pipe_status(self) -> None:
        trace(
            "pipe",
            f"status ctrl={self._ctrl_connected.is_set()} "
            f"cmd={self._cmd_connected.is_set()} video={self._video_connected.is_set()}",
        )
        if (
            self._ctrl_connected.is_set()
            and self._cmd_connected.is_set()
            and self._video_connected.is_set()
        ):
            self.status_changed.emit("receiver connected — registering AirPlay service…")

    def _set_not_running(self, status: str) -> None:
        was_running = self._running
        self._running = False
        self._ctrl_connected.clear()
        self._cmd_connected.clear()
        self._video_connected.clear()
        self.status_changed.emit(status)
        if was_running:
            self.running_changed.emit(False)
        self._stopping.clear()

    def _close_pipe_handles(self) -> None:
        for attr in ("_ctrl_pipe", "_cmd_pipe", "_video_pipe"):
            handle = getattr(self, attr)
            if handle is not None:
                try:
                    win32file.CloseHandle(handle)
                except Exception as exc:
                    trace("pipe", f"CloseHandle {attr} failed: {exc}")
                setattr(self, attr, None)