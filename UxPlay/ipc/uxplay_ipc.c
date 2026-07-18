/**
 * Windows named-pipe IPC for uxplay_receiver.
 *
 * Video path is fully decoupled from the AirPlay receive thread:
 *   video_process() --> uxplay_ipc_send_video() [copy + enqueue, non-blocking]
 *                                                   |
 *                                          bounded ring queue
 *                                                   |
 *                                       dedicated writer thread --> pipe
 *
 * If the host reads slowly, frames are DROPPED (oldest first) instead of
 * back-pressuring the AirPlay thread, which keeps latency bounded and avoids
 * iPhone stream stalls.
 *
 * On non-Windows builds this is a no-op stub so the same sources compile.
 */

#include "uxplay_ipc.h"

#include <stdio.h>
#include <string.h>
#include <stdlib.h>

#ifdef _WIN32
#  ifndef WIN32_LEAN_AND_MEAN
#    define WIN32_LEAN_AND_MEAN
#  endif
#  include <windows.h>
#else
#  include <unistd.h>
#  include <fcntl.h>
#  include <errno.h>
#endif

static int g_ready = 0;

#ifdef _WIN32

/* Queue depth / memory budget per mode. Kept small for low latency. */
#define QUEUE_CAP_LOW      6
#define QUEUE_CAP_AV       24
#define QUEUE_MAX_NODES    64
#define QUEUE_MAX_BYTES    (16 * 1024 * 1024)

/* Control / metadata pipes use overlapped I/O with this timeout so a stalled
 * host reader can never wedge an AirPlay callback thread indefinitely. */
#define CTRL_IO_TIMEOUT_MS 2000

typedef struct {
    uxplay_video_hdr_t hdr;
    uint8_t *data;
    uint32_t len;
} frame_node_t;

static HANDLE g_ctrl = INVALID_HANDLE_VALUE;
static HANDLE g_video = INVALID_HANDLE_VALUE;
static HANDLE g_meta = INVALID_HANDLE_VALUE;  /* optional metadata pipe */

/* g_lock guards g_ctrl writes + g_ready */
static CRITICAL_SECTION g_lock;
static int g_lock_inited = 0;

/* g_meta_lock guards g_meta writes (independent of ctrl so a slow metadata
 * reader cannot stall control messages, and vice versa) */
static CRITICAL_SECTION g_meta_lock;

/* Video queue synchronization */
static CRITICAL_SECTION g_q_lock;
static CONDITION_VARIABLE g_q_cv;
static frame_node_t g_queue[QUEUE_MAX_NODES];
static int g_q_head = 0;         /* next to pop */
static int g_q_count = 0;
static size_t g_q_bytes = 0;
static int g_q_cap = QUEUE_CAP_LOW;
static int g_mode = UXPLAY_MODE_LOW_LATENCY;
static volatile LONG g_writer_run = 0;
static HANDLE g_writer_thread = NULL;
static HANDLE g_stop_event = NULL;   /* signaled on shutdown to unblock WriteFile */
static volatile LONG64 g_dropped = 0;

/* After a queue overflow we must not feed the host P-frames whose reference
 * frame was discarded: discard everything until the next keyframe and tell the
 * host to reset its decoder. */
static volatile LONG g_waiting_for_keyframe = 0;
static volatile LONG g_stream_reset_pending = 0;

/* access: desired access flags (e.g. GENERIC_WRITE for an inbound pipe).
 * extra_flags: e.g. FILE_FLAG_OVERLAPPED for the video pipe. */
static int connect_pipe(const char *name, HANDLE *out, DWORD access,
                        DWORD readmode, DWORD extra_flags, int max_attempts) {
    for (int attempt = 0; attempt < max_attempts; attempt++) {
        HANDLE h = CreateFileA(name, access, 0, NULL,
                               OPEN_EXISTING, extra_flags, NULL);
        if (h != INVALID_HANDLE_VALUE) {
            if (readmode) {
                DWORD m = readmode;
                SetNamedPipeHandleState(h, &m, NULL, NULL);
            }
            *out = h;
            return 0;
        }
        DWORD err = GetLastError();
        if (err != ERROR_PIPE_BUSY && err != ERROR_FILE_NOT_FOUND) {
            fprintf(stderr, "uxplay_ipc: CreateFile(%s) failed: %lu\n", name, (unsigned long)err);
            return -1;
        }
        if (!WaitNamedPipeA(name, 200)) {
            Sleep(50);
        }
    }
    fprintf(stderr, "uxplay_ipc: timeout connecting to %s\n", name);
    return -1;
}

