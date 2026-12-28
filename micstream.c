/*
 * Minimal static ARMv7 Linux EABI microphone PCM streamer for SHARP IS01.
 * Captures /dev/msm_pcm_in (16-bit LE mono PCM) on demand while a client
 * is connected to TCP 127.0.0.1:15559.
 *
 * Zero external libraries, zero globals, zero string literals, zero division.
 *
 * Wire format:
 *   12-byte header: 'P','C','M','1', u32 sample_rate (LE), u32 channels (LE)
 *   followed by raw S16LE PCM frames.
 */

typedef unsigned char  u8;
typedef unsigned short u16;
typedef unsigned int   u32;
typedef int            s32;

#define SYS_exit       1
#define SYS_read       3
#define SYS_write      4
#define SYS_open       5
#define SYS_close      6
#define SYS_ioctl      54
#define SYS_nanosleep  162
#define SYS_socket     281
#define SYS_bind       282
#define SYS_listen     284
#define SYS_accept     285
#define SYS_send       289
#define SYS_setsockopt 294

#define O_RDWR         2
#define EINTR          4

#define AF_INET        2
#define SOCK_STREAM    1
#define SOL_SOCKET     1
#define SO_REUSEADDR   2
#define IPPROTO_TCP    6
#define TCP_NODELAY    1
#define MSG_NOSIGNAL   0x4000

#define AUDIO_PORT     15559u

/* Qualcomm MSM audio ioctls (verified from /system/lib/libaudio.so) */
#define AUDIO_START      0x40046100u
#define AUDIO_STOP       0x40046101u
#define AUDIO_GET_CONFIG 0x80046103u
#define AUDIO_SET_CONFIG 0x40046104u
#define AUDIO_SET_INCALL 0x40046113u

struct sockaddr_in_abi {
    u16 sin_family;
    u16 sin_port;
    u32 sin_addr;
    u8  sin_zero[8];
};

