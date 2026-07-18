/**
 * IMFW uxplay_receiver <-> Windows host IPC protocol
 *
 * Control pipe (BYTE stream, duplex): \\.\pipe\IMFW_UxPlayCtrl
 * Video pipe   (BYTE stream, inbound): \\.\pipe\IMFW_UxPlayVideo
 *
 * BOTH pipes are byte-mode. Every message is [fixed header][payload], read as
 * "read header, then read payload_len bytes". (Message-mode pipes were dropped
 * because a header-sized ReadFile on a larger message returns ERROR_MORE_DATA.)
 *
 * Host creates both pipes BEFORE starting uxplay_receiver.exe.
 * Receiver connects as client.
 */

#ifndef UXPLAY_IPC_H
#define UXPLAY_IPC_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define UXPLAY_IPC_CTRL_PIPE_NAME  "\\\\.\\pipe\\IMFW_UxPlayCtrl"
#define UXPLAY_IPC_VIDEO_PIPE_NAME "\\\\.\\pipe\\IMFW_UxPlayVideo"
#define UXPLAY_IPC_META_PIPE_NAME  "\\\\.\\pipe\\IMFW_UxPlayMeta"

#define UXPLAY_IPC_MAGIC   0x49584657u  /* 'IMFW' */
#define UXPLAY_IPC_VERSION 1u

/* Control message types (host <-> receiver) */
typedef enum {
    UXPLAY_MSG_HELLO          = 1,  /* receiver -> host after connect */
    UXPLAY_MSG_READY          = 2,  /* Bonjour registered, waiting */
    UXPLAY_MSG_CLIENT_CONNECT = 3,  /* AirPlay client connected */
    UXPLAY_MSG_CLIENT_DROP    = 4,  /* AirPlay client disconnected */
    UXPLAY_MSG_MIRROR_START   = 5,  /* mirror video stream started */
    UXPLAY_MSG_MIRROR_STOP    = 6,  /* mirror video stream stopped */
    UXPLAY_MSG_ERROR          = 7,  /* fatal / recoverable error text */
    UXPLAY_MSG_LOG            = 8,  /* optional log line */
    UXPLAY_MSG_SHUTDOWN       = 9,  /* host -> receiver: quit */
    UXPLAY_MSG_SET_MODE       = 10, /* host -> receiver: latency mode */
    UXPLAY_MSG_PING           = 11,
    UXPLAY_MSG_PONG           = 12,
    UXPLAY_MSG_VIDEO_FORMAT   = 13, /* receiver -> host: uxplay_video_format_t
                                       (codec/size/rotation/fps changed) */
    UXPLAY_MSG_VIDEO_FLUSH    = 14, /* receiver -> host: decoder flush requested */
    UXPLAY_MSG_STREAM_RESET   = 15, /* receiver -> host: clear decoder queue,
                                       discard until next keyframe */
    UXPLAY_MSG_VIDEO_CONFIG   = 16, /* receiver -> host: Annex-B parameter sets
                                       (SPS/PPS or VPS/SPS/PPS) as raw payload */
    UXPLAY_MSG_METADATA       = 17, /* receiver -> host (META pipe): parsed DMAP
                                       "Now Playing" info, uxplay_metadata_t +
                                       full UTF-8 text */
    UXPLAY_MSG_COVERART       = 18, /* receiver -> host (META pipe): album cover
                                       art, uxplay_coverart_t + raw image bytes.
                                       size == 0 means "clear current artwork". */
} uxplay_msg_type_t;

/* Image container hint for UXPLAY_MSG_COVERART. */
typedef enum {
    UXPLAY_IMG_UNKNOWN = 0,
    UXPLAY_IMG_JPEG    = 1,
    UXPLAY_IMG_PNG     = 2,
} uxplay_img_format_t;

/* Latency / AV modes */
typedef enum {
    UXPLAY_MODE_LOW_LATENCY = 0, /* drop late frames, sync=false, minimal queue */
    UXPLAY_MODE_AV          = 1, /* A/V sync preferred (default UxPlay behavior) */
} uxplay_latency_mode_t;

#pragma pack(push, 1)

typedef struct {
    uint32_t magic;      /* UXPLAY_IPC_MAGIC */
    uint16_t version;    /* UXPLAY_IPC_VERSION */
    uint16_t type;       /* uxplay_msg_type_t */
    uint32_t payload_len;
} uxplay_ctrl_hdr_t;

/* UXPLAY_MSG_HELLO payload */
typedef struct {
    uint32_t proto_version;
    char     name[64];
} uxplay_hello_t;

/* UXPLAY_MSG_CLIENT_CONNECT payload */
typedef struct {
    char device_id[64];
    char model[64];
    char name[128];
} uxplay_client_info_t;

/* UXPLAY_MSG_SET_MODE / READY may carry this */
typedef struct {
    uint32_t mode; /* uxplay_latency_mode_t */
} uxplay_mode_t;

/* UXPLAY_MSG_VIDEO_FORMAT payload.
 * width/height are the *encoded* frame dimensions. For AirPlay mirroring,
 * orientation changes are conveyed as width/height swapping (portrait<->
 * landscape), so the host should remap pointer coordinates using these.
 * rotation is a best-effort extra hint (0/90/180/270), usually 0. */