/* Overlapped write, interruptible by g_stop_event (shutdown) and bounded by
 * timeout_ms (use INFINITE to rely purely on the stop event, e.g. for the video
 * writer thread). A stalled/non-reading host can therefore never wedge a caller
 * forever. */
static int ov_write_all(HANDLE h, const void *buf, DWORD len, DWORD timeout_ms) {
    const uint8_t *p = (const uint8_t *)buf;
    DWORD left = len;
    while (left) {
        OVERLAPPED ov;
        ZeroMemory(&ov, sizeof(ov));
        ov.hEvent = CreateEvent(NULL, TRUE, FALSE, NULL);
        if (!ov.hEvent) return -1;

        DWORD n = 0;
        BOOL ok = WriteFile(h, p, left, NULL, &ov);
        if (!ok && GetLastError() == ERROR_IO_PENDING) {
            HANDLE waits[2] = { ov.hEvent, g_stop_event };
            DWORD nwaits = g_stop_event ? 2 : 1;
            DWORD w = WaitForMultipleObjects(nwaits, waits, FALSE, timeout_ms);
            if (w != WAIT_OBJECT_0) {
                /* stop requested, timeout, or wait failed: cancel and bail */
                CancelIoEx(h, &ov);
                GetOverlappedResult(h, &ov, &n, TRUE);
                CloseHandle(ov.hEvent);
                return -1;
            }
            ok = TRUE;
        } else if (!ok) {
            CloseHandle(ov.hEvent);
            return -1;
        }
        if (!GetOverlappedResult(h, &ov, &n, FALSE) || n == 0) {
            CloseHandle(ov.hEvent);
            return -1;
        }
        CloseHandle(ov.hEvent);
        p += n;
        left -= n;
    }
    return 0;
}

/* Overlapped read, interruptible by g_stop_event and bounded by timeout_ms. */
static int ov_read_all(HANDLE h, void *buf, DWORD len, DWORD timeout_ms) {
    uint8_t *p = (uint8_t *)buf;
    DWORD left = len;
    while (left) {
        OVERLAPPED ov;
        ZeroMemory(&ov, sizeof(ov));
        ov.hEvent = CreateEvent(NULL, TRUE, FALSE, NULL);
        if (!ov.hEvent) return -1;

        DWORD n = 0;
        BOOL ok = ReadFile(h, p, left, NULL, &ov);
        if (!ok && GetLastError() == ERROR_IO_PENDING) {
            HANDLE waits[2] = { ov.hEvent, g_stop_event };
            DWORD nwaits = g_stop_event ? 2 : 1;
            DWORD w = WaitForMultipleObjects(nwaits, waits, FALSE, timeout_ms);
            if (w != WAIT_OBJECT_0) {
                CancelIoEx(h, &ov);
                GetOverlappedResult(h, &ov, &n, TRUE);
                CloseHandle(ov.hEvent);
                return -1;
            }
            ok = TRUE;
        } else if (!ok) {
            CloseHandle(ov.hEvent);
            return -1;
        }
        if (!GetOverlappedResult(h, &ov, &n, FALSE) || n == 0) {
            CloseHandle(ov.hEvent);
            return -1;
        }
        CloseHandle(ov.hEvent);
        p += n;
        left -= n;
    }
    return 0;
}

/* Caller must hold g_q_lock. Pops and frees the oldest node. */
static void queue_drop_oldest_locked(void) {
    if (g_q_count == 0) return;
    frame_node_t *n = &g_queue[g_q_head];
    if (n->data) {
        free(n->data);
        n->data = NULL;
    }
    g_q_bytes -= n->len;
    g_q_head = (g_q_head + 1) % QUEUE_MAX_NODES;
    g_q_count--;
    InterlockedIncrement64(&g_dropped);
}

