/*
 * Route B prototype: talk directly to SHARP IS01's dtv.server via /dev/binder,
 * register a fake ISurface (android.ui.ISurface), receive IMemoryHeap frames,
 * and verify mmap() + POST_BUFFER under shell (no root).
 *
 * Zero external libraries, zero division, zero globals/string literals.
 * Usage:
 *   dtvstream <physical_ch>
 */

typedef unsigned char  u8;
typedef unsigned short u16;
typedef unsigned int   u32;
typedef int            s32;

#define SYS_exit      1
#define SYS_read      3
#define SYS_write     4
#define SYS_open      5
#define SYS_close     6
#define SYS_ioctl     54
#define SYS_fcntl     55
#define SYS_munmap    91
#define SYS_nanosleep 162
#define SYS_poll      168
#define SYS_mmap2     192
#define SYS_socket    281
#define SYS_bind      282
#define SYS_listen    284
#define SYS_accept    285
#define SYS_send      289
#define SYS_recv      291
#define SYS_setsockopt 294

#define O_RDWR        2
#define O_WRONLY      1
#define O_CREAT       0x40
#define O_TRUNC       0x200
#define O_NONBLOCK    0x800
#define F_SETFL       4
#define POLLIN        1
#define PROT_READ     1
#define PROT_WRITE    2
#define MAP_SHARED    1
#define MAP_PRIVATE   2
#define MAP_ANONYMOUS 0x20

#define AF_INET       2
#define SOCK_STREAM   1
#define SOL_SOCKET    1
#define SO_REUSEADDR  2
#define IPPROTO_TCP   6
#define TCP_NODELAY   1
#define MSG_NOSIGNAL  0x4000
#define EINTR         4
#define EAGAIN        11

#define VID_PORT      15557u
#define CTRL_PORT     15558u
#define OUT_W         320u
#define OUT_H         180u
#define OUT_Y_SIZE    57600u
#define OUT_UV_SIZE   14400u
#define OUT_FRAME_SZ  86400u

/* Android 1.6 /dev/binder ioctls & commands (ARM 32-bit) */
#define BINDER_WRITE_READ      0xc0186201u
#define BINDER_SET_MAX_THREADS 0x40046205u

#define BC_TRANSACTION  0x40286300u
#define BC_REPLY        0x40286301u
#define BC_FREE_BUFFER  0x40046303u
#define BC_INCREFS      0x40046304u
#define BC_ACQUIRE      0x40046305u
#define BC_RELEASE      0x40046306u
#define BC_DECREFS      0x40046307u
#define BC_INCREFS_DONE 0x40086308u
#define BC_ACQUIRE_DONE 0x40086309u
#define BC_ENTER_LOOPER 0x0000630cu

#define BR_ERROR                0x80047200u
#define BR_OK                   0x00007201u
#define BR_TRANSACTION          0x80287202u
#define BR_REPLY                0x80287203u
#define BR_DEAD_REPLY           0x00007205u
#define BR_TRANSACTION_COMPLETE 0x00007206u
#define BR_INCREFS              0x80087207u
#define BR_ACQUIRE              0x80087208u
#define BR_RELEASE              0x80087209u
#define BR_DECREFS              0x8008720au
#define BR_NOOP                 0x0000720cu
#define BR_SPAWN_LOOPER         0x0000720du
#define BR_DEAD_BINDER          0x8004720fu
#define BR_FAILED_REPLY         0x00007211u

#define BINDER_TYPE_BINDER 0x73622a85u
#define BINDER_TYPE_HANDLE 0x73682a85u
#define BINDER_TYPE_FD     0x66642a85u
#define FLAT_BINDER_FLAGS  0x0000017fu
#define TF_ONE_WAY         0x01u
#define TF_ACCEPT_FDS      0x10u

#define FAKE_LISTENER_PTR  0x11110001u
#define FAKE_ISURFACE_PTR  0x22220002u

/* DTV message IDs */
#define MSG_CREATE_REQ                0x10000000u
#define MSG_RELEASE_REQ               0x10000001u
#define MSG_START_BROADCAST_REQ       0x10000004u
#define MSG_TERMINATE_BROADCAST_REQ   0x10000005u
#define MSG_SELECT_CHANNEL_REQ        0x10000006u
#define MSG_SET_SCREEN_DISPLAY_REQ    0x1000000cu
#define MSG_CONTROL_SCREEN_DISP_REQ   0x10000011u
#define MSG_CONTROL_DECODE_SCREEN_REQ 0x10000012u
#define MSG_CONTROL_DECODE_AUDIO_REQ  0x10000016u
#define MSG_RELEASE_SYNC_REQ          0x10000038u
#define MSG_TERMINATE_SYNC_REQ        0x1000003au

struct binder_write_read {
    u32 write_size;
    u32 write_consumed;
    u32 write_buffer;
    u32 read_size;
    u32 read_consumed;
    u32 read_buffer;
};

struct binder_transaction_data {
    u32 target;
    u32 cookie;
    u32 code;
    u32 flags;
    s32 sender_pid;
    u32 sender_euid;
    u32 data_size;
    u32 offsets_size;
    u32 data_ptr;
    u32 offsets_ptr;
};

struct flat_binder_object {
    u32 type;
    u32 flags;
    u32 handle_or_binder;
    u32 cookie;
};

struct timespec_abi {
    s32 tv_sec;
    s32 tv_nsec;
};

struct pollfd_abi {
    s32 fd;
    short events;
    short revents;
};

struct sockaddr_in_abi {
    u16 sin_family;
    u16 sin_port;
    u32 sin_addr;
    u8  sin_zero[8];
};

struct state {
    s32 bfd;
    u32 dtv_handle;
    u32 dtvsv_handle;
    u32 has_dtvsv_handle;
    u32 last_reply_code;
    u32 last_reply_result;
    u32 physical_ch;
    u32 heap_handle;
    s32 heap_fd;
    u32 heap_size;
    u32 heap_flags;
    u8 *heap_map;
    u8 *out_buf;
    s32 vid_srv_fd;
    s32 ctrl_srv_fd;
    s32 vid_cli_fd;
    u32 stream_mode;
    u32 audio_on;
    u32 quit_flag;
    u32 buf_w;
    u32 buf_h;
    u32 buf_hs;
    u32 buf_vs;
    u32 buf_fmt;
    u32 buf_multi;
    u32 frame_saved;
    u32 post_count;
    u32 txn_count;
    u8  write_buf[4096];
    u8  read_buf[8192];
    u8  parcel_buf[1024];
    u32 offsets_buf[32];
    u8  reply_buf[256];
    u32 reply_offs[8];
    u8  log_buf[256];
};

static inline s32 sys1(s32 nr, u32 a0) {
    register s32 r7 __asm__("r7") = nr;
    register u32 r0 __asm__("r0") = a0;
    __asm__ volatile("svc #0" : "+r"(r0) : "r"(r7) : "memory");
    return (s32)r0;
}

static inline s32 sys2(s32 nr, u32 a0, u32 a1) {
    register s32 r7 __asm__("r7") = nr;
    register u32 r0 __asm__("r0") = a0;
    register u32 r1 __asm__("r1") = a1;
    __asm__ volatile("svc #0" : "+r"(r0) : "r"(r7), "r"(r1) : "memory");
    return (s32)r0;
}

static inline s32 sys3(s32 nr, u32 a0, u32 a1, u32 a2) {
    register s32 r7 __asm__("r7") = nr;
    register u32 r0 __asm__("r0") = a0;
    register u32 r1 __asm__("r1") = a1;
    register u32 r2 __asm__("r2") = a2;
    __asm__ volatile("svc #0" : "+r"(r0) : "r"(r7), "r"(r1), "r"(r2) : "memory");
    return (s32)r0;
}

static inline s32 sys4(s32 nr, u32 a0, u32 a1, u32 a2, u32 a3) {
    register s32 r7 __asm__("r7") = nr;
    register u32 r0 __asm__("r0") = a0;
    register u32 r1 __asm__("r1") = a1;
    register u32 r2 __asm__("r2") = a2;
    register u32 r3 __asm__("r3") = a3;
    __asm__ volatile("svc #0" : "+r"(r0) : "r"(r7), "r"(r1), "r"(r2), "r"(r3) : "memory");
    return (s32)r0;
}

static inline s32 sys5(s32 nr, u32 a0, u32 a1, u32 a2, u32 a3, u32 a4) {
    register s32 r7 __asm__("r7") = nr;
    register u32 r0 __asm__("r0") = a0;
    register u32 r1 __asm__("r1") = a1;
    register u32 r2 __asm__("r2") = a2;
    register u32 r3 __asm__("r3") = a3;
    register u32 r4 __asm__("r4") = a4;
    __asm__ volatile("svc #0" : "+r"(r0) : "r"(r7), "r"(r1), "r"(r2), "r"(r3), "r"(r4) : "memory");
    return (s32)r0;
}

