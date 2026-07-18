"""Apply high-granularity IMFW trace markers to the modified UxPlay receiver.

Usage:
    python apply_receiver_trace.py D:\\IMFW\\UxPlay

The script creates .trace_backup files and is idempotent. It intentionally
normalizes the two edited files to CRLF on Windows and LF elsewhere.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys

MARKER = "[IMFW-TRACE]"


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one match, found {count}")
    return text.replace(old, new, 1)


def patch_uxplay(path: Path) -> None:
    original = path.read_text(encoding="utf-8")
    if MARKER in original:
        print(f"Already patched: {path}")
        return
    text = original
    text = replace_once(
        text,
        "    uxplay_ipc_send_ctrl(UXPLAY_MSG_VIDEO_FORMAT, &f, (uint32_t)sizeof(f));",
        '''    fprintf(stderr, "[IMFW-TRACE] VIDEO_FORMAT send begin codec=%u size=%ux%u fps=%u\\n",
            (unsigned)f.codec, (unsigned)f.width, (unsigned)f.height, (unsigned)f.fps);
    fflush(stderr);
    int format_rc = uxplay_ipc_send_ctrl(UXPLAY_MSG_VIDEO_FORMAT, &f, (uint32_t)sizeof(f));
    fprintf(stderr, "[IMFW-TRACE] VIDEO_FORMAT send end rc=%d\\n", format_rc);
    fflush(stderr);''',
        "VIDEO_FORMAT",
    )
    text = replace_once(
        text,
        "            uxplay_ipc_send_ctrl(UXPLAY_MSG_MIRROR_START, NULL, 0);",
        '''            fprintf(stderr, "[IMFW-TRACE] MIRROR_START send begin len=%d\\n", data->data_len);
            fflush(stderr);
            int mirror_rc = uxplay_ipc_send_ctrl(UXPLAY_MSG_MIRROR_START, NULL, 0);
            fprintf(stderr, "[IMFW-TRACE] MIRROR_START send end rc=%d\\n", mirror_rc);
            fflush(stderr);''',
        "MIRROR_START",
    )
    text = replace_once(
        text,
        "        ipc_scan_and_cache(data->data, data->data_len, is265, &key, &has_sps);",
        '''        uint64_t trace_next_seq = ipc_video_seq + 1;
        bool trace_frame = (trace_next_seq <= 10 || (trace_next_seq % 120) == 0);
        if (trace_frame) {
            fprintf(stderr, "[IMFW-TRACE] scan begin next_seq=%llu codec=%s len=%d\\n",
                    (unsigned long long)trace_next_seq, is265 ? "h265" : "h264", data->data_len);
            fflush(stderr);
        }
        ipc_scan_and_cache(data->data, data->data_len, is265, &key, &has_sps);
        if (trace_frame || key) {
            fprintf(stderr, "[IMFW-TRACE] scan end next_seq=%llu key=%d has_sps=%d changed=%d\\n",
                    (unsigned long long)trace_next_seq, (int)key, (int)has_sps, (int)g_ps_changed);
            fflush(stderr);
        }''',
        "NAL scan",
    )
    text = replace_once(
        text,
        "                uxplay_ipc_send_ctrl(UXPLAY_MSG_VIDEO_CONFIG, cfg.data(), (uint32_t)cfg.size());",
        '''                fprintf(stderr, "[IMFW-TRACE] VIDEO_CONFIG send begin bytes=%u\\n", (unsigned)cfg.size());
                fflush(stderr);
                int config_rc = uxplay_ipc_send_ctrl(UXPLAY_MSG_VIDEO_CONFIG, cfg.data(), (uint32_t)cfg.size());
                fprintf(stderr, "[IMFW-TRACE] VIDEO_CONFIG send end rc=%d\\n", config_rc);
                fflush(stderr);''',
        "VIDEO_CONFIG",
    )
    text = replace_once(
        text,
        '''        if (uxplay_ipc_send_video(&hdr, out, outlen) < 0) {
            LOGE("IPC down; host may have disconnected");
        }''',
        '''        if (trace_frame || key) {
            fprintf(stderr, "[IMFW-TRACE] video enqueue begin seq=%llu bytes=%u key=%d\\n",
                    (unsigned long long)hdr.seq, (unsigned)outlen, (int)key);
            fflush(stderr);
        }
        int video_rc = uxplay_ipc_send_video(&hdr, out, outlen);
        if (trace_frame || key) {
            fprintf(stderr, "[IMFW-TRACE] video enqueue end seq=%llu rc=%d\\n",
                    (unsigned long long)hdr.seq, video_rc);
            fflush(stderr);
        }
        if (video_rc < 0) {
            LOGE("IPC down; host may have disconnected");
        }''',
        "video enqueue",
    )
    backup = path.with_suffix(path.suffix + ".trace_backup")
    if not backup.exists():
        shutil.copy2(path, backup)
    newline = "\r\n" if sys.platform == "win32" else "\n"
    path.write_text(text, encoding="utf-8", newline=newline)
    print(f"Patched: {path}")


def patch_ipc(path: Path) -> None:
    original = path.read_text(encoding="utf-8")
    if MARKER in original:
        print(f"Already patched: {path}")
        return
    old = '''        if (v != INVALID_HANDLE_VALUE) {
            if (ov_write_all(v, &node.hdr, sizeof(node.hdr)) != 0) {
                rc = -1;
            } else if (node.len && node.data) {
                if (ov_write_all(v, node.data, node.len) != 0) rc = -1;
            }
        } else {'''
    new = '''        if (v != INVALID_HANDLE_VALUE) {
            int trace_this = (node.hdr.seq <= 10 || (node.hdr.flags & UXPLAY_VFLAG_KEYFRAME));
            if (trace_this) {
                fprintf(stderr, "[IMFW-TRACE] writer header begin seq=%llu bytes=%u\\n",
                        (unsigned long long)node.hdr.seq, (unsigned)sizeof(node.hdr));
                fflush(stderr);
            }
            if (ov_write_all(v, &node.hdr, sizeof(node.hdr)) != 0) {
                rc = -1;
            } else if (node.len && node.data) {
                if (trace_this) {
                    fprintf(stderr, "[IMFW-TRACE] writer payload begin seq=%llu bytes=%u\\n",
                            (unsigned long long)node.hdr.seq, (unsigned)node.len);
                    fflush(stderr);
                }
                if (ov_write_all(v, node.data, node.len) != 0) rc = -1;
            }
            if (trace_this) {
                fprintf(stderr, "[IMFW-TRACE] writer end seq=%llu rc=%d\\n",
                        (unsigned long long)node.hdr.seq, rc);
                fflush(stderr);
            }
        } else {'''
    text = replace_once(original, old, new, "video writer")
    backup = path.with_suffix(path.suffix + ".trace_backup")
    if not backup.exists():
        shutil.copy2(path, backup)
    newline = "\r\n" if sys.platform == "win32" else "\n"
    path.write_text(text, encoding="utf-8", newline=newline)
    print(f"Patched: {path}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source_root", type=Path, help="UxPlay source root containing uxplay.cpp and ipc/")
    args = parser.parse_args()
    root = args.source_root.expanduser().resolve()
    uxplay = root / "uxplay.cpp"
    ipc = root / "ipc" / "uxplay_ipc.c"
    if not uxplay.is_file() or not ipc.is_file():
        parser.error(f"not a modified UxPlay source root: {root}")
    patch_uxplay(uxplay)
    patch_ipc(ipc)
    print("Done. Rebuild uxplay_receiver.exe and reproduce in Diagnostic V5; -d is optional.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