/* Writer thread: drains queue to the video pipe. */
static DWORD WINAPI writer_main(LPVOID arg) {
    (void)arg;
    for (;;) {
        /* Emit a pending decoder reset to the host (control pipe), decoupled
         * from the video queue so it is delivered even with no frame queued. */
        if (InterlockedExchange(&g_stream_reset_pending, 0)) {
            uxplay_ipc_send_ctrl(UXPLAY_MSG_STREAM_RESET, NULL, 0);
        }

        frame_node_t node;
        EnterCriticalSection(&g_q_lock);
        while (g_q_count == 0 && g_writer_run &&
               !InterlockedCompareExchange(&g_stream_reset_pending, 0, 0)) {
            SleepConditionVariableCS(&g_q_cv, &g_q_lock, INFINITE);
        }
        if (g_q_count == 0 && !g_writer_run) {
            LeaveCriticalSection(&g_q_lock);
            break;
        }
        if (g_q_count == 0) {
            /* woke only to flush a stream-reset; loop to send it */
            LeaveCriticalSection(&g_q_lock);
            continue;
        }
        node = g_queue[g_q_head];
        g_queue[g_q_head].data = NULL;
        g_q_bytes -= node.len;
        g_q_head = (g_q_head + 1) % QUEUE_MAX_NODES;
        g_q_count--;
        LeaveCriticalSection(&g_q_lock);

        /* Write outside all locks so a slow reader cannot block enqueue.
         * Overlapped write is interruptible by g_stop_event on shutdown. */
        int rc = 0;
        HANDLE v = g_video;
        if (v != INVALID_HANDLE_VALUE) {
            if (ov_write_all(v, &node.hdr, sizeof(node.hdr), INFINITE) != 0) {
                rc = -1;
            } else if (node.len && node.data) {
                if (ov_write_all(v, node.data, node.len, INFINITE) != 0) rc = -1;
            }
        } else {
            rc = -1;
        }
        if (node.data) free(node.data);

        if (rc != 0) {
            EnterCriticalSection(&g_lock);
            g_ready = 0;
            LeaveCriticalSection(&g_lock);
            /* keep draining/freeing until shutdown so memory is reclaimed */
        }
    }

    /* Drain remaining nodes on exit */
    EnterCriticalSection(&g_q_lock);
    while (g_q_count > 0) {
        queue_drop_oldest_locked();
    }
    LeaveCriticalSection(&g_q_lock);
    return 0;
}

#endif /* _WIN32 */

