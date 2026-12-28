/*
 * Minimal static ARMv7 Linux EABI framebuffer streamer for SHARP IS01.
 * Zero external library dependencies, zero relocations, zero division.
 *
 * Usage:
 *   fbstream        -> OneSeg crop mode: 320x180 YUV420P (86400 B/frame) on 127.0.0.1:15555
 *   fbstream full   -> Full screen mode: 480x240 YUV420P (172800 B/frame) on 127.0.0.1:15556
 */

typedef unsigned char  u8;
typedef unsigned short u16;
typedef unsigned int   u32;
typedef int            s32;

#define SYS_exit          1
#define SYS_write         4
#define SYS_open          5
#define SYS_close         6
#define SYS_ioctl         54
#define SYS_nanosleep     162
#define SYS_mmap2         192
#define SYS_clock_gettime 263
#define SYS_socket        281
#define SYS_bind          282
#define SYS_listen        284
#define SYS_accept        285
#define SYS_send          289
#define SYS_setsockopt    294

#define O_RDONLY       0
#define PROT_READ      1
#define PROT_WRITE     2
#define MAP_SHARED     1
#define MAP_PRIVATE    2
#define MAP_ANONYMOUS  0x20

#define AF_INET        2
#define SOCK_STREAM    1
#define SOL_SOCKET     1
#define SO_REUSEADDR   2
#define IPPROTO_TCP    6
#define TCP_NODELAY    1
#define MSG_NOSIGNAL   0x4000

#define FBIOGET_VSCREENINFO 0x4600
#define CLOCK_MONOTONIC     1

#define EINTR 4

#define FB_PHYS_W      480
#define FB_PHYS_H      960
#define FB_MAP_SIZE    (FB_PHYS_W * FB_PHYS_H * 2 * 2) /* 1,843,200 bytes */
#define OUT_BUF_SIZE   262144                          /* >= 480*240*3/2 = 172,800 */
#define FRAME_NS       66666667                        /* 15 fps */

struct timespec_abi {
    s32 tv_sec;
    s32 tv_nsec;
};