struct timespec_abi {
    s32 tv_sec;
    s32 tv_nsec;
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

static inline void zero_bytes(volatile u8 *p, u32 n) {
    while (n--) {
        *p++ = 0;
    }
}

static inline void write_err(u8 c0, u8 c1, u8 c2, u8 c3) {
    u8 msg[6];
    msg[0] = 'E';
    msg[1] = c0;
    msg[2] = c1;
    msg[3] = c2;
    msg[4] = c3;
    msg[5] = '\n';
    (void)sys3(SYS_write, 2, (u32)msg, 6);
}

static inline void put_le32(u8 *p, u32 v) {
    p[0] = (u8)(v & 0xffu);
    p[1] = (u8)((v >> 8) & 0xffu);
    p[2] = (u8)((v >> 16) & 0xffu);
    p[3] = (u8)((v >> 24) & 0xffu);
}

static inline s32 send_all(s32 fd, const u8 *buf, u32 len) {
    u32 sent = 0;
    while (sent < len) {
        s32 r = sys4(SYS_send, (u32)fd, (u32)(buf + sent), len - sent, MSG_NOSIGNAL);
        if (r == -EINTR) {
            continue;
        }
        if (r <= 0) {
            return -1;
        }
        sent += (u32)r;
    }
    return 0;
}

static inline s32 open_mic_pcm(u32 *out_rate, u32 *out_ch, u32 *out_bufsz) {
    u8 path[16];
    path[0]  = '/';
    path[1]  = 'd';
    path[2]  = 'e';
    path[3]  = 'v';
    path[4]  = '/';
    path[5]  = 'm';
    path[6]  = 's';
    path[7]  = 'm';
    path[8]  = '_';
    path[9]  = 'p';
    path[10] = 'c';
    path[11] = 'm';
    path[12] = '_';
    path[13] = 'i';
    path[14] = 'n';
    path[15] = '\0';

    s32 fd = sys3(SYS_open, (u32)path, O_RDWR, 0);
    if (fd < 0) {
        write_err('O', 'P', 'E', 'N');
        return -1;
    }

    u32 cfg[7];
    zero_bytes((volatile u8 *)cfg, sizeof(cfg));
    if (sys3(SYS_ioctl, (u32)fd, AUDIO_GET_CONFIG, (u32)cfg) < 0) {
        write_err('G', 'C', 'F', '1');
        (void)sys1(SYS_close, (u32)fd);
        return -1;
    }

    cfg[0] = 2048u;  /* buffer_size */
    cfg[1] = 2u;     /* buffer_count */
    cfg[2] = 1u;     /* channel_count (mono) */
    cfg[3] = 24000u; /* sample_rate (24 kHz) */
    cfg[4] = 0u;     /* type = PCM */
    if (sys3(SYS_ioctl, (u32)fd, AUDIO_SET_CONFIG, (u32)cfg) < 0) {
        write_err('S', 'C', 'F', 'G');
        (void)sys1(SYS_close, (u32)fd);
        return -1;
    }

    if (sys3(SYS_ioctl, (u32)fd, AUDIO_GET_CONFIG, (u32)cfg) < 0) {
        write_err('G', 'C', 'F', '2');
        (void)sys1(SYS_close, (u32)fd);
        return -1;
    }

    u32 incall = 0u;
    if (sys3(SYS_ioctl, (u32)fd, AUDIO_SET_INCALL, (u32)&incall) < 0) {
        write_err('I', 'N', 'C', 'L');
        (void)sys1(SYS_close, (u32)fd);
        return -1;
    }

    if (sys3(SYS_ioctl, (u32)fd, AUDIO_START, 0u) < 0) {
        write_err('S', 'T', 'R', 'T');
        (void)sys1(SYS_close, (u32)fd);
        return -1;
    }

    u32 bufsz = cfg[0];
    if (bufsz < 256u) bufsz = 256u;
    if (bufsz > 8192u) bufsz = 8192u;
    u32 ch = cfg[2];
    if (ch == 0u || ch > 2u) ch = 1u;
    u32 rate = cfg[3];
    if (rate == 0u) rate = 24000u;

    *out_bufsz = bufsz;
    *out_ch = ch;
    *out_rate = rate;
    return fd;
}

static inline void serve_client(s32 cfd) {
    u32 rate = 24000u;
    u32 ch = 1u;
    u32 bufsz = 2048u;

    s32 mic_fd = open_mic_pcm(&rate, &ch, &bufsz);
    if (mic_fd < 0) {
        return;
    }

    u8 hdr[12];
    hdr[0] = 'P';
    hdr[1] = 'C';
    hdr[2] = 'M';
    hdr[3] = '1';
    put_le32(hdr + 4, rate);
    put_le32(hdr + 8, ch);

    if (send_all(cfd, hdr, 12u) == 0) {
        u8 pcm_buf[8192];
        /* Drop initial ~213 ms (5 x 2048 B @ 24 kHz mono S16LE) to suppress ADC open pop */
        u32 drop_left = 5u;
        while (drop_left > 0u) {
            s32 n = sys3(SYS_read, (u32)mic_fd, (u32)pcm_buf, bufsz);
            if (n == -EINTR) {
                continue;
            }
            if (n <= 0) {
                break;
            }
            drop_left--;
        }
        for (;;) {
            s32 n = sys3(SYS_read, (u32)mic_fd, (u32)pcm_buf, bufsz);
            if (n == -EINTR) {
                continue;
            }
            if (n <= 0) {
                break;
            }
            if (send_all(cfd, pcm_buf, (u32)n) != 0) {
                break;
            }
        }
    }

    (void)sys3(SYS_ioctl, (u32)mic_fd, AUDIO_STOP, 0u);
    (void)sys1(SYS_close, (u32)mic_fd);
}

static inline s32 run_server(void) {
    s32 sfd = sys3(SYS_socket, AF_INET, SOCK_STREAM, 0);
    if (sfd < 0) {
        write_err('S', 'O', 'C', 'K');
        return 1;
    }

    s32 one = 1;
    (void)sys5(SYS_setsockopt, (u32)sfd, SOL_SOCKET, SO_REUSEADDR, (u32)&one, 4);

    struct sockaddr_in_abi addr;
    zero_bytes((volatile u8 *)&addr, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = (u16)(((AUDIO_PORT & 0xffu) << 8) | ((AUDIO_PORT >> 8) & 0xffu));
    /* 127.0.0.1 in network byte order */
    addr.sin_addr = 0x0100007fu;

    if (sys3(SYS_bind, (u32)sfd, (u32)&addr, sizeof(addr)) < 0) {
        write_err('B', 'I', 'N', 'D');
        (void)sys1(SYS_close, (u32)sfd);
        return 1;
    }

    if (sys2(SYS_listen, (u32)sfd, 4) < 0) {
        write_err('L', 'S', 'T', 'N');
        (void)sys1(SYS_close, (u32)sfd);
        return 1;
    }

    for (;;) {
        s32 cfd = sys3(SYS_accept, (u32)sfd, 0, 0);
        if (cfd < 0) {
            if (cfd == -EINTR) {
                continue;
            }
            struct timespec_abi ts;
            ts.tv_sec = 0;
            ts.tv_nsec = 50000000;
            (void)sys2(SYS_nanosleep, (u32)&ts, 0);
            continue;
        }
        (void)sys5(SYS_setsockopt, (u32)cfd, IPPROTO_TCP, TCP_NODELAY, (u32)&one, 4);
        serve_client(cfd);
        (void)sys1(SYS_close, (u32)cfd);
    }
}

__attribute__((section(".text.entry"), naked))
void _start(void) {
    __asm__ volatile(
        "bl micstream_main\n"
        "mov r7, #1\n"
        "svc #0\n"
    );
}

__attribute__((used))
s32 micstream_main(void) {
    return run_server();
}