int uxplay_ipc_init(const char *ctrl_pipe, const char *video_pipe, const char *meta_pipe) {
#ifdef _WIN32
    if (!g_lock_inited) {
        InitializeCriticalSection(&g_lock);
        InitializeCriticalSection(&g_meta_lock);
        InitializeCriticalSection(&g_q_lock);
        InitializeConditionVariable(&g_q_cv);
        g_lock_inited = 1;
    }
    const char *c = ctrl_pipe && ctrl_pipe[0] ? ctrl_pipe : UXPLAY_IPC_CTRL_PIPE_NAME;
    const char *v = video_pipe && video_pipe[0] ? video_pipe : UXPLAY_IPC_VIDEO_PIPE_NAME;

    /* Control pipe: duplex byte-mode (read hdr, then payload). Overlapped so
     * writes/reads use a timeout and never wedge an AirPlay callback thread. */
    if (connect_pipe(c, &g_ctrl, GENERIC_READ | GENERIC_WRITE,
                     PIPE_READMODE_BYTE, FILE_FLAG_OVERLAPPED, 50) != 0) {
        return -1;
    }
    /* Video pipe: host is PIPE_ACCESS_INBOUND, so client opens WRITE-only,
     * overlapped (so the writer thread can be interrupted on shutdown). */
    if (connect_pipe(v, &g_video, GENERIC_WRITE, 0, FILE_FLAG_OVERLAPPED, 50) != 0) {
        CloseHandle(g_ctrl);
        g_ctrl = INVALID_HANDLE_VALUE;
        return -1;
    }
    /* Metadata pipe: OPTIONAL. WRITE-only byte-mode. ctrl+video already
     * connected, so if the host created a meta pipe it exists by now; use a
     * short retry so an intentionally-absent meta pipe fails fast. */
    if (meta_pipe && meta_pipe[0]) {
        if (connect_pipe(meta_pipe, &g_meta, GENERIC_WRITE, 0, FILE_FLAG_OVERLAPPED, 4) != 0) {
            fprintf(stderr, "uxplay_ipc: metadata pipe unavailable, continuing without it\n");
            g_meta = INVALID_HANDLE_VALUE;
        }
    }
    g_ready = 1;

    /* Start the video writer thread */
    g_q_head = 0;
    g_q_count = 0;
    g_q_bytes = 0;
    InterlockedExchange(&g_waiting_for_keyframe, 0);
    InterlockedExchange(&g_stream_reset_pending, 0);
    if (!g_stop_event) {
        g_stop_event = CreateEvent(NULL, TRUE, FALSE, NULL); /* manual reset */
    } else {
        ResetEvent(g_stop_event);
    }
    if (!g_stop_event) {
        fprintf(stderr, "uxplay_ipc: failed to create stop event\n");
        uxplay_ipc_shutdown();
        return -1;
    }
    g_writer_run = 1;
    g_writer_thread = CreateThread(NULL, 0, writer_main, NULL, 0, NULL);
    if (!g_writer_thread) {
        fprintf(stderr, "uxplay_ipc: failed to start writer thread\n");
        g_writer_run = 0;
        uxplay_ipc_shutdown();
        return -1;
    }

    uxplay_hello_t hello;
    memset(&hello, 0, sizeof(hello));
    hello.proto_version = UXPLAY_IPC_VERSION;
    strncpy(hello.name, "uxplay_receiver", sizeof(hello.name) - 1);
    uxplay_ipc_send_ctrl(UXPLAY_MSG_HELLO, &hello, (uint32_t)sizeof(hello));
    return 0;
#else
    (void)ctrl_pipe;
    (void)video_pipe;
    (void)meta_pipe;
    g_ready = 0;
    return 0;
#endif
}

void uxplay_ipc_shutdown(void) {
#ifdef _WIN32
    /* Stop writer thread first so it stops touching handles.
     * g_stop_event unblocks any in-progress overlapped WriteFile immediately. */
    if (g_writer_thread) {
        EnterCriticalSection(&g_q_lock);
        g_writer_run = 0;
        if (g_stop_event) SetEvent(g_stop_event);
        WakeAllConditionVariable(&g_q_cv);
        LeaveCriticalSection(&g_q_lock);
        WaitForSingleObject(g_writer_thread, 3000);
        CloseHandle(g_writer_thread);
        g_writer_thread = NULL;
    }
    if (g_stop_event) {
        CloseHandle(g_stop_event);
        g_stop_event = NULL;
    }

    if (g_lock_inited) EnterCriticalSection(&g_lock);
    g_ready = 0;
    if (g_ctrl != INVALID_HANDLE_VALUE) {
        CloseHandle(g_ctrl);
        g_ctrl = INVALID_HANDLE_VALUE;
    }
    if (g_video != INVALID_HANDLE_VALUE) {
        CloseHandle(g_video);
        g_video = INVALID_HANDLE_VALUE;
    }
    if (g_lock_inited) LeaveCriticalSection(&g_lock);

    if (g_lock_inited) EnterCriticalSection(&g_meta_lock);
    if (g_meta != INVALID_HANDLE_VALUE) {
        CloseHandle(g_meta);
        g_meta = INVALID_HANDLE_VALUE;
    }
    if (g_lock_inited) LeaveCriticalSection(&g_meta_lock);

    /* Free any nodes that were not drained */
    if (g_lock_inited) {
        EnterCriticalSection(&g_q_lock);
        while (g_q_count > 0) {
            queue_drop_oldest_locked();
        }
        LeaveCriticalSection(&g_q_lock);
    }
#else
    g_ready = 0;
#endif
}

int uxplay_ipc_is_connected(void) {
    return g_ready;
}

