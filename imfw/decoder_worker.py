"""Spawned PyAV decoder worker.

Keeping FFmpeg/PyAV in a separate process has two purposes:
1. a codec open/decode/reformat hang cannot stop the Qt GUI event loop;
2. the diagnostics can identify the exact packet/stage that stopped progressing.

Performance note: every log line used to be written by re-opening the log
file (open/write/flush/close) on every single call. At low FPS this is
invisible, but at 30+ FPS the decoder handles hundreds of NAL packets and
preview frames per second, and repeatedly reopening a file on Windows is slow
enough to make the decoder fall behind the incoming video pipe. Once the pipe
buffer fills up, the native receiver blocks on its write and the whole
AirPlay session appears to freeze. The log file handle is therefore opened
once and reused, and high-frequency diagnostic lines (per-packet watchdog
markers, per-preview-frame reformat logs) are throttled the same way the
decode begin/end logs already were.
"""
from __future__ import annotations

import faulthandler
import os
from pathlib import Path
import queue
import sys
import time
from typing import Any


def _enumerate_loaded_ffmpeg_modules() -> list[str]:
    """Best-effort list of loaded PyAV/FFmpeg DLLs on Windows.

    This catches an easy-to-miss class of failures where an MSYS2 FFmpeg DLL is
    loaded into the Python process instead of the DLL bundled with the PyAV
    wheel.  Such ABI mixing may only become visible when the first decoder is
    opened.
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        enum_modules = psapi.EnumProcessModulesEx
        enum_modules.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.HMODULE),
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.DWORD,
        ]
        enum_modules.restype = wintypes.BOOL
        get_name = psapi.GetModuleFileNameExW
        get_name.argtypes = [
            wintypes.HANDLE,
            wintypes.HMODULE,
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        get_name.restype = wintypes.DWORD
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE

        process = kernel32.GetCurrentProcess()
        modules = (wintypes.HMODULE * 2048)()
        needed = wintypes.DWORD()
        LIST_MODULES_ALL = 0x03
        if not enum_modules(
            process,
            modules,
            ctypes.sizeof(modules),
            ctypes.byref(needed),
            LIST_MODULES_ALL,
        ):
            return []
        count = min(len(modules), needed.value // ctypes.sizeof(wintypes.HMODULE))
        needles = (
            "avcodec",
            "avformat",
            "avutil",
            "swscale",
            "swresample",
            "avfilter",
            "avdevice",
            "av\\",
            "av.pyd",
        )
        output: list[str] = []
        for index in range(count):
            buffer = ctypes.create_unicode_buffer(32768)
            if get_name(process, modules[index], buffer, len(buffer)):
                value = buffer.value
                low = value.lower()
                if any(needle in low for needle in needles):
                    output.append(value)
        return sorted(dict.fromkeys(output))
    except BaseException as exc:
        return [f"<module enumeration failed: {type(exc).__name__}: {exc}>"]


def worker_main(
    input_queue: Any,
    control_queue: Any,
    status_queue: Any,
    frame_queue: Any,
    log_file: str,
    pipeline_mode: str,
    preview_max_width: int,
    preview_max_height: int,
    thread_count: int,
) -> None:
    from datetime import datetime
    import threading

    log_fp: Any = None
    try:
        log_fp = open(log_file, "a", encoding="utf-8", buffering=1)
    except BaseException:
        log_fp = None

    def _log(message: str) -> None:
        if log_fp is None:
            return
        try:
            elapsed = time.monotonic()
            line = (
                f"{datetime.now().isoformat(timespec='milliseconds')} monotonic={elapsed:.6f} "
                f"pid={os.getpid()} thread={threading.current_thread().name}/{threading.get_ident()} "
                f"[decoder-process] {message}\n"
            )
            log_fp.write(line)
            log_fp.flush()
        except Exception:
            pass

    def _put_status(message: tuple[Any, ...]) -> None:
        """Deliver decoder state without silently losing progress messages.

        Preview RGB frames are disposable, but ready/done/error/fatal messages
        drive the parent's watchdog.  Keeping them on a separate queue prevents
        a large preview from evicting a completion notification and causing a
        false decoder restart.
        """
        while True:
            try:
                status_queue.put(message, timeout=0.5)
                return
            except queue.Full:
                continue
            except (EOFError, OSError, ValueError):
                return

    _log(f"worker start; python={sys.version}; exe={sys.executable}; mode={pipeline_mode}")
    _log(f"worker PATH={os.environ.get('PATH', '')}")

    # Windows throttles background/occluded process trees (EcoQoS), which starves
    # this decoder and makes colour conversion spike from ~4ms to ~90ms, causing
    # dropped frames and a frozen/smeared picture. Opt out and raise priority so
    # decoding keeps full speed regardless of the GUI window's focus state.
    try:
        from .winperf import apply_high_performance_profile, boost_current_thread

        for note in apply_high_performance_profile(above_normal_priority=True):
            _log(note)
        for note in boost_current_thread():
            _log(note)
    except BaseException as exc:
        _log(f"winperf initialization failed: {type(exc).__name__}: {exc}")

    stack_path = Path(log_file).with_name(
        f"{Path(log_file).stem}_decoder_stacks_{os.getpid()}.log"
    )
    stack_fp = None
    try:
        stack_fp = stack_path.open("a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=stack_fp, all_threads=True)
        _log(f"decoder stack watchdog file={stack_path}")
    except BaseException as exc:
        _log(f"cannot initialize decoder faulthandler: {type(exc).__name__}: {exc}")
        stack_fp = None

    def arm_native_watchdog(stage: str, timeout: float = 4.5, *, note: bool = False) -> None:
        # The dump_traceback_later/cancel pair is cheap in-memory bookkeeping
        # and always runs so a real native stall is still caught. The disk
        # write is the expensive part, so it is only emitted when `note` is
        # set (i.e. the caller already decided this iteration is worth
        # logging in detail).
        if stack_fp is None:
            return
        try:
            faulthandler.cancel_dump_traceback_later()
            # Do not write a "waiting in ..." line for every normally
            # completed decode/reformat call. Those markers made the stack log
            # look like a continuous failure even though the watchdog was
            # always cancelled a few milliseconds later. A real native stall
            # still produces the faulthandler traceback below after `timeout`.
            faulthandler.dump_traceback_later(
                timeout,
                repeat=False,
                file=stack_fp,
                exit=False,
            )
        except BaseException as exc:
            _log(f"cannot arm decoder watchdog for {stage}: {exc}")

    def cancel_native_watchdog() -> None:
        if stack_fp is None:
            return
        try:
            faulthandler.cancel_dump_traceback_later()
        except BaseException:
            pass

    try:
        import av
    except BaseException as exc:
        _log(f"PyAV import failed: {type(exc).__name__}: {exc}")
        _put_status(("fatal", f"PyAV import failed: {exc}"))
        if stack_fp is not None:
            try:
                stack_fp.close()
            except Exception:
                pass
            try:
                if stack_path.exists() and stack_path.stat().st_size == 0:
                    stack_path.unlink()
            except Exception:
                pass
        if log_fp is not None:
            try:
                log_fp.close()
            except Exception:
                pass
        return

    _log(
        f"PyAV imported; version={getattr(av, '__version__', '?')}; "
        f"path={getattr(av, '__file__', '?')}",
    )
    _log(f"PyAV library_versions={getattr(av, 'library_versions', None)!r}")
    _log(f"PyAV ffmpeg_version_info={getattr(av, 'ffmpeg_version_info', None)!r}")
    for module_path in _enumerate_loaded_ffmpeg_modules():
        _log(f"loaded-media-module(before-open)={module_path}")
    try:
        _put_status(("ready", getattr(av, "__version__", "?"), os.getpid()))
    except Exception:
        pass

    codec_id: int | None = None
    context: Any = None
    config = b""
    first_decode = True
    reopen_on_keyframe = False
    packet_count = 0
    preview_count = 0
    preview_skip_count = 0
    module_paths_logged_after_open = False
    minimum_seq = 0
    stop_requested = False

    def close_context(keep_config: bool = False) -> None:
        nonlocal codec_id, context, config
        if context is not None:
            _log(f"closing decoder context codec={codec_id}")
        context = None
        codec_id = None
        if not keep_config:
            config = b""

    def create_and_open_context(new_codec_id: int, seq: int) -> None:
        nonlocal codec_id, context, module_paths_logged_after_open
        name = "h264" if new_codec_id == 0 else "hevc"
        t0 = time.perf_counter()
        _log(f"CodecContext.create begin seq={seq} codec={name}")
        context = av.CodecContext.create(name, "r")
        _log(
            f"CodecContext.create end seq={seq} codec={name} "
            f"dt={(time.perf_counter()-t0)*1000:.2f}ms",
        )
        try:
            context.thread_type = "SLICE"
            context.thread_count = max(1, int(thread_count))
            _log(
                f"decoder thread options seq={seq} type={context.thread_type} "
                f"count={context.thread_count}",
            )
        except Exception as exc:
            _log(f"thread options rejected seq={seq}: {exc}")
        codec_id = new_codec_id

        # PyAV's decode() implicitly calls open() on the first packet. Calling it
        # explicitly gives us an exact log boundary around avcodec_open2().
        open_start = time.perf_counter()
        _log(f"CodecContext.open begin seq={seq} codec={name}")
        arm_native_watchdog(f"CodecContext.open seq={seq} codec={name}", note=True)
        try:
            context.open()
        finally:
            cancel_native_watchdog()
        _log(
            f"CodecContext.open end seq={seq} codec={name} "
            f"dt={(time.perf_counter()-open_start)*1000:.2f}ms",
        )
        if not module_paths_logged_after_open:
            module_paths_logged_after_open = True
            for module_path in _enumerate_loaded_ffmpeg_modules():
                _log(f"loaded-media-module(after-open)={module_path}")

    def has_parameter_sets(data: bytes, current_codec: int) -> bool:
        found: set[int] = set()
        i = 0
        size = len(data)
        while i + 3 < size:
            prefix = 0
            if data[i : i + 3] == b"\x00\x00\x01":
                prefix = 3
            elif i + 4 <= size and data[i : i + 4] == b"\x00\x00\x00\x01":
                prefix = 4
            if not prefix:
                i += 1
                continue
            pos = i + prefix
            if pos >= size:
                break
            first = data[pos]
            found.add((first & 0x1F) if current_codec == 0 else ((first >> 1) & 0x3F))
            i = pos + 1
        return (
            (7 in found and 8 in found)
            if current_codec == 0
            else (32 in found and 33 in found and 34 in found)
        )

    def handle_control(item: Any) -> bool:
        nonlocal config, reopen_on_keyframe, first_decode
        nonlocal minimum_seq, stop_requested
        if not item:
            return False
        command = item[0]
        if command == "stop":
            _log("stop received")
            stop_requested = True
            return True
        if command == "reconfigure":
            new_config = bytes(item[1])
            codec_hint = item[2] if len(item) > 2 else None
            new_minimum_seq = int(item[3]) if len(item) > 3 else 0
            minimum_seq = max(minimum_seq, new_minimum_seq)
            _log(
                f"priority reconfigure received bytes={len(new_config)} "
                f"codec_hint={codec_hint} minimum_seq={minimum_seq}"
            )
            close_context(keep_config=False)
            config = new_config
            reopen_on_keyframe = False
            first_decode = True
            return False
        if command == "config":
            new_config = bytes(item[1])
            codec_hint = item[2] if len(item) > 2 else None
            force_reopen = bool(item[3]) if len(item) > 3 else False
            same_config = new_config == config
            config = new_config
            _log(
                f"config received bytes={len(config)} codec_hint={codec_hint} "
                f"force_reopen={force_reopen} same={same_config}"
            )
            # VIDEO_CONFIG and the first IDR use different named pipes and can
            # race by microseconds. Defer a genuine parameter-set change until
            # the next keyframe instead of breaking the current GOP.
            if force_reopen and context is not None and not same_config:
                reopen_on_keyframe = True
            return False
        if command in ("reset", "flush"):
            _log(f"{command} received")
            close_context(keep_config=(command == "flush"))
            reopen_on_keyframe = False
            first_decode = True
            minimum_seq = 0
            return False
        _log(f"unknown control command={command!r}")
        return False

    try:
        while True:
            # Commands use their own queue so a rotation/reconfigure is never
            # trapped behind hundreds of compressed video packets. Drain all
            # pending commands before taking the next packet.
            while True:
                try:
                    control_item = control_queue.get_nowait()
                except queue.Empty:
                    break
                except (EOFError, OSError) as exc:
                    _log(f"control queue closed: {exc}")
                    stop_requested = True
                    break
                if handle_control(control_item):
                    break
            if stop_requested:
                break

            try:
                item = input_queue.get(timeout=0.050)
            except queue.Empty:
                continue
            except (EOFError, OSError) as exc:
                _log(f"input queue closed: {exc}")
                break
            if not item:
                continue
            command = item[0]
            if command != "packet":
                # Backward-compatible fallback for an old parent that placed
                # commands on the packet queue.
                handle_control(item)
                if stop_requested:
                    break
                continue

            _, seq, packet_codec, keyframe, payload, make_preview = item[:6]
            pts_ns = int(item[6]) if len(item) > 6 else 0
            if int(seq) < minimum_seq:
                # Fast-forward through pre-rotation packets without invoking
                # FFmpeg. Queue reads are cheap, so the new keyframe reaches the
                # decoder in milliseconds instead of seconds.
                if int(seq) + 1 == minimum_seq or int(seq) % 120 == 0:
                    _log(
                        f"skip stale packet seq={seq} minimum_seq={minimum_seq}"
                    )
                continue
            packet_count += 1
            verbose_packet = first_decode or packet_count <= 5 or packet_count % 120 == 0

            if reopen_on_keyframe and keyframe:
                _log(f"applying changed config at keyframe seq={seq}")
                close_context(keep_config=True)
                reopen_on_keyframe = False
                first_decode = True

            if context is None or codec_id != packet_codec:
                close_context(keep_config=True)
                open_start = time.perf_counter()
                try:
                    create_and_open_context(packet_codec, seq)
                except BaseException as exc:
                    cancel_native_watchdog()
                    dt = (time.perf_counter() - open_start) * 1000.0
                    _log(
                        f"decoder open error seq={seq} dt={dt:.2f}ms "
                        f"{type(exc).__name__}: {exc}",
                    )
                    try:
                        _put_status(("error", seq, f"decoder open: {exc}", dt))
                    except Exception:
                        pass
                    close_context(keep_config=True)
                    first_decode = True
                    continue

            access_unit = bytes(payload)
            if keyframe and config and not has_parameter_sets(access_unit, packet_codec):
                access_unit = config + access_unit

            decode_start = time.perf_counter()
            if verbose_packet:
                _log(
                    f"decode begin seq={seq} codec={packet_codec} key={keyframe} "
                    f"bytes={len(access_unit)} preview={make_preview}",
                )
            arm_native_watchdog(f"CodecContext.decode seq={seq}", note=verbose_packet)
            try:
                frames = context.decode(av.Packet(access_unit))
            except BaseException as exc:
                cancel_native_watchdog()
                dt = (time.perf_counter() - decode_start) * 1000.0
                _log(f"decode error seq={seq} dt={dt:.2f}ms {type(exc).__name__}: {exc}")
                _put_status(("error", seq, str(exc), dt))
                first_decode = False
                continue
            finally:
                cancel_native_watchdog()

            decode_ms = (time.perf_counter() - decode_start) * 1000.0
            slow_decode = decode_ms > 250
            if verbose_packet or slow_decode:
                _log(f"decode end seq={seq} frames={len(frames)} dt={decode_ms:.2f}ms")
            first_decode = False

            if pipeline_mode == "full" and make_preview and frames:
                # If the GUI has not drained previous previews, skip this
                # frame's expensive RGB conversion entirely (each one costs
                # 90-160 ms when Windows throttles a background window). The
                # decode above already happened, so the H.264 reference chain
                # stays intact and the picture never corrupts — the preview
                # rate just dips until the backlog clears.
                try:
                    if frame_queue.full():
                        make_preview = False
                        preview_skip_count += 1
                        if preview_skip_count <= 5 or preview_skip_count % 60 == 0:
                            _log(
                                f"preview skipped seq={seq}: output queue full "
                                f"(total skips={preview_skip_count})"
                            )
                except NotImplementedError:
                    pass

            if pipeline_mode == "full" and make_preview and frames:
                preview_count += 1
                verbose_preview = preview_count <= 5 or preview_count % 120 == 0
                frame = frames[-1]
                width, height = frame.width, frame.height
                scale = min(
                    1.0,
                    preview_max_width / max(1, width),
                    preview_max_height / max(1, height),
                )
                out_width = max(2, int(width * scale))
                out_height = max(2, int(height * scale))
                out_width -= out_width % 2
                out_height -= out_height % 2
                convert_start = time.perf_counter()
                if verbose_preview:
                    _log(f"reformat begin seq={seq} {width}x{height}->{out_width}x{out_height}")
                arm_native_watchdog(f"VideoFrame.reformat seq={seq}", note=verbose_preview)
                try:
                    rgb = frame.reformat(width=out_width, height=out_height, format="rgb24")
                    plane = rgb.planes[0]
                    raw = bytes(plane)
                except BaseException as exc:
                    cancel_native_watchdog()
                    dt = (time.perf_counter() - convert_start) * 1000.0
                    _log(f"reformat error seq={seq} dt={dt:.2f}ms {type(exc).__name__}: {exc}")
                    _put_status(("error", seq, f"reformat: {exc}", dt))
                    continue
                finally:
                    cancel_native_watchdog()
                convert_ms = (time.perf_counter() - convert_start) * 1000.0
                if verbose_preview or convert_ms > 250:
                    _log(
                        f"reformat end seq={seq} bytes={len(raw)} stride={plane.line_size} "
                        f"dt={convert_ms:.2f}ms",
                    )
                # Output queue is intentionally tiny. Discard an old preview
                # instead of blocking the decoder if the GUI is behind.
                message = (
                    "frame",
                    seq,
                    rgb.width,
                    rgb.height,
                    plane.line_size,
                    raw,
                    decode_ms,
                    convert_ms,
                    pts_ns,
                )
                try:
                    frame_queue.put_nowait(message)
                except queue.Full:
                    try:
                        frame_queue.get_nowait()
                    except Exception:
                        pass
                    try:
                        frame_queue.put_nowait(message)
                    except Exception:
                        pass
            _put_status(("done", seq, len(frames), decode_ms))
    finally:
        cancel_native_watchdog()
        close_context()
        _log("worker exit")
        if stack_fp is not None:
            try:
                faulthandler.disable()
            except Exception:
                pass
            try:
                stack_fp.flush()
                stack_fp.close()
            except Exception:
                pass
            # Only keep the stack file when faulthandler actually wrote a dump
            # (i.e. a native stall/crash). Otherwise remove the empty file.
            try:
                if stack_path.exists() and stack_path.stat().st_size == 0:
                    stack_path.unlink()
            except Exception:
                pass
        if log_fp is not None:
            try:
                log_fp.flush()
                log_fp.close()
            except Exception:
                pass