struct sockaddr_in_abi {
    u16 sin_family;
    u16 sin_port;
    u32 sin_addr;
    u8  sin_zero[8];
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

static inline u8 clamp_u8(s32 v) {
    if (v < 0) return 0;
    if (v > 255) return 255;
    return (u8)v;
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

static inline void send_all(s32 fd, const u8 *buf, u32 len, s32 *ok) {
    u32 sent = 0;
    while (sent < len) {
        s32 r = sys4(SYS_send, (u32)fd, (u32)(buf + sent), len - sent, MSG_NOSIGNAL);
        if (r == -EINTR) {
            continue;
        }
        if (r <= 0) {
            *ok = 0;
            return;
        }
        sent += (u32)r;
    }
    *ok = 1;
}

static inline void rgb565_avg4(const u16 *fb_base, u32 lx0, u32 ly0, u32 *r_out, u32 *g_out, u32 *b_out) {
    /*
     * Physical fb0 is 480x960 RGB565 LE.
     * Landscape (lx, ly) -> physical fx = 479 - ly, fy = lx.
     * Adjacent pixels:
     *   (lx0,   ly0  ) -> fb_base[lx0 * 480 + (479 - ly0)]
     *   (lx0+1, ly0  ) -> +480
     *   (lx0,   ly0+1) -> -1
     *   (lx0+1, ly0+1) -> +479
     */
    const u16 *p0 = fb_base + (lx0 * 480u) + (479u - ly0);
    u16 a = p0[0];
    u16 b = p0[-1];
    u16 c = p0[480];
    u16 d = p0[479];

    u32 r0 = ((a >> 11) & 31u); r0 = (r0 << 3) | (r0 >> 2);
    u32 r1 = ((b >> 11) & 31u); r1 = (r1 << 3) | (r1 >> 2);
    u32 r2 = ((c >> 11) & 31u); r2 = (r2 << 3) | (r2 >> 2);
    u32 r3 = ((d >> 11) & 31u); r3 = (r3 << 3) | (r3 >> 2);

    u32 g0 = ((a >> 5) & 63u);  g0 = (g0 << 2) | (g0 >> 4);
    u32 g1 = ((b >> 5) & 63u);  g1 = (g1 << 2) | (g1 >> 4);
    u32 g2 = ((c >> 5) & 63u);  g2 = (g2 << 2) | (g2 >> 4);
    u32 g3 = ((d >> 5) & 63u);  g3 = (g3 << 2) | (g3 >> 4);

    u32 b0 = (a & 31u);         b0 = (b0 << 3) | (b0 >> 2);
    u32 b1 = (b & 31u);         b1 = (b1 << 3) | (b1 >> 2);
    u32 b2 = (c & 31u);         b2 = (b2 << 3) | (b2 >> 2);
    u32 b3 = (d & 31u);         b3 = (b3 << 3) | (b3 >> 2);

    *r_out = (r0 + r1 + r2 + r3 + 2u) >> 2;
    *g_out = (g0 + g1 + g2 + g3 + 2u) >> 2;
    *b_out = (b0 + b1 + b2 + b3 + 2u) >> 2;
}

static void __attribute__((noinline, noreturn, used)) main_entry(u32 *sp) {
    u32 argc = sp[0];
    char **argv = (char **)(sp + 1);
    u32 full_mode = 0;
    if (argc >= 2 && argv[1] && argv[1][0] == 'f') {
        full_mode = 1;
    }

    u32 out_w = full_mode ? 480u : 320u;
    u32 out_h = full_mode ? 240u : 180u;
    u32 port  = full_mode ? 15556u : 15555u;
    u32 y_size = out_w * out_h;
    u32 uv_size = y_size >> 2;
    u32 frame_bytes = y_size + uv_size + uv_size;

    char path[20];
    path[0]  = '/'; path[1]  = 'd'; path[2]  = 'e'; path[3]  = 'v';
    path[4]  = '/'; path[5]  = 'g'; path[6]  = 'r'; path[7]  = 'a';
    path[8]  = 'p'; path[9]  = 'h'; path[10] = 'i'; path[11] = 'c';
    path[12] = 's'; path[13] = '/'; path[14] = 'f'; path[15] = 'b';
    path[16] = '0'; path[17] = '\0';

    s32 fb_fd = sys3(SYS_open, (u32)path, O_RDONLY, 0);
    if (fb_fd < 0) {
        write_err('O', 'P', 'E', 'N');
        (void)sys1(SYS_exit, 1);
    }

    s32 fb_map = sys6(SYS_mmap2, 0, FB_MAP_SIZE, PROT_READ, MAP_SHARED, (u32)fb_fd, 0);
    if ((u32)fb_map >= 0xfffff000u) {
        write_err('M', 'M', 'F', 'B');
        (void)sys1(SYS_exit, 2);
    }
    const u16 *fb_mem = (const u16 *)fb_map;

    s32 out_map = sys6(SYS_mmap2, 0, OUT_BUF_SIZE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, (u32)-1, 0);
    if ((u32)out_map >= 0xfffff000u) {
        write_err('M', 'M', 'O', 'B');
        (void)sys1(SYS_exit, 3);
    }
    u8 *out_buf = (u8 *)out_map;
    u8 *y_plane = out_buf;
    u8 *u_plane = out_buf + y_size;
    u8 *v_plane = out_buf + y_size + uv_size;

    s32 srv_fd = sys3(SYS_socket, AF_INET, SOCK_STREAM, 0);
    if (srv_fd < 0) {
        write_err('S', 'O', 'C', 'K');
        (void)sys1(SYS_exit, 4);
    }

    s32 one = 1;
    (void)sys5(SYS_setsockopt, (u32)srv_fd, SOL_SOCKET, SO_REUSEADDR, (u32)&one, sizeof(one));

    struct sockaddr_in_abi addr;
    zero_bytes((volatile u8 *)&addr, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = (u16)(((port & 0xffu) << 8) | ((port >> 8) & 0xffu));
    addr.sin_addr = 0x0100007fu; /* 127.0.0.1 in network byte order */

    if (sys3(SYS_bind, (u32)srv_fd, (u32)&addr, sizeof(addr)) < 0) {
        write_err('B', 'I', 'N', 'D');
        (void)sys1(SYS_exit, 5);
    }
    if (sys2(SYS_listen, (u32)srv_fd, 4) < 0) {
        write_err('L', 'S', 'T', 'N');
        (void)sys1(SYS_exit, 6);
    }

    /* Notify host that server is ready (non-fatal if stdout is closed). */
    u8 rdy[4];
    rdy[0] = 'O'; rdy[1] = 'K'; rdy[2] = full_mode ? 'F' : '1'; rdy[3] = '\n';
    (void)sys3(SYS_write, 1, (u32)rdy, 4);

    u32 vinfo[64];
    zero_bytes((volatile u8 *)vinfo, sizeof(vinfo));

    for (;;) {
        s32 cli_fd = sys3(SYS_accept, (u32)srv_fd, 0, 0);
        if (cli_fd < 0) {
            if (cli_fd == -EINTR) continue;
            struct timespec_abi slp;
            slp.tv_sec = 0;
            slp.tv_nsec = 50000000;
            (void)sys2(SYS_nanosleep, (u32)&slp, 0);
            continue;
        }

        (void)sys5(SYS_setsockopt, (u32)cli_fd, IPPROTO_TCP, TCP_NODELAY, (u32)&one, sizeof(one));

        for (;;) {
            struct timespec_abi ts0, ts1;
            (void)sys2(SYS_clock_gettime, CLOCK_MONOTONIC, (u32)&ts0);

            const u16 *fb_base = fb_mem;
            if (sys3(SYS_ioctl, (u32)fb_fd, FBIOGET_VSCREENINFO, (u32)vinfo) == 0) {
                if (vinfo[5] >= 960u) {
                    fb_base = fb_mem + (FB_PHYS_W * FB_PHYS_H);
                }
            }

            u8 *yp = y_plane;
            u8 *up = u_plane;
            u8 *vp = v_plane;

            if (full_mode) {
                u32 oy;
                for (oy = 0; oy < 240u; oy++) {
                    u32 ly0 = oy << 1;
                    u32 ox;
                    if ((oy & 1u) == 0u) {
                        for (ox = 0; ox < 480u; ox++) {
                            u32 r, g, b;
                            rgb565_avg4(fb_base, ox << 1, ly0, &r, &g, &b);
                            s32 y = ((66 * (s32)r + 129 * (s32)g + 25 * (s32)b + 128) >> 8) + 16;
                            *yp++ = clamp_u8(y);
                            if ((ox & 1u) == 0u) {
                                s32 u = ((-38 * (s32)r - 74 * (s32)g + 112 * (s32)b + 128) >> 8) + 128;
                                s32 v = ((112 * (s32)r - 94 * (s32)g - 18 * (s32)b + 128) >> 8) + 128;
                                *up++ = clamp_u8(u);
                                *vp++ = clamp_u8(v);
                            }
                        }
                    } else {
                        for (ox = 0; ox < 480u; ox++) {
                            u32 r, g, b;
                            rgb565_avg4(fb_base, ox << 1, ly0, &r, &g, &b);
                            s32 y = ((66 * (s32)r + 129 * (s32)g + 25 * (s32)b + 128) >> 8) + 16;
                            *yp++ = clamp_u8(y);
                        }
                    }
                }
            } else {
                /* OneSeg video region in landscape: lx in [53..906] (854 px), ly in [0..479] (480 px). */
                u32 oy;
                for (oy = 0; oy < 180u; oy++) {
                    u32 ly0 = (oy * 174762u) >> 16; /* max 179 * 174762 / 65536 = 477, ly0+1 = 478 < 480 */
                    u32 ox;
                    if ((oy & 1u) == 0u) {
                        for (ox = 0; ox < 320u; ox++) {
                            u32 lx0 = 53u + ((ox * 174900u) >> 16); /* max 53 + 851 = 904, lx0+1 = 905 < 907 */
                            u32 r, g, b;
                            rgb565_avg4(fb_base, lx0, ly0, &r, &g, &b);
                            s32 y = ((66 * (s32)r + 129 * (s32)g + 25 * (s32)b + 128) >> 8) + 16;
                            *yp++ = clamp_u8(y);
                            if ((ox & 1u) == 0u) {
                                s32 u = ((-38 * (s32)r - 74 * (s32)g + 112 * (s32)b + 128) >> 8) + 128;
                                s32 v = ((112 * (s32)r - 94 * (s32)g - 18 * (s32)b + 128) >> 8) + 128;
                                *up++ = clamp_u8(u);
                                *vp++ = clamp_u8(v);
                            }
                        }
                    } else {
                        for (ox = 0; ox < 320u; ox++) {
                            u32 lx0 = 53u + ((ox * 174900u) >> 16);
                            u32 r, g, b;
                            rgb565_avg4(fb_base, lx0, ly0, &r, &g, &b);
                            s32 y = ((66 * (s32)r + 129 * (s32)g + 25 * (s32)b + 128) >> 8) + 16;
                            *yp++ = clamp_u8(y);
                        }
                    }
                }
            }

            s32 ok = 0;
            send_all(cli_fd, out_buf, frame_bytes, &ok);
            if (!ok) {
                break;
            }

            (void)sys2(SYS_clock_gettime, CLOCK_MONOTONIC, (u32)&ts1);
            s32 dsec = ts1.tv_sec - ts0.tv_sec;
            if (dsec == 0 || dsec == 1) {
                s32 elapsed = dsec * 1000000000 + (ts1.tv_nsec - ts0.tv_nsec);
                if (elapsed >= 0 && elapsed < FRAME_NS) {
                    struct timespec_abi slp;
                    slp.tv_sec = 0;
                    slp.tv_nsec = FRAME_NS - elapsed;
                    (void)sys2(SYS_nanosleep, (u32)&slp, 0);
                }
            }
        }

        (void)sys1(SYS_close, (u32)cli_fd);
    }
}

void __attribute__((naked, section(".text.entry"))) _start(void) {
    __asm__ volatile(
        "mov r0, sp\n"
        "b main_entry\n"
    );
}