void uxplay_ipc_set_mode(int mode) {
#ifdef _WIN32
    if (!g_lock_inited) {
        g_mode = mode;
        g_q_cap = (mode == UXPLAY_MODE_AV) ? QUEUE_CAP_AV : QUEUE_CAP_LOW;
        return;
    }
    EnterCriticalSection(&g_q_lock);
    int old_cap = g_q_cap;
    g_mode = mode;
    g_q_cap = (mode == UXPLAY_MODE_AV) ? QUEUE_CAP_AV : QUEUE_CAP_LOW;
    /* Shrinking the queue (e.g. AV -> low-latency mid-stream) and merely
     * trimming the oldest frames would leave the queue starting on a P-frame
     * whose reference was dropped. Purge the whole backlog and resync the host
     * on the next keyframe instead. */
    if (g_q_cap < old_cap && g_q_count > g_q_cap) {
        while (g_q_count > 0) {
            queue_drop_oldest_locked();
        }
        InterlockedExchange(&g_waiting_for_keyframe, 1);
        InterlockedExchange(&g_stream_reset_pending, 1);
        WakeConditionVariable(&g_q_cv); /* wake writer to emit STREAM_RESET */
    }
    LeaveCriticalSection(&g_q_lock);
#else
    (void)mode;
#endif
}

uint64_t uxplay_ipc_dropped_frames(void) {
#ifdef _WIN32
    return (uint64_t)InterlockedCompareExchange64(&g_dropped, 0, 0);
#else
    return 0;
#endif
}

int uxplay_ipc_send_ctrl(uint16_t type, const void *payload, uint32_t len) {
#ifdef _WIN32
    if (!g_ready || g_ctrl == INVALID_HANDLE_VALUE) return -1;

    /* Message-mode pipes: one WriteFile == one message. Pack hdr+payload. */
    uint32_t total = (uint32_t)sizeof(uxplay_ctrl_hdr_t) + len;
    uint8_t stack[4096];
    uint8_t *buf = stack;
    uint8_t *heap = NULL;
    if (total > sizeof(stack)) {
        heap = (uint8_t *)malloc(total);
        buf = heap;
        if (!buf) return -1;
    }
    uxplay_ctrl_hdr_t *hdr = (uxplay_ctrl_hdr_t *)buf;
    hdr->magic = UXPLAY_IPC_MAGIC;
    hdr->version = (uint16_t)UXPLAY_IPC_VERSION;
    hdr->type = type;
    hdr->payload_len = len;
    if (len && payload) {
        memcpy(buf + sizeof(uxplay_ctrl_hdr_t), payload, len);
    }

    EnterCriticalSection(&g_lock);
    int rc = ov_write_all(g_ctrl, buf, total, CTRL_IO_TIMEOUT_MS);
    if (rc != 0) {
        g_ready = 0;
    }
    LeaveCriticalSection(&g_lock);
    free(heap);
    return rc;
#else
    (void)type; (void)payload; (void)len;
    return 0;
#endif
}

int uxplay_ipc_send_text(uint16_t type, const char *text) {
    if (!text) text = "";
    return uxplay_ipc_send_ctrl(type, text, (uint32_t)strlen(text));
}

int uxplay_ipc_send_metadata(const uxplay_metadata_t *meta, const char *text, uint32_t text_len) {
#ifdef _WIN32
    if (!g_ready || g_meta == INVALID_HANDLE_VALUE || !meta) return -1;
    if (!text) text_len = 0;

    uint32_t body = (uint32_t)sizeof(uxplay_metadata_t) + text_len;
    uint32_t total = (uint32_t)sizeof(uxplay_ctrl_hdr_t) + body;
    uint8_t stack[2048];
    uint8_t *buf = stack;
    uint8_t *heap = NULL;
    if (total > sizeof(stack)) {
        heap = (uint8_t *)malloc(total);
        buf = heap;
        if (!buf) return -1;
    }
    uxplay_ctrl_hdr_t *hdr = (uxplay_ctrl_hdr_t *)buf;
    hdr->magic = UXPLAY_IPC_MAGIC;
    hdr->version = (uint16_t)UXPLAY_IPC_VERSION;
    hdr->type = UXPLAY_MSG_METADATA;
    hdr->payload_len = body;
    memcpy(buf + sizeof(uxplay_ctrl_hdr_t), meta, sizeof(uxplay_metadata_t));
    if (text_len) {
        memcpy(buf + sizeof(uxplay_ctrl_hdr_t) + sizeof(uxplay_metadata_t), text, text_len);
    }

    EnterCriticalSection(&g_meta_lock);
    int rc = ov_write_all(g_meta, buf, total, CTRL_IO_TIMEOUT_MS);
    if (rc != 0) {
        /* metadata pipe is optional: drop it, do NOT tear down the session */
        CloseHandle(g_meta);
        g_meta = INVALID_HANDLE_VALUE;
    }
    LeaveCriticalSection(&g_meta_lock);
    free(heap);
    return rc;
#else
    (void)meta; (void)text; (void)text_len;
    return 0;
#endif
}