typedef struct {
    uint16_t codec;      /* 0=H264, 1=H265 */
    uint16_t rotation;   /* degrees: 0,90,180,270 (best effort) */
    uint32_t width;      /* encoded width  (pixels) */
    uint32_t height;     /* encoded height (pixels) */
    uint32_t fps;        /* requested/estimated fps, 0 if unknown */
    uint32_t profile;    /* codec profile if known, else 0 */
    uint32_t color;      /* 0=unknown,1=bt601,2=bt709,3=bt2020 (best effort) */
    uint32_t mode;       /* current uxplay_latency_mode_t */
} uxplay_video_format_t;

/* UXPLAY_MSG_METADATA payload (on the META pipe):
 *   [uxplay_metadata_t]  fixed structured fields (best effort; empty if unknown)
 *   [UTF-8 text]         payload_len - sizeof(uxplay_metadata_t) bytes of the
 *                        full parsed "Now Playing" text ("Title: ..\nArtist:
 *                        ..\n"), NOT NUL-terminated.
 * All char fields are UTF-8 and NUL-terminated within their fixed buffers. */
typedef struct {
    char title[256];
    char artist[256];
    char album[256];
    char genre[128];
} uxplay_metadata_t;

/* UXPLAY_MSG_COVERART payload (on the META pipe):
 *   [uxplay_coverart_t] then [size] raw image bytes (JPEG/PNG as sent by iOS).
 * size == 0 (and no trailing bytes) means the current artwork should be
 * cleared (e.g. playback stopped). */
typedef struct {
    uint16_t format;    /* uxplay_img_format_t */
    uint16_t reserved;
    uint32_t size;      /* image byte count following this struct */
} uxplay_coverart_t;

/* UXPLAY_MSG_ERROR / LOG: UTF-8 text follows header (payload_len bytes, not NUL-terminated required) */
/* UXPLAY_MSG_VIDEO_CONFIG: raw Annex-B parameter-set bytes follow header. */

/* Video frame header on video pipe (followed by payload_len bytes of Annex-B NALs) */
typedef struct {
    uint32_t magic;       /* UXPLAY_IPC_MAGIC */
    uint16_t version;
    uint16_t codec;       /* 0=H264, 1=H265 */
    uint32_t width;       /* 0 if unknown */
    uint32_t height;      /* 0 if unknown */
    uint64_t pts_ns;      /* NTP-derived presentation time (ns) */
    uint64_t seq;         /* monotonic frame sequence */
    uint32_t flags;       /* bit0: keyframe / IDR-ish (best effort) */
    uint32_t payload_len; /* Annex-B NAL bytes following this header */
} uxplay_video_hdr_t;

#define UXPLAY_VFLAG_KEYFRAME 0x1u

#pragma pack(pop)

/* Receiver-side API.
 * meta_pipe may be NULL/empty to disable the (optional) metadata pipe; the
 * ctrl+video pipes are mandatory. Failure to connect the meta pipe is not
 * fatal (a warning is logged and metadata is simply not forwarded). */
int  uxplay_ipc_init(const char *ctrl_pipe, const char *video_pipe, const char *meta_pipe);
void uxplay_ipc_shutdown(void);
int  uxplay_ipc_is_connected(void);

int  uxplay_ipc_send_ctrl(uint16_t type, const void *payload, uint32_t len);
int  uxplay_ipc_send_text(uint16_t type, const char *text);

/* Send parsed DMAP metadata on the META pipe. text may be NULL.
 * Returns 0 on success, -1 if the meta pipe is not connected / write failed.
 * A failed metadata send never affects the ctrl/video paths. */
int  uxplay_ipc_send_metadata(const uxplay_metadata_t *meta, const char *text, uint32_t text_len);

/* Send album cover art on the META pipe. format is a uxplay_img_format_t hint.
 * Pass image=NULL,len=0 to tell the host to clear the current artwork.
 * Returns 0 on success, -1 if the meta pipe is not connected / write failed. */
int  uxplay_ipc_send_coverart(uint16_t format, const void *image, uint32_t len);

/* Enqueue a video frame for asynchronous delivery.
 * NON-BLOCKING: copies the frame into a bounded queue and returns immediately,
 * so the AirPlay receive thread is never stalled by a slow host reader.
 * A dedicated writer thread drains the queue to the pipe.
 * If the queue is full the oldest frame(s) are dropped (in low-latency mode a
 * whole GOP tail is discarded until the queue fits). Returns 0 on enqueue,
 * 1 if the frame was dropped, -1 if IPC is down. */
int  uxplay_ipc_send_video(const uxplay_video_hdr_t *hdr, const uint8_t *data, uint32_t len);

/* Select latency mode: affects queue depth and drop policy.
 * UXPLAY_MODE_LOW_LATENCY: shallow queue, aggressive drop.
 * UXPLAY_MODE_AV:          deeper queue, smoother playback. */
void uxplay_ipc_set_mode(int mode);

/* Diagnostics: total frames dropped so far because the queue was full. */
uint64_t uxplay_ipc_dropped_frames(void);

/* Non-blocking poll of host->receiver control messages.
 * Returns 1 if a message was consumed, 0 if none, -1 on disconnect/error.
 * For SHUTDOWN / SET_MODE, fills *out_type and optional payload buffer. */
int  uxplay_ipc_poll_host(uint16_t *out_type, void *payload, uint32_t payload_cap, uint32_t *out_len);

#ifdef __cplusplus
}
#endif

#endif /* UXPLAY_IPC_H */