static void sleep_ms(u32 ms) {
    struct timespec_abi ts;
    ts.tv_sec = 0;
    if (ms >= 1000u) {
        ts.tv_sec = 1;
        ms -= 1000u;
    }
    ts.tv_nsec = (s32)(ms * 1000000u);
    (void)sys2(SYS_nanosleep, (u32)&ts, 0u);
}

static void release_heap(struct state *st) {
    if (st->heap_map && st->heap_size > 0u) {
        (void)sys2(SYS_munmap, (u32)st->heap_map, st->heap_size);
        st->heap_map = 0;
    }
    if (st->heap_fd >= 0) {
        (void)sys1(SYS_close, (u32)st->heap_fd);
        st->heap_fd = -1;
    }
    st->heap_size = 0u;
    st->heap_handle = 0u;
}

static s32 send_all(s32 fd, const u8 *buf, u32 len) {
    u32 sent = 0;
    while (sent < len) {
        s32 r = sys4(SYS_send, (u32)fd, (u32)(buf + sent), len - sent, MSG_NOSIGNAL);
        if (r == -EINTR) continue;
        if (r <= 0) return -1;
        sent += (u32)r;
    }
    return 0;
}

static s32 make_tcp_listener(u32 port) {
    s32 fd = sys3(SYS_socket, AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return fd;
    u32 one = 1u;
    (void)sys5(SYS_setsockopt, (u32)fd, SOL_SOCKET, SO_REUSEADDR, (u32)&one, 4u);
    struct sockaddr_in_abi addr;
    u32 zi;
    for (zi = 0; zi < (u32)sizeof(addr); zi++) ((volatile u8 *)&addr)[zi] = 0;
    addr.sin_family = AF_INET;
    addr.sin_port = (u16)(((port & 0xffu) << 8) | ((port >> 8) & 0xffu));
    addr.sin_addr = 0x0100007fu; /* 127.0.0.1 */
    if (sys3(SYS_bind, (u32)fd, (u32)&addr, sizeof(addr)) < 0) {
        (void)sys1(SYS_close, (u32)fd);
        return -2;
    }
    if (sys2(SYS_listen, (u32)fd, 4u) < 0) {
        (void)sys1(SYS_close, (u32)fd);
        return -3;
    }
    (void)sys3(SYS_fcntl, (u32)fd, F_SETFL, O_NONBLOCK);
    return fd;
}

static u32 convert_nv21_to_yuv420p(struct state *st, u32 offset) {
    if (!st->heap_map || !st->out_buf) return 0u;
    u32 hs = st->buf_hs ? st->buf_hs : 320u;
    u32 vs = st->buf_vs ? st->buf_vs : 192u;
    if (hs < OUT_W || vs < OUT_H) return 0u;
    u32 y_plane_sz = hs * vs;
    u32 need_end = offset + y_plane_sz + (hs * 90u);
    if (need_end < offset || need_end > st->heap_size) return 0u;

    const u8 *src_y = st->heap_map + offset;
    u8 *dst_y = st->out_buf;
    u32 y;
    for (y = 0; y < OUT_H; y++) {
        const u32 *sy = (const u32 *)(src_y + y * hs);
        u32 *dy = (u32 *)(dst_y + y * OUT_W);
        u32 x;
        for (x = 0; x < 80u; x++) {
            dy[x] = sy[x];
        }
    }

    const u8 *src_uv = st->heap_map + offset + y_plane_sz;
    u8 *dst_u = st->out_buf + OUT_Y_SIZE;
    u8 *dst_v = st->out_buf + OUT_Y_SIZE + OUT_UV_SIZE;
    for (y = 0; y < 90u; y++) {
        const u8 *su = src_uv + y * hs;
        u8 *du = dst_u + y * 160u;
        u8 *dv = dst_v + y * 160u;
        u32 x;
        for (x = 0; x < 160u; x++) {
            dv[x] = su[x << 1];
            du[x] = su[(x << 1) + 1u];
        }
    }
    return 1u;
}

static inline s32 sys6(s32 nr, u32 a0, u32 a1, u32 a2, u32 a3, u32 a4, u32 a5) {
    register s32 r7 __asm__("r7") = nr;
    register u32 r0 __asm__("r0") = a0;
    register u32 r1 __asm__("r1") = a1;
    register u32 r2 __asm__("r2") = a2;
    register u32 r3 __asm__("r3") = a3;
    register u32 r4 __asm__("r4") = a4;
    register u32 r5 __asm__("r5") = a5;
    __asm__ volatile("svc #0" : "+r"(r0) : "r"(r7), "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5) : "memory");
    return (s32)r0;
}

static inline void zero_mem(volatile u8 *p, u32 n) {
    while (n--) *p++ = 0;
}

static inline void copy_mem(u8 *dst, const u8 *src, u32 n) {
    while (n--) *dst++ = *src++;
}

static inline u8 hex_digit(u32 v) {
    v &= 0xfu;
    return (u8)(v < 10u ? ('0' + v) : ('a' + v - 10u));
}

static void log_kv(struct state *st, u8 c0, u8 c1, u8 c2, u8 c3, u32 val) {
    u8 *b = st->log_buf;
    b[0] = '['; b[1] = c0; b[2] = c1; b[3] = c2; b[4] = c3; b[5] = ']';
    b[6] = ' '; b[7] = '0'; b[8] = 'x';
    u32 i;
    for (i = 0; i < 8u; i++) {
        b[9u + i] = hex_digit(val >> ((7u - i) << 2));
    }
    b[17] = '\n';
    (void)sys3(SYS_write, 2, (u32)b, 18);
}

static void log_kv2(struct state *st, u8 c0, u8 c1, u8 c2, u8 c3, u32 v1, u32 v2) {
    u8 *b = st->log_buf;
    b[0] = '['; b[1] = c0; b[2] = c1; b[3] = c2; b[4] = c3; b[5] = ']';
    b[6] = ' '; b[7] = '0'; b[8] = 'x';
    u32 i;
    for (i = 0; i < 8u; i++) {
        b[9u + i] = hex_digit(v1 >> ((7u - i) << 2));
    }
    b[17] = ' '; b[18] = '0'; b[19] = 'x';
    for (i = 0; i < 8u; i++) {
        b[20u + i] = hex_digit(v2 >> ((7u - i) << 2));
    }
    b[28] = '\n';
    (void)sys3(SYS_write, 2, (u32)b, 29);
}

static void log_hex_dump(struct state *st, const u8 *src, u32 len) {
    if (len > 48u) len = 48u;
    u8 *b = st->log_buf;
    u32 pos = 0;
    b[pos++] = ' '; b[pos++] = ' ';
    u32 i;
    for (i = 0; i < len; i++) {
        b[pos++] = hex_digit(src[i] >> 4);
        b[pos++] = hex_digit(src[i]);
        b[pos++] = ' ';
    }
    b[pos++] = '\n';
    (void)sys3(SYS_write, 2, (u32)b, pos);
}

struct parcel {
    u8  *data;
    u32  pos;
    u32 *offs;
    u32  noff;
};

static inline void p_init(struct parcel *p, u8 *data, u32 *offs) {
    p->data = data;
    p->pos = 0;
    p->offs = offs;
    p->noff = 0;
}

static inline void p_write_u32(struct parcel *p, u32 v) {
    *(u32 *)(p->data + p->pos) = v;
    p->pos += 4u;
}

static inline void p_write_bytes(struct parcel *p, const u8 *src, u32 len) {
    copy_mem(p->data + p->pos, src, len);
    p->pos += len;
    while (p->pos & 3u) {
        p->data[p->pos++] = 0;
    }
}

static inline void p_write_str16_ascii(struct parcel *p, const char *s) {
    u32 len = 0;
    while (s[len]) len++;
    p_write_u32(p, len);
    u32 i;
    for (i = 0; i <= len; i++) {
        *(u16 *)(p->data + p->pos) = (u16)(u8)s[i];
        p->pos += 2u;
    }
    while (p->pos & 3u) {
        p->data[p->pos++] = 0;
    }
}

static inline void p_write_binder(struct parcel *p, u32 type, u32 handle_or_ptr, u32 cookie) {
    p->offs[p->noff++] = p->pos;
    struct flat_binder_object *obj = (struct flat_binder_object *)(p->data + p->pos);
    obj->type = type;
    obj->flags = FLAT_BINDER_FLAGS;
    obj->handle_or_binder = handle_or_ptr;
    obj->cookie = cookie;
    p->pos += 16u;
}

static inline void p_write_null_binder(struct parcel *p) {
    /* Do NOT add NULL binder to offsets: Linux 2.6.29 binder driver
     * translates a registered ptr=0 node into a non-NULL handle! */
    struct flat_binder_object *obj = (struct flat_binder_object *)(p->data + p->pos);
    obj->type = BINDER_TYPE_BINDER;
    obj->flags = 0u;
    obj->handle_or_binder = 0u;
    obj->cookie = 0u;
    p->pos += 16u;
}

static inline void p_write_fake_surface(struct parcel *p, u32 w, u32 h) {
    /*
     * Surface::writeToParcel / readFromParcel order (libui.so verified):
     *   StrongBinder client (NULL)
     *   StrongBinder ISurface (fake)
     *   StrongBinder heap0 (NULL)
     *   StrongBinder heap1 (NULL)
     *   int32 token, identity, width, height
     */
    p_write_null_binder(p);
    p_write_binder(p, BINDER_TYPE_BINDER, FAKE_ISURFACE_PTR, FAKE_ISURFACE_PTR);
    p_write_null_binder(p);
    p_write_null_binder(p);
    p_write_u32(p, 0u); /* token */
    p_write_u32(p, 1u); /* identity */
    p_write_u32(p, w);
    p_write_u32(p, h);
}

static s32 binder_io(struct state *st, u32 wlen, u32 rlen, u32 *rconsumed) {
    struct binder_write_read bwr;
    bwr.write_size = wlen;
    bwr.write_consumed = 0;
    bwr.write_buffer = (u32)st->write_buf;
    bwr.read_size = rlen;
    bwr.read_consumed = 0;
    bwr.read_buffer = (u32)st->read_buf;
    s32 ret = sys3(SYS_ioctl, (u32)st->bfd, BINDER_WRITE_READ, (u32)&bwr);
    if (rconsumed) *rconsumed = bwr.read_consumed;
    return ret;
}

static void binder_send_cmd_u32(struct state *st, u32 cmd, u32 val) {
    u8 *w = st->write_buf;
    *(u32 *)(w + 0) = cmd;
    *(u32 *)(w + 4) = val;
    (void)binder_io(st, 8u, 0u, 0);
}

static void binder_send_cmd_u64(struct state *st, u32 cmd, u32 a, u32 b) {
    u8 *w = st->write_buf;
    *(u32 *)(w + 0) = cmd;
    *(u32 *)(w + 4) = a;
    *(u32 *)(w + 8) = b;
    (void)binder_io(st, 12u, 0u, 0);
}

static void binder_free_buf(struct state *st, u32 ptr) {
    binder_send_cmd_u32(st, BC_FREE_BUFFER, ptr);
}

static void binder_send_reply_bytes(struct state *st, const u8 *data, u32 len) {
    u8 *w = st->write_buf;
    *(u32 *)(w + 0) = BC_REPLY;
    struct binder_transaction_data *tr = (struct binder_transaction_data *)(w + 4);
    zero_mem((volatile u8 *)tr, sizeof(*tr));
    tr->data_size = len;
    tr->offsets_size = 0;
    tr->data_ptr = (u32)data;
    tr->offsets_ptr = 0;
    (void)binder_io(st, 4u + sizeof(*tr), 0u, 0);
}

static void handle_br_transaction(struct state *st, const struct binder_transaction_data *tr);

static s32 binder_transact_sync(
    struct state *st,
    u32 target,
    u32 code,
    const struct parcel *req,
    u32 *out_data_ptr,
    u32 *out_data_size,
    u32 *out_offsets_ptr,
    u32 *out_offsets_size
) {
    u8 *w = st->write_buf;
    *(u32 *)(w + 0) = BC_TRANSACTION;
    struct binder_transaction_data *tr = (struct binder_transaction_data *)(w + 4);
    zero_mem((volatile u8 *)tr, sizeof(*tr));
    tr->target = target;
    tr->cookie = 0;
    tr->code = code;
    tr->flags = TF_ACCEPT_FDS;
    tr->data_size = req->pos;
    tr->offsets_size = req->noff << 2;
    tr->data_ptr = (u32)req->data;
    tr->offsets_ptr = (u32)req->offs;

    u32 wlen = 4u + sizeof(*tr);
    for (;;) {
        u32 rcons = 0;
        s32 ret = binder_io(st, wlen, sizeof(st->read_buf), &rcons);
        wlen = 0;
        if (ret < 0) {
            log_kv(st, 'B', 'I', 'O', 'E', (u32)ret);
            return ret;
        }
        u32 pos = 0;
        while (pos + 4u <= rcons) {
            u32 cmd = *(u32 *)(st->read_buf + pos);
            pos += 4u;
            if (cmd == BR_NOOP || cmd == BR_OK || cmd == BR_TRANSACTION_COMPLETE || cmd == BR_SPAWN_LOOPER) {
                continue;
            }
            if (cmd == BR_ERROR) {
                u32 err = *(u32 *)(st->read_buf + pos); pos += 4u;
                log_kv(st, 'B', 'R', 'E', 'R', err);
                return -1;
            }
            if (cmd == BR_DEAD_REPLY || cmd == BR_FAILED_REPLY) {
                log_kv(st, 'B', 'R', 'F', 'L', cmd);
                return -2;
            }
            if (cmd == BR_INCREFS || cmd == BR_ACQUIRE) {
                u32 ptr = *(u32 *)(st->read_buf + pos);
                u32 ck  = *(u32 *)(st->read_buf + pos + 4u);
                pos += 8u;
                binder_send_cmd_u64(st, cmd == BR_INCREFS ? BC_INCREFS_DONE : BC_ACQUIRE_DONE, ptr, ck);
                continue;
            }
            if (cmd == BR_RELEASE || cmd == BR_DECREFS || cmd == BR_DEAD_BINDER) {
                pos += (cmd == BR_DEAD_BINDER) ? 4u : 8u;
                continue;
            }
            if (cmd == BR_REPLY) {
                const struct binder_transaction_data *rep = (const struct binder_transaction_data *)(st->read_buf + pos);
                pos += sizeof(*rep);
                if (out_data_ptr) *out_data_ptr = rep->data_ptr;
                if (out_data_size) *out_data_size = rep->data_size;
                if (out_offsets_ptr) *out_offsets_ptr = rep->offsets_ptr;
                if (out_offsets_size) *out_offsets_size = rep->offsets_size;
                return 0;
            }
            if (cmd == BR_TRANSACTION) {
                struct binder_transaction_data nested;
                copy_mem((u8 *)&nested, st->read_buf + pos, sizeof(nested));
                pos += sizeof(nested);
                handle_br_transaction(st, &nested);
                continue;
            }
            log_kv(st, 'B', 'U', 'N', 'K', cmd);
            return -3;
        }
    }
}

static void save_frame(struct state *st, u32 offset) {
    if (!st->heap_map || st->frame_saved) return;
    /* Expected max raw YUV frame size <= heap_size - offset */
    if (offset >= st->heap_size) {
        log_kv2(st, 'O', 'F', 'B', 'D', offset, st->heap_size);
        return;
    }
    u32 avail = st->heap_size - offset;
    /* Save up to 256KB (covers 320x180 YUV420/NV21=86400B, RGB565=115200B, BGRA=230400B) */
    u32 to_save = avail;
    if (to_save > 262144u) to_save = 262144u;

    /* Check first 64 bytes for non-zero */
    const u8 *fp = st->heap_map + offset;
    u32 nz = 0;
    u32 i;
    for (i = 0; i < 1024u && i < to_save; i++) {
        if (fp[i] != 0) nz++;
    }
    if (nz == 0 && st->post_count < 30u) {
        log_kv(st, 'Z', 'E', 'R', 'O', st->post_count);
        return;
    }

    char out_path[32];
    /* "/data/local/tmp/dtv_frame.raw" */
    out_path[0]  = '/'; out_path[1]  = 'd'; out_path[2]  = 'a'; out_path[3]  = 't';
    out_path[4]  = 'a'; out_path[5]  = '/'; out_path[6]  = 'l'; out_path[7]  = 'o';
    out_path[8]  = 'c'; out_path[9]  = 'a'; out_path[10] = 'l'; out_path[11] = '/';
    out_path[12] = 't'; out_path[13] = 'm'; out_path[14] = 'p'; out_path[15] = '/';
    out_path[16] = 'd'; out_path[17] = 't'; out_path[18] = 'v'; out_path[19] = '_';
    out_path[20] = 'f'; out_path[21] = 'r'; out_path[22] = 'a'; out_path[23] = 'm';
    out_path[24] = 'e'; out_path[25] = '.'; out_path[26] = 'r'; out_path[27] = 'a';
    out_path[28] = 'w'; out_path[29] = '\0';

    s32 fd = sys3(SYS_open, (u32)out_path, O_WRONLY | O_CREAT | O_TRUNC, 0644u);
    if (fd >= 0) {
        s32 wr = sys3(SYS_write, (u32)fd, (u32)fp, to_save);
        (void)sys1(SYS_close, (u32)fd);
        log_kv2(st, 'S', 'A', 'V', 'E', (u32)wr, offset);
        st->frame_saved = 1u;
    } else {
        log_kv(st, 'S', 'V', 'E', 'R', (u32)fd);
    }
}

static void fetch_memory_heap(struct state *st, u32 heap_handle) {
    char desc[32];
    /* "android.utils.IMemoryHeap" */
    desc[0]  = 'a'; desc[1]  = 'n'; desc[2]  = 'd'; desc[3]  = 'r';
    desc[4]  = 'o'; desc[5]  = 'i'; desc[6]  = 'd'; desc[7]  = '.';
    desc[8]  = 'u'; desc[9]  = 't'; desc[10] = 'i'; desc[11] = 'l';
    desc[12] = 's'; desc[13] = '.'; desc[14] = 'I'; desc[15] = 'M';
    desc[16] = 'e'; desc[17] = 'm'; desc[18] = 'o'; desc[19] = 'r';
    desc[20] = 'y'; desc[21] = 'H'; desc[22] = 'e'; desc[23] = 'a';
    desc[24] = 'p'; desc[25] = '\0';

    struct parcel req;
    p_init(&req, st->reply_buf, st->reply_offs);
    p_write_str16_ascii(&req, desc);

    u32 rptr = 0, rsz = 0, roff = 0, roffsz = 0;
    s32 rc = binder_transact_sync(st, heap_handle, 1u /* HEAP_ID */, &req, &rptr, &rsz, &roff, &roffsz);
    log_kv2(st, 'H', 'P', 'R', 'C', (u32)rc, rsz);
    if (rc != 0 || rptr == 0 || roffsz < 4u) {
        if (rptr) binder_free_buf(st, rptr);
        return;
    }

    const u8 *rd = (const u8 *)rptr;
    u32 obj_off = *(const u32 *)roff;
    const struct flat_binder_object *fobj = (const struct flat_binder_object *)(rd + obj_off);
    s32 fd = (s32)fobj->handle_or_binder;
    u32 h_size = *(const u32 *)(rd + obj_off + 16u);
    u32 h_flags = *(const u32 *)(rd + obj_off + 20u);
    log_kv2(st, 'H', 'P', 'F', 'D', fobj->type, (u32)fd);
    log_kv2(st, 'H', 'P', 'S', 'Z', h_size, h_flags);

    release_heap(st);
    st->heap_handle = heap_handle;
    st->heap_fd = fd;
    st->heap_size = h_size;
    st->heap_flags = h_flags;

    if (fobj->type == BINDER_TYPE_FD && fd >= 0 && h_size > 0) {
        s32 mm = sys6(SYS_mmap2, 0, h_size, PROT_READ, MAP_SHARED, (u32)fd, 0);
        log_kv(st, 'M', 'M', 'H', 'P', (u32)mm);
        if ((u32)mm < 0xfffff000u) {
            st->heap_map = (u8 *)mm;
        }
    }

    binder_free_buf(st, rptr);
}

static void handle_br_transaction(struct state *st, const struct binder_transaction_data *tr) {
    st->txn_count++;
    const u8 *d = (const u8 *)tr->data_ptr;
    u32 dsz = tr->data_size;
    u32 need_reply = (tr->flags & TF_ONE_WAY) == 0u;

    if (tr->target == FAKE_ISURFACE_PTR) {
        /* Skip String16("android.ui.ISurface") */
        u32 p = 0;
        if (dsz >= 4u) {
            u32 slen = *(const u32 *)(d + 0);
            p = 4u + ((slen + 1u) << 1);
            p = (p + 3u) & ~3u;
        }
        if (tr->code == 1u) {
            /* REGISTER_BUFFERS: 8 int32s + IMemoryHeap binder */
            log_kv2(st, 'R', 'E', 'G', 'B', dsz, tr->offsets_size);
            if (p + 32u <= dsz) {
                const u32 *args = (const u32 *)(d + p);
                st->buf_w     = args[0];
                st->buf_h     = args[1];
                st->buf_hs    = args[2];
                st->buf_vs    = args[3];
                st->buf_fmt   = args[4];
                st->buf_multi = args[7];
                log_kv2(st, 'B', 'F', 'W', 'H', args[0], args[1]);
                log_kv2(st, 'B', 'F', 'S', 'T', args[2], args[3]);
                log_kv2(st, 'B', 'F', 'F', 'M', args[4], args[7]);
            }
            u32 heap_handle = 0;
            if (tr->offsets_size >= 4u && tr->offsets_ptr != 0) {
                u32 o0 = *(const u32 *)tr->offsets_ptr;
                const struct flat_binder_object *fobj = (const struct flat_binder_object *)(d + o0);
                heap_handle = fobj->handle_or_binder;
                log_kv2(st, 'R', 'G', 'H', 'P', fobj->type, heap_handle);
            }
            if (heap_handle != 0) {
                /* Acquire IMemoryHeap ref BEFORE freeing REGISTER_BUFFERS buffer! */
                binder_send_cmd_u32(st, BC_INCREFS, heap_handle);
                binder_send_cmd_u32(st, BC_ACQUIRE, heap_handle);
            }
            u32 zero = 0;
            if (need_reply) {
                binder_send_reply_bytes(st, (const u8 *)&zero, 4u);
            }
            binder_free_buf(st, tr->data_ptr);
            if (heap_handle != 0) {
                fetch_memory_heap(st, heap_handle);
            }
            return;
        }
        if (tr->code == 2u) {
            /* UNREGISTER_BUFFERS */
            log_kv(st, 'U', 'N', 'R', 'G', 0);
            release_heap(st);
            if (need_reply) binder_send_reply_bytes(st, 0, 0);
            binder_free_buf(st, tr->data_ptr);
            return;
        }
        if (tr->code == 3u) {
            /* POST_BUFFER */
            u32 offset = (p + 4u <= dsz) ? *(const u32 *)(d + p) : 0u;
            st->post_count++;
            if (st->stream_mode) {
                if (st->post_count == 1u || (st->post_count & 127u) == 0u) {
                    log_kv2(st, 'P', 'O', 'S', 'T', st->post_count, offset);
                }
                u32 have_frame = 0u;
                if (st->vid_cli_fd >= 0 && st->heap_map != 0) {
                    have_frame = convert_nv21_to_yuv420p(st, offset);
                }
                /* Reply & free Binder buffer BEFORE blocking TCP send! */
                if (need_reply) binder_send_reply_bytes(st, 0, 0);
                binder_free_buf(st, tr->data_ptr);
                if (have_frame && st->vid_cli_fd >= 0) {
                    if (send_all(st->vid_cli_fd, st->out_buf, OUT_FRAME_SZ) != 0) {
                        (void)sys1(SYS_close, (u32)st->vid_cli_fd);
                        st->vid_cli_fd = -1;
                    }
                }
                return;
            }
            if (st->post_count <= 5u || (st->post_count & 31u) == 0u) {
                log_kv2(st, 'P', 'O', 'S', 'T', st->post_count, offset);
                if (st->heap_map && offset + 16u <= st->heap_size) {
                    log_hex_dump(st, st->heap_map + offset, 16u);
                }
            }
            if (st->heap_map && !st->frame_saved) {
                save_frame(st, offset);
            }
            if (need_reply) binder_send_reply_bytes(st, 0, 0);
            binder_free_buf(st, tr->data_ptr);
            return;
        }
        log_kv2(st, 'S', 'U', 'R', 'F', tr->code, dsz);
        if (need_reply) binder_send_reply_bytes(st, 0, 0);
        binder_free_buf(st, tr->data_ptr);
        return;
    }

    /* Listener or unknown transaction */
    if (!st->stream_mode) {
        log_kv2(st, 'L', 'I', 'T', 'G', tr->target, tr->code);
        log_kv2(st, 'L', 'I', 'S', 'T', tr->code, dsz);
        if (dsz > 0) {
            log_hex_dump(st, d, dsz);
        }
        if (tr->target == FAKE_LISTENER_PTR && tr->code == 0x1000009eu && dsz >= 44u) {
            u32 cn_val  = *(const u32 *)(d + 36u);
            u32 ber_val = *(const u32 *)(d + 40u);
            log_kv2(st, 'S', 'E', 'N', 'S', cn_val, ber_val);
        }
    }
    /* Capture reply code & result from listener callbacks:
     * [16B flat_binder_object][u32 payload_len][u16 dtvsv_handle][u16 pad][u32 result] */
    if (tr->target == FAKE_LISTENER_PTR && dsz >= 28u) {
        u32 payload_len = *(const u32 *)(d + 16u);
        u16 h = *(const u16 *)(d + 20u);
        u32 res = *(const u32 *)(d + 24u);
        st->last_reply_code = tr->code;
        st->last_reply_result = res;
        if (!st->stream_mode) {
            log_kv2(st, 'R', 'P', 'L', 'Y', tr->code, res);
        }
        if (tr->code == 0x1000004fu) {
            log_kv2(st, 'C', 'R', 'T', 'H', payload_len, (u32)h);
            if (res == 0u) {
                st->dtvsv_handle = (u32)h;
                st->has_dtvsv_handle = 1u;
            }
        }
    } else if (tr->target == FAKE_LISTENER_PTR && dsz >= 24u) {
        u32 payload_len = *(const u32 *)(d + 16u);
        if (!st->stream_mode) {
            log_kv2(st, 'R', 'P', 'L', 'S', tr->code, payload_len);
        }
        st->last_reply_code = tr->code;
        st->last_reply_result = 0u;
    }
    /* Also handle ISurfaceFlingerClient / unexpected sync calls cleanly */
    if (need_reply) {
        u32 zero = 0;
        binder_send_reply_bytes(st, (const u8 *)&zero, 4u);
    }
    binder_free_buf(st, tr->data_ptr);
}

static s32 get_service(struct state *st, const char *name, u32 *out_handle) {
    char sm_desc[32];
    /* "android.os.IServiceManager" */
    sm_desc[0]  = 'a'; sm_desc[1]  = 'n'; sm_desc[2]  = 'd'; sm_desc[3]  = 'r';
    sm_desc[4]  = 'o'; sm_desc[5]  = 'i'; sm_desc[6]  = 'd'; sm_desc[7]  = '.';
    sm_desc[8]  = 'o'; sm_desc[9]  = 's'; sm_desc[10] = '.'; sm_desc[11] = 'I';
    sm_desc[12] = 'S'; sm_desc[13] = 'e'; sm_desc[14] = 'r'; sm_desc[15] = 'v';
    sm_desc[16] = 'i'; sm_desc[17] = 'c'; sm_desc[18] = 'e'; sm_desc[19] = 'M';
    sm_desc[20] = 'a'; sm_desc[21] = 'n'; sm_desc[22] = 'a'; sm_desc[23] = 'g';
    sm_desc[24] = 'e'; sm_desc[25] = 'r'; sm_desc[26] = '\0';

    struct parcel req;
    p_init(&req, st->parcel_buf, st->offsets_buf);
    p_write_str16_ascii(&req, sm_desc);
    p_write_str16_ascii(&req, name);

    u32 rptr = 0, rsz = 0, roff = 0, roffsz = 0;
    s32 rc = binder_transact_sync(st, 0u, 2u /* CHECK_SERVICE */, &req, &rptr, &rsz, &roff, &roffsz);
    log_kv2(st, 'G', 'S', 'R', 'C', (u32)rc, roffsz);
    if (rc != 0 || rptr == 0 || roffsz < 4u) {
        if (rptr) binder_free_buf(st, rptr);
        return -1;
    }
    u32 o0 = *(const u32 *)roff;
    const struct flat_binder_object *fobj = (const struct flat_binder_object *)((const u8 *)rptr + o0);
    log_kv2(st, 'G', 'S', 'O', 'B', fobj->type, fobj->handle_or_binder);
    *out_handle = fobj->handle_or_binder;
    s32 ok = (fobj->type == BINDER_TYPE_HANDLE) ? 0 : -2;
    if (ok == 0) {
        /* Acquire reference BEFORE freeing the reply buffer! */
        binder_send_cmd_u32(st, BC_INCREFS, *out_handle);
        binder_send_cmd_u32(st, BC_ACQUIRE, *out_handle);
    }
    binder_free_buf(st, rptr);
    return ok;
}

static s32 send_dtv_req(
    struct state *st,
    u32 msg_id,
    const u8 *payload,
    u32 payload_len,
    u32 num_surfaces
) {
    struct parcel req;
    p_init(&req, st->parcel_buf, st->offsets_buf);
    /* DtvService::onTransact format (verified from libDtv.so):
     *   StrongBinder listener
     *   int32 payload_len
     *   bytes payload (padded to 4B)
     *   int32 num_surfaces
     *   Surface[num_surfaces]
     *   int32 num_isurfaces (0)
     */
    p_write_binder(&req, BINDER_TYPE_BINDER, FAKE_LISTENER_PTR, FAKE_LISTENER_PTR);
    p_write_u32(&req, payload_len);
    if (payload_len > 0) {
        p_write_bytes(&req, payload, payload_len);
    }
    p_write_u32(&req, num_surfaces);
    u32 i;
    for (i = 0; i < num_surfaces; i++) {
        /* Surface::readFromParcel / writeToParcel:
         * client = NULL (no offset entry), mSurface = fake ISurface. */
        p_write_fake_surface(&req, 320u, 180u);
    }
    p_write_u32(&req, 0u);

    u32 rptr = 0, rsz = 0, roff = 0, roffsz = 0;
    s32 rc = binder_transact_sync(st, st->dtv_handle, msg_id, &req, &rptr, &rsz, &roff, &roffsz);
    log_kv2(st, 'D', 'T', 'V', 'R', msg_id, (u32)rc);
    if (rptr) {
        if (rsz > 0) log_hex_dump(st, (const u8 *)rptr, rsz);
        binder_free_buf(st, rptr);
    }
    return rc;
}

static void pump_events(struct state *st, u32 max_loops) {
    u32 n;
    u32 limit = max_loops;
    for (n = 0; n < limit; n++) {
        u32 rcons = 0;
        s32 ret = binder_io(st, 0u, sizeof(st->read_buf), &rcons);
        if (ret < 0) {
            log_kv(st, 'P', 'M', 'P', 'E', (u32)ret);
            return;
        }
        u32 pos = 0;
        while (pos + 4u <= rcons) {
            u32 cmd = *(u32 *)(st->read_buf + pos);
            pos += 4u;
            if (cmd == BR_NOOP || cmd == BR_OK || cmd == BR_TRANSACTION_COMPLETE || cmd == BR_SPAWN_LOOPER) {
                continue;
            }
            if (cmd == BR_INCREFS || cmd == BR_ACQUIRE) {
                u32 ptr = *(u32 *)(st->read_buf + pos);
                u32 ck  = *(u32 *)(st->read_buf + pos + 4u);
                pos += 8u;
                binder_send_cmd_u64(st, cmd == BR_INCREFS ? BC_INCREFS_DONE : BC_ACQUIRE_DONE, ptr, ck);
                continue;
            }
            if (cmd == BR_RELEASE || cmd == BR_DECREFS || cmd == BR_DEAD_BINDER) {
                pos += (cmd == BR_DEAD_BINDER) ? 4u : 8u;
                continue;
            }
            if (cmd == BR_TRANSACTION) {
                struct binder_transaction_data tr;
                copy_mem((u8 *)&tr, st->read_buf + pos, sizeof(tr));
                pos += sizeof(tr);
                handle_br_transaction(st, &tr);
                continue;
            }
            if (cmd == BR_ERROR) {
                pos += 4u;
                continue;
            }
        }
        if ((st->heap_map != 0 || st->post_count > 0u) && limit < 40u) {
            limit = 40u;
        }
        if (st->frame_saved && st->post_count >= 5u) {
            return;
        }
    }
}

static s32 wait_for_reply(struct state *st, u32 expected_code, u32 max_loops) {
    u32 n;
    st->last_reply_code = 0u;
    st->last_reply_result = 0xffffffffu;
    for (n = 0; n < max_loops; n++) {
        u32 rcons = 0;
        s32 ret = binder_io(st, 0u, sizeof(st->read_buf), &rcons);
        if (ret < 0) {
            log_kv(st, 'W', 'T', 'E', 'R', (u32)ret);
            return -1;
        }
        u32 pos = 0;
        while (pos + 4u <= rcons) {
            u32 cmd = *(u32 *)(st->read_buf + pos);
            pos += 4u;
            if (cmd == BR_NOOP || cmd == BR_OK || cmd == BR_TRANSACTION_COMPLETE || cmd == BR_SPAWN_LOOPER) {
                continue;
            }
            if (cmd == BR_INCREFS || cmd == BR_ACQUIRE) {
                u32 ptr = *(u32 *)(st->read_buf + pos);
                u32 ck  = *(u32 *)(st->read_buf + pos + 4u);
                pos += 8u;
                binder_send_cmd_u64(st, cmd == BR_INCREFS ? BC_INCREFS_DONE : BC_ACQUIRE_DONE, ptr, ck);
                continue;
            }
            if (cmd == BR_RELEASE || cmd == BR_DECREFS || cmd == BR_DEAD_BINDER) {
                pos += (cmd == BR_DEAD_BINDER) ? 4u : 8u;
                continue;
            }
            if (cmd == BR_TRANSACTION) {
                struct binder_transaction_data tr;
                copy_mem((u8 *)&tr, st->read_buf + pos, sizeof(tr));
                pos += sizeof(tr);
                handle_br_transaction(st, &tr);
                continue;
            }
            if (cmd == BR_ERROR) {
                pos += 4u;
                continue;
            }
        }
        if (st->last_reply_code == expected_code) {
            return (s32)st->last_reply_result;
        }
    }
    log_kv(st, 'W', 'T', 'T', 'O', expected_code);
    return -2;
}

static u32 parse_u32(const char *s) {
    u32 v = 0;
    while (*s >= '0' && *s <= '9') {
        v = (v << 3) + (v << 1) + (u32)(*s - '0');
        s++;
    }
    return v;
}

static void __attribute__((noinline, noreturn, used)) main_entry(u32 *sp) {
    s32 sm = sys6(SYS_mmap2, 0, 65536u, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, (u32)-1, 0);
    if ((u32)sm >= 0xfffff000u) {
        (void)sys1(SYS_exit, 1);
    }
    struct state *st = (struct state *)sm;
    st->heap_fd = -1;
    st->vid_srv_fd = -1;
    st->ctrl_srv_fd = -1;
    st->vid_cli_fd = -1;
    st->physical_ch = 27u; /* NHK-G Tokyo default */
    u32 argc = sp[0];
    char **argv = (char **)(sp + 1);
    u8 start_type = 3u;
    u8 mode = 0u;
    st->stream_mode = 1u; /* default: streaming mode */
    st->audio_on = 1u;    /* default: IS01 audio ON in stream mode */
    if (argc >= 2 && argv[1]) {
        u32 ch = parse_u32(argv[1]);
        if (ch >= 13u && ch <= 62u) st->physical_ch = ch;
    }
    if (argc >= 3 && argv[2] && argv[2][1] == '\0') {
        if (argv[2][0] == '0') {
            start_type = 0u;
            st->stream_mode = 0u;
        } else if (argv[2][0] == 'p') {
            st->stream_mode = 0u;
        } else if (argv[2][0] == 's' || argv[2][0] == 'r' || argv[2][0] == 'u') {
            mode = (u8)argv[2][0];
            st->stream_mode = 0u;
        }
    }

    if (st->stream_mode) {
        s32 om = sys6(SYS_mmap2, 0, 131072u, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, (u32)-1, 0);
        if ((u32)om >= 0xfffff000u) {
            log_kv(st, 'O', 'M', 'B', 'D', (u32)om);
            (void)sys1(SYS_exit, 6);
        }
        st->out_buf = (u8 *)om;
        st->vid_srv_fd = make_tcp_listener(VID_PORT);
        if (st->vid_srv_fd < 0) {
            log_kv(st, 'V', 'S', 'E', 'R', (u32)st->vid_srv_fd);
            (void)sys1(SYS_exit, 7);
        }
        st->ctrl_srv_fd = make_tcp_listener(CTRL_PORT);
        if (st->ctrl_srv_fd < 0) {
            log_kv(st, 'C', 'S', 'E', 'R', (u32)st->ctrl_srv_fd);
            (void)sys1(SYS_exit, 8);
        }
        log_kv2(st, 'L', 'I', 'S', 'N', VID_PORT, CTRL_PORT);
    }

    char bpath[16];
    bpath[0] = '/'; bpath[1] = 'd'; bpath[2] = 'e'; bpath[3] = 'v';
    bpath[4] = '/'; bpath[5] = 'b'; bpath[6] = 'i'; bpath[7] = 'n';
    bpath[8] = 'd'; bpath[9] = 'e'; bpath[10] = 'r'; bpath[11] = '\0';

    st->bfd = sys3(SYS_open, (u32)bpath, O_RDWR, 0);
    if (st->bfd < 0) {
        log_kv(st, 'O', 'P', 'E', 'N', (u32)st->bfd);
        (void)sys1(SYS_exit, 2);
    }

    s32 bmap = sys6(SYS_mmap2, 0, 128u * 1024u, PROT_READ, MAP_PRIVATE, (u32)st->bfd, 0);
    if ((u32)bmap >= 0xfffff000u) {
        log_kv(st, 'M', 'M', 'B', 'D', (u32)bmap);
        (void)sys1(SYS_exit, 3);
    }

    u32 max_th = 0; /* single-threaded looper */
    (void)sys3(SYS_ioctl, (u32)st->bfd, BINDER_SET_MAX_THREADS, (u32)&max_th);

    /* Enter binder looper */
    *(u32 *)(st->write_buf) = BC_ENTER_LOOPER;
    (void)binder_io(st, 4u, 0u, 0);

    char dtv_name[16];
    dtv_name[0] = 'd'; dtv_name[1] = 't'; dtv_name[2] = 'v'; dtv_name[3] = '.';
    dtv_name[4] = 's'; dtv_name[5] = 'e'; dtv_name[6] = 'r'; dtv_name[7] = 'v';
    dtv_name[8] = 'e'; dtv_name[9] = 'r'; dtv_name[10] = '\0';

    if (get_service(st, dtv_name, &st->dtv_handle) != 0) {
        log_kv(st, 'N', 'O', 'S', 'V', st->dtv_handle);
        (void)sys1(SYS_exit, 4);
    }
    log_kv2(st, 'D', 'T', 'V', 'H', st->dtv_handle, st->physical_ch);

    if (mode == 's') {
        u8 p_rel1[4];
        *(u16 *)(p_rel1 + 0) = 1u;
        *(u16 *)(p_rel1 + 2) = 0u;
        log_kv(st, 'M', 'O', 'D', 'S', 1u);
        (void)send_dtv_req(st, MSG_RELEASE_SYNC_REQ, p_rel1, 2u, 0u);
        (void)sys1(SYS_exit, 0);
    }

    if (mode == 'r') {
        u8 p_rel1[4];
        *(u16 *)(p_rel1 + 0) = 1u;
        *(u16 *)(p_rel1 + 2) = 0u;
        log_kv(st, 'M', 'O', 'D', 'R', 1u);
        (void)send_dtv_req(st, MSG_RELEASE_REQ, p_rel1, 2u, 0u);
        s32 rel_res = wait_for_reply(st, 0x10000050u, 10u);
        log_kv(st, 'R', 'E', 'L', 'R', (u32)rel_res);
        u8 p_cr[4];
        p_cr[0] = start_type; p_cr[1] = 0u;
        *(u16 *)(p_cr + 2) = 500u;
        (void)send_dtv_req(st, MSG_CREATE_REQ, p_cr, 4u, 0u);
        s32 cr_res = wait_for_reply(st, 0x1000004fu, 15u);
        log_kv2(st, 'C', 'R', 'R', 'S', (u32)cr_res, st->dtvsv_handle);
        (void)sys1(SYS_exit, 0);
    }

    if (mode == 'u') {
        u16 h = 1u;
        log_kv2(st, 'M', 'O', 'D', 'U', (u32)h, st->physical_ch);
        u8 p_sel[12];
        zero_mem(p_sel, 12u);
        *(u16 *)(p_sel + 0) = h;
        *(u32 *)(p_sel + 4) = st->physical_ch;
        *(u16 *)(p_sel + 8) = 0u;
        (void)send_dtv_req(st, MSG_SELECT_CHANNEL_REQ, p_sel, 12u, 0u);
        s32 sl_res = wait_for_reply(st, 0x10000054u, 20u);
        log_kv(st, 'S', 'E', 'L', 'C', (u32)sl_res);

        u8 p_disp[8];
        *(u16 *)(p_disp + 0) = h;
        *(u16 *)(p_disp + 2) = 320u;
        *(u16 *)(p_disp + 4) = 180u;
        p_disp[6] = 0u;
        p_disp[7] = 0u;
        (void)send_dtv_req(st, MSG_SET_SCREEN_DISPLAY_REQ, p_disp, 8u, 1u);
        s32 dp_res = wait_for_reply(st, 0x10000057u, 20u);
        log_kv(st, 'D', 'I', 'S', 'P', (u32)dp_res);

        u8 p_ctrl[4];
        *(u16 *)(p_ctrl + 0) = h;
        p_ctrl[2] = 0u;
        p_ctrl[3] = 0u;
        (void)send_dtv_req(st, MSG_CONTROL_SCREEN_DISP_REQ, p_ctrl, 4u, 0u);

        pump_events(st, 15u);
        log_kv2(st, 'D', 'O', 'N', 'U', st->post_count, st->frame_saved);
        (void)sys1(SYS_exit, 0);
    }

    /* (A) CREATE_REQ: 4B [u8 start_type (default 3 = no BML, or 0 via argv[2]), u8 0, u16 max_delay_time=500 (valid: 1..1000)] */
    u8 p_create[4];
    p_create[0] = start_type; p_create[1] = 0u;
    *(u16 *)(p_create + 2) = 500u;
    (void)send_dtv_req(st, MSG_CREATE_REQ, p_create, 4u, 0u);
    s32 cre_res = wait_for_reply(st, 0x1000004fu, 15u);

    if (cre_res != 0 || !st->has_dtvsv_handle) {
        /* Reset stale handle 1 by sending RELEASE_REQ (restarts dtvserver cleanly), then re-acquire service */
        log_kv(st, 'R', 'T', 'R', 'Y', (u32)cre_res);
        u8 p_rel1[4];
        *(u16 *)(p_rel1 + 0) = 1u;
        *(u16 *)(p_rel1 + 2) = 0u;
        (void)send_dtv_req(st, MSG_RELEASE_REQ, p_rel1, 2u, 0u);
        u32 attempt;
        for (attempt = 0; attempt < 4u; attempt++) {
            sleep_ms(500u);
            if (get_service(st, dtv_name, &st->dtv_handle) == 0) {
                st->has_dtvsv_handle = 0u;
                (void)send_dtv_req(st, MSG_CREATE_REQ, p_create, 4u, 0u);
                cre_res = wait_for_reply(st, 0x1000004fu, 15u);
                if (cre_res == 0 && st->has_dtvsv_handle) {
                    break;
                }
            }
        }
    }

    if (cre_res != 0 || !st->has_dtvsv_handle) {
        log_kv2(st, 'C', 'R', 'N', 'G', (u32)cre_res, st->dtvsv_handle);
        (void)sys1(SYS_exit, 5);
    }
    u16 h = (u16)st->dtvsv_handle;

    /* (B) START_BROADCAST_RECEIVING_REQ (state 1 -> state 3): 12B [u16 h, u16 0, u32 ch, u16 svc=0, u16 0] */
    u8 p_start[12];
    zero_mem(p_start, 12u);
    *(u16 *)(p_start + 0) = h;
    *(u32 *)(p_start + 4) = st->physical_ch;
    *(u16 *)(p_start + 8) = 0u;
    (void)send_dtv_req(st, MSG_START_BROADCAST_REQ, p_start, 12u, 0u);
    s32 st_res = wait_for_reply(st, 0x10000052u, 30u);
    log_kv(st, 'S', 'T', 'R', 'T', (u32)st_res);

    /* (C) SET_SCREEN_DISPLAY_REQ (state 3 only!): 8B + 1 fake Surface */
    u8 p_disp[8];
    *(u16 *)(p_disp + 0) = h;
    *(u16 *)(p_disp + 2) = 320u;
    *(u16 *)(p_disp + 4) = 180u;
    p_disp[6] = 0u; /* rotate = 0 */
    p_disp[7] = 0u; /* mode = 0 */
    (void)send_dtv_req(st, MSG_SET_SCREEN_DISPLAY_REQ, p_disp, 8u, 1u);
    s32 dp_res = wait_for_reply(st, 0x10000057u, 20u);
    log_kv(st, 'D', 'I', 'S', 'P', (u32)dp_res);

    /* (D) Enable screen display (try onoff = 0 in case bMute is active-high); SET_SCREEN_DISPLAY already called dtv_PlayVideo() */
    u8 p_ctrl[4];
    *(u16 *)(p_ctrl + 0) = h;
    p_ctrl[2] = 0u; /* onoff = 0 */
    p_ctrl[3] = 0u;
    (void)send_dtv_req(st, MSG_CONTROL_SCREEN_DISP_REQ, p_ctrl, 4u, 0u);

    if (st->stream_mode && st->audio_on) {
        u8 p_aud[4];
        *(u16 *)(p_aud + 0) = h;
        p_aud[2] = 1u; /* 1 = dtv_PlayAudio (ON) */
        p_aud[3] = 0u;
        (void)send_dtv_req(st, MSG_CONTROL_DECODE_AUDIO_REQ, p_aud, 4u, 0u);
        log_kv(st, 'A', 'U', 'D', 'O', 1u);
    }

    /* (E) Streaming loop or probe pump */
    if (st->stream_mode) {
        log_kv2(st, 'R', 'E', 'D', 'Y', (u32)h, st->physical_ch);
        u32 last_post = 0u;
        u32 idle_ticks = 0u;
        u32 cooldown_ticks = 0u;
        while (!st->quit_flag) {
            struct pollfd_abi pfds[3];
            pfds[0].fd = st->bfd;         pfds[0].events = POLLIN; pfds[0].revents = 0;
            pfds[1].fd = st->vid_srv_fd;  pfds[1].events = POLLIN; pfds[1].revents = 0;
            pfds[2].fd = st->ctrl_srv_fd; pfds[2].events = POLLIN; pfds[2].revents = 0;

            s32 pr = sys3(SYS_poll, (u32)pfds, 3u, 100u);
            if (pr < 0) {
                if (pr == -EINTR) continue;
                log_kv(st, 'P', 'L', 'E', 'R', (u32)pr);
                break;
            }
            if (pfds[1].revents & POLLIN) {
                for (;;) {
                    s32 cfd = sys3(SYS_accept, (u32)st->vid_srv_fd, 0u, 0u);
                    if (cfd < 0) break;
                    if (st->vid_cli_fd >= 0) {
                        (void)sys1(SYS_close, (u32)st->vid_cli_fd);
                    }
                    u32 one = 1u;
                    (void)sys5(SYS_setsockopt, (u32)cfd, IPPROTO_TCP, TCP_NODELAY, (u32)&one, 4u);
                    st->vid_cli_fd = cfd;
                    log_kv(st, 'V', 'C', 'L', 'I', (u32)cfd);
                }
            }
            if (pfds[2].revents & POLLIN) {
                s32 cfd = sys3(SYS_accept, (u32)st->ctrl_srv_fd, 0u, 0u);
                if (cfd >= 0) {
                    struct pollfd_abi cpfd;
                    cpfd.fd = cfd; cpfd.events = POLLIN; cpfd.revents = 0;
                    u8 cbuf[64];
                    zero_mem(cbuf, 64u);
                    s32 cpr = sys3(SYS_poll, (u32)&cpfd, 1u, 500u);
                    s32 rn = 0;
                    if (cpr > 0 && (cpfd.revents & POLLIN)) {
                        rn = sys3(SYS_read, (u32)cfd, (u32)cbuf, 63u);
                    }
                    u8 ok_msg[3]; ok_msg[0] = 'O'; ok_msg[1] = 'K'; ok_msg[2] = '\n';
                    u8 er_msg[4]; er_msg[0] = 'E'; er_msg[1] = 'R'; er_msg[2] = 'R'; er_msg[3] = '\n';
                    if (rn >= 4 && cbuf[0] == 'c' && cbuf[1] == 'h' && cbuf[2] == ' ') {
                        u32 nch = parse_u32((const char *)(cbuf + 3));
                        if (nch >= 13u && nch <= 62u) {
                            st->physical_ch = nch;
                            u8 p_sel[12];
                            zero_mem(p_sel, 12u);
                            *(u16 *)(p_sel + 0) = h;
                            *(u32 *)(p_sel + 4) = nch;
                            *(u16 *)(p_sel + 8) = 0u;
                            (void)send_dtv_req(st, MSG_SELECT_CHANNEL_REQ, p_sel, 12u, 0u);
                            s32 sl_res = wait_for_reply(st, 0x10000054u, 30u);
                            log_kv2(st, 'C', 'H', 'S', 'W', nch, (u32)sl_res);

                            u8 p_dp2[8];
                            *(u16 *)(p_dp2 + 0) = h;
                            *(u16 *)(p_dp2 + 2) = 320u;
                            *(u16 *)(p_dp2 + 4) = 180u;
                            p_dp2[6] = 0u;
                            p_dp2[7] = 0u;
                            (void)send_dtv_req(st, MSG_SET_SCREEN_DISPLAY_REQ, p_dp2, 8u, 1u);
                            s32 dp2_res = wait_for_reply(st, 0x10000057u, 20u);
                            log_kv(st, 'D', 'P', 'R', 'E', (u32)dp2_res);

                            u8 p_ct2[4];
                            *(u16 *)(p_ct2 + 0) = h;
                            p_ct2[2] = 0u;
                            p_ct2[3] = 0u;
                            (void)send_dtv_req(st, MSG_CONTROL_SCREEN_DISP_REQ, p_ct2, 4u, 0u);
                            if (st->audio_on) {
                                u8 p_au2[4];
                                *(u16 *)(p_au2 + 0) = h;
                                p_au2[2] = 1u;
                                p_au2[3] = 0u;
                                (void)send_dtv_req(st, MSG_CONTROL_DECODE_AUDIO_REQ, p_au2, 4u, 0u);
                                log_kv(st, 'A', 'U', 'D', 'O', 1u);
                            }
                            idle_ticks = 0u;
                            cooldown_ticks = 50u;
                            (void)sys4(SYS_send, (u32)cfd, (u32)ok_msg, 3u, MSG_NOSIGNAL);
                        } else {
                            (void)sys4(SYS_send, (u32)cfd, (u32)er_msg, 4u, MSG_NOSIGNAL);
                        }
                    } else if (rn >= 7 && cbuf[0] == 'a' && cbuf[1] == 'u' && cbuf[2] == 'd' && cbuf[3] == 'i' && cbuf[4] == 'o' && cbuf[5] == ' ' && (cbuf[6] == '0' || cbuf[6] == '1')) {
                        st->audio_on = (cbuf[6] == '1') ? 1u : 0u;
                        u8 p_au[4];
                        *(u16 *)(p_au + 0) = h;
                        p_au[2] = (u8)st->audio_on;
                        p_au[3] = 0u;
                        (void)send_dtv_req(st, MSG_CONTROL_DECODE_AUDIO_REQ, p_au, 4u, 0u);
                        log_kv(st, 'A', 'U', 'D', 'O', st->audio_on);
                        (void)sys4(SYS_send, (u32)cfd, (u32)ok_msg, 3u, MSG_NOSIGNAL);
                    } else if (rn >= 1 && cbuf[0] == 'q') {
                        (void)sys4(SYS_send, (u32)cfd, (u32)ok_msg, 3u, MSG_NOSIGNAL);
                        st->quit_flag = 1u;
                    } else {
                        (void)sys4(SYS_send, (u32)cfd, (u32)er_msg, 4u, MSG_NOSIGNAL);
                    }
                    (void)sys1(SYS_close, (u32)cfd);
                }
            }
            if (pfds[0].revents & POLLIN) {
                u32 rcons = 0;
                s32 ret = binder_io(st, 0u, sizeof(st->read_buf), &rcons);
                if (ret < 0) {
                    log_kv(st, 'P', 'M', 'P', 'E', (u32)ret);
                    break;
                }
                u32 pos = 0;
                while (pos + 4u <= rcons) {
                    u32 cmd = *(u32 *)(st->read_buf + pos);
                    pos += 4u;
                    if (cmd == BR_NOOP || cmd == BR_OK || cmd == BR_TRANSACTION_COMPLETE || cmd == BR_SPAWN_LOOPER) {
                        continue;
                    }
                    if (cmd == BR_INCREFS || cmd == BR_ACQUIRE) {
                        u32 ptr = *(u32 *)(st->read_buf + pos);
                        u32 ck  = *(u32 *)(st->read_buf + pos + 4u);
                        pos += 8u;
                        binder_send_cmd_u64(st, cmd == BR_INCREFS ? BC_INCREFS_DONE : BC_ACQUIRE_DONE, ptr, ck);
                        continue;
                    }
                    if (cmd == BR_RELEASE || cmd == BR_DECREFS || cmd == BR_DEAD_BINDER) {
                        pos += (cmd == BR_DEAD_BINDER) ? 4u : 8u;
                        continue;
                    }
                    if (cmd == BR_TRANSACTION) {
                        struct binder_transaction_data tr;
                        copy_mem((u8 *)&tr, st->read_buf + pos, sizeof(tr));
                        pos += sizeof(tr);
                        handle_br_transaction(st, &tr);
                        continue;
                    }
                    if (cmd == BR_ERROR) {
                        pos += 4u;
                        continue;
                    }
                }
            }
            if (st->post_count != last_post) {
                last_post = st->post_count;
                idle_ticks = 0u;
                cooldown_ticks = 0u;
            } else if (st->post_count > 0u) {
                if (cooldown_ticks > 0u) {
                    cooldown_ticks--;
                } else {
                    idle_ticks++;
                    if (idle_ticks >= 50u) {
                        log_kv2(st, 'W', 'D', 'O', 'G', st->physical_ch, st->post_count);
                        u8 p_wd_dp[8];
                        *(u16 *)(p_wd_dp + 0) = h;
                        *(u16 *)(p_wd_dp + 2) = 320u;
                        *(u16 *)(p_wd_dp + 4) = 180u;
                        p_wd_dp[6] = 0u;
                        p_wd_dp[7] = 0u;
                        (void)send_dtv_req(st, MSG_SET_SCREEN_DISPLAY_REQ, p_wd_dp, 8u, 1u);
                        (void)wait_for_reply(st, 0x10000057u, 15u);
                        u8 p_wd_ct[4];
                        *(u16 *)(p_wd_ct + 0) = h;
                        p_wd_ct[2] = 0u;
                        p_wd_ct[3] = 0u;
                        (void)send_dtv_req(st, MSG_CONTROL_SCREEN_DISP_REQ, p_wd_ct, 4u, 0u);
                        if (st->audio_on) {
                            u8 p_wd_au[4];
                            *(u16 *)(p_wd_au + 0) = h;
                            p_wd_au[2] = 1u;
                            p_wd_au[3] = 0u;
                            (void)send_dtv_req(st, MSG_CONTROL_DECODE_AUDIO_REQ, p_wd_au, 4u, 0u);
                        }
                        idle_ticks = 0u;
                        cooldown_ticks = 100u;
                    }
                }
            }
        }
        if (st->vid_cli_fd >= 0) { (void)sys1(SYS_close, (u32)st->vid_cli_fd); st->vid_cli_fd = -1; }
        if (st->vid_srv_fd >= 0) { (void)sys1(SYS_close, (u32)st->vid_srv_fd); st->vid_srv_fd = -1; }
        if (st->ctrl_srv_fd >= 0) { (void)sys1(SYS_close, (u32)st->ctrl_srv_fd); st->ctrl_srv_fd = -1; }
        release_heap(st);
        u8 p_term[4];
        *(u16 *)(p_term + 0) = h;
        *(u16 *)(p_term + 2) = 0u;
        (void)send_dtv_req(st, MSG_TERMINATE_BROADCAST_REQ, p_term, 2u, 0u);
        (void)wait_for_reply(st, 0x10000053u, 5u);
        (void)send_dtv_req(st, MSG_RELEASE_REQ, p_term, 2u, 0u);
        sleep_ms(200u);
        log_kv2(st, 'D', 'O', 'N', 'E', st->post_count, st->physical_ch);
        (void)sys1(SYS_exit, 0);
    }

    pump_events(st, 80u);

    /* (F) Cleanly send TERMINATE + RELEASE (payload_len=2B: u16 handle) */
    u8 p_term[4];
    *(u16 *)(p_term + 0) = h;
    *(u16 *)(p_term + 2) = 0u;
    (void)send_dtv_req(st, MSG_TERMINATE_BROADCAST_REQ, p_term, 2u, 0u);
    (void)wait_for_reply(st, 0x10000053u, 40u);
    (void)send_dtv_req(st, MSG_RELEASE_REQ, p_term, 2u, 0u);
    (void)wait_for_reply(st, 0x10000050u, 15u);

    log_kv2(st, 'D', 'O', 'N', 'E', st->post_count, st->frame_saved);
    (void)sys1(SYS_exit, 0);
}

void __attribute__((naked, section(".text.entry"))) _start(void) {
    __asm__ volatile(
        "mov r0, sp\n"
        "b main_entry\n"
    );
}