int uxplay_ipc_send_coverart(uint16_t format, const void *image, uint32_t len) {
#ifdef _WIN32
    if (!g_ready || g_meta == INVALID_HANDLE_VALUE) return -1;
    if (!image) len = 0;

    uint32_t body = (uint32_t)sizeof(uxplay_coverart_t) + len;
    uint32_t total = (uint32_t)sizeof(uxplay_ctrl_hdr_t) + body;
    /* Cover art is typically tens/hundreds of KB, so always heap-allocate. */
    uint8_t *buf = (uint8_t *)malloc(total);
    if (!buf) return -1;

    uxplay_ctrl_hdr_t *hdr = (uxplay_ctrl_hdr_t *)buf;
    hdr->magic = UXPLAY_IPC_MAGIC;
    hdr->version = (uint16_t)UXPLAY_IPC_VERSION;
    hdr->type = UXPLAY_MSG_COVERART;
    hdr->payload_len = body;

    uxplay_coverart_t *ca = (uxplay_coverart_t *)(buf + sizeof(uxplay_ctrl_hdr_t));
    ca->format = format;
    ca->reserved = 0;
    ca->size = len;
    if (len) {
        memcpy(buf + sizeof(uxplay_ctrl_hdr_t) + sizeof(uxplay_coverart_t), image, len);
    }

    EnterCriticalSection(&g_meta_lock);
    int rc = ov_write_all(g_meta, buf, total, CTRL_IO_TIMEOUT_MS);
    if (rc != 0) {
        CloseHandle(g_meta);
        g_meta = INVALID_HANDLE_VALUE;
    }
    LeaveCriticalSection(&g_meta_lock);
    free(buf);
    return rc;
#else
    (void)format; (void)image; (void)len;
    return 0;
#endif
}

int uxplay_ipc_send_video(const uxplay_video_hdr_t *hdr, const uint8_t *data, uint32_t len) {
#ifdef _WIN32
    if (!g_ready || !g_writer_thread || !hdr) return -1;

    /* A single frame larger than the entire byte budget can never be queued
     * sanely. Drop it *before* allocating a huge copy and resync on the next
     * keyframe. (AirPlay compressed frames are far below this in practice.) */
    if (len > QUEUE_MAX_BYTES) {
        InterlockedIncrement64(&g_dropped);
        InterlockedExchange(&g_waiting_for_keyframe, 1);
        InterlockedExchange(&g_stream_reset_pending, 1);
        EnterCriticalSection(&g_q_lock);
        WakeConditionVariable(&g_q_cv); /* wake writer to emit STREAM_RESET */
        LeaveCriticalSection(&g_q_lock);
        return 1;
    }

    /* Copy payload now: the caller reuses its buffer after we return. */
    uint8_t *copy = NULL;
    if (len) {
        copy = (uint8_t *)malloc(len);
        if (!copy) {
            InterlockedIncrement64(&g_dropped);
            return 1;
        }
        memcpy(copy, data, len);
    }

    frame_node_t node;
    node.hdr = *hdr;
    node.hdr.magic = UXPLAY_IPC_MAGIC;
    node.hdr.version = (uint16_t)UXPLAY_IPC_VERSION;
    node.hdr.payload_len = len;
    node.data = copy;
    node.len = len;

    int is_keyframe = (node.hdr.flags & UXPLAY_VFLAG_KEYFRAME) != 0;

    /* If a previous overflow left us resyncing, discard everything up to the
     * next keyframe (a P-frame here would reference a dropped frame). */
    if (InterlockedCompareExchange(&g_waiting_for_keyframe, 0, 0)) {
        if (!is_keyframe) {
            if (copy) free(copy);
            InterlockedIncrement64(&g_dropped);
            return 1;
        }
        InterlockedExchange(&g_waiting_for_keyframe, 0);
    }

    int dropped = 0;
    EnterCriticalSection(&g_q_lock);

    /* Depth / byte budget exceeded: dropping only the oldest frame(s) would
     * leave the queue starting on a P-frame whose reference was discarded, so
     * the host would decode garbage until the next keyframe. Instead purge the
     * whole backlog, ask the host to reset its decoder, and (if the incoming
     * frame is not itself a keyframe) begin waiting for the next keyframe. */
    if ((g_q_count >= g_q_cap ||
         g_q_count >= QUEUE_MAX_NODES ||
         (g_q_bytes + len) > QUEUE_MAX_BYTES) &&
        g_q_count > 0) {
        while (g_q_count > 0) {
            queue_drop_oldest_locked();
        }
        dropped = 1;
        InterlockedExchange(&g_stream_reset_pending, 1);
        if (!is_keyframe) {
            InterlockedExchange(&g_waiting_for_keyframe, 1);
            WakeConditionVariable(&g_q_cv); /* wake writer to emit STREAM_RESET */
            LeaveCriticalSection(&g_q_lock);
            if (copy) free(copy);
            InterlockedIncrement64(&g_dropped);
            return 1;
        }
        /* keyframe: it becomes the new head of the fresh queue */
    }

    int tail = (g_q_head + g_q_count) % QUEUE_MAX_NODES;
    g_queue[tail] = node;
    g_q_count++;
    g_q_bytes += len;
    WakeConditionVariable(&g_q_cv);
    LeaveCriticalSection(&g_q_lock);

    return dropped ? 1 : 0;
#else
    (void)hdr; (void)data; (void)len;
    return 0;
#endif
}

int uxplay_ipc_poll_host(uint16_t *out_type, void *payload, uint32_t payload_cap, uint32_t *out_len) {
#ifdef _WIN32
    if (!g_ready || g_ctrl == INVALID_HANDLE_VALUE) return -1;

    /* Peek without blocking */
    DWORD avail = 0;
    if (!PeekNamedPipe(g_ctrl, NULL, 0, NULL, &avail, NULL)) {
        g_ready = 0;
        return -1;
    }
    if (avail < sizeof(uxplay_ctrl_hdr_t)) {
        return 0;
    }

    uxplay_ctrl_hdr_t hdr;
    if (ov_read_all(g_ctrl, &hdr, sizeof(hdr), CTRL_IO_TIMEOUT_MS) != 0) {
        g_ready = 0;
        return -1;
    }
    if (hdr.magic != UXPLAY_IPC_MAGIC) {
        g_ready = 0;
        return -1;
    }

    uint8_t stack[4096];
    uint8_t *buf = stack;
    uint8_t *heap = NULL;
    if (hdr.payload_len > sizeof(stack)) {
        heap = (uint8_t *)malloc(hdr.payload_len);
        buf = heap;
        if (!buf) {
            g_ready = 0;
            return -1;
        }
    }
    if (hdr.payload_len) {
        if (ov_read_all(g_ctrl, buf, hdr.payload_len, CTRL_IO_TIMEOUT_MS) != 0) {
            free(heap);
            g_ready = 0;
            return -1;
        }
    }

    if (out_type) *out_type = hdr.type;
    if (out_len) *out_len = hdr.payload_len;
    if (payload && payload_cap && hdr.payload_len) {
        uint32_t n = hdr.payload_len < payload_cap ? hdr.payload_len : payload_cap;
        memcpy(payload, buf, n);
    }
    free(heap);
    return 1;
#else
    (void)out_type; (void)payload; (void)payload_cap; (void)out_len;
    return 0;
#endif
}
