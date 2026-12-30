#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <errno.h>
#include <signal.h>
#include <unistd.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>
#include <libimobiledevice/libimobiledevice.h>
#include <libimobiledevice/lockdown.h>

static volatile sig_atomic_t g_exit = 0;

static void handle_signal(int sig)
{
    (void)sig;
    g_exit = 1;
}

typedef struct {
    int client_fd;
    idevice_connection_t conn;
    volatile sig_atomic_t stop;
    pthread_mutex_t io_lock;
} bridge_ctx;

static int send_all(int fd, const unsigned char *buf, size_t len)
{
    size_t off = 0;
    while (off < len) {
        ssize_t r = send(fd, buf + off, len - off, 0);
        if (r < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (r == 0) {
            return -1;
        }
        off += (size_t)r;
    }
    return 0;
}

static void run_bridge(bridge_ctx *ctx, unsigned long long *tx_bytes,
                       unsigned long long *rx_bytes)
{
    unsigned char buf[4096];
    unsigned char rxbuf[4096];
    *tx_bytes = 0;
    *rx_bytes = 0;

    /* Make client fd non-blocking for poll(0) loop */
    int flags = fcntl(ctx->client_fd, F_GETFL, 0);
    if (flags >= 0) {
        fcntl(ctx->client_fd, F_SETFL, flags | O_NONBLOCK);
    }

    while (!ctx->stop && !g_exit) {
        /* 1. TCP -> carkit : immediate poll check */
        struct pollfd pfd;
        pfd.fd = ctx->client_fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, 0);
        if (pr > 0 && (pfd.revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t r = recv(ctx->client_fd, buf, sizeof(buf), 0);
            if (r == 0) {
                printf("client: EOF\n");
                ctx->stop = 1;
            } else if (r < 0) {
                if (errno != EAGAIN && errno != EWOULDBLOCK &&
                    errno != EINTR) {
                    printf("client: recv error: %s\n", strerror(errno));
                    ctx->stop = 1;
                }
            } else {
                size_t off = 0;
                size_t total = (size_t)r;
                int failed = 0;
                while (off < total && !ctx->stop) {
                    size_t chunk = total - off;
                    if (chunk > 256) {
                        chunk = 256;
                    }
                    uint32_t sent = 0;
                    idevice_error_t err;
                    pthread_mutex_lock(&ctx->io_lock);
                    err = idevice_connection_send(
                        ctx->conn, (const char *)(buf + off),
                        (uint32_t)chunk, &sent);
                    pthread_mutex_unlock(&ctx->io_lock);
                    if (err != IDEVICE_E_SUCCESS) {
                        printf("carkit: send error %d (off %zu/%zu)\n",
                               (int)err, off, total);
                        failed = 1;
                        break;
                    }
                    if (sent == 0) {
                        printf("carkit: send returned 0\n");
                        failed = 1;
                        break;
                    }
                    off += sent;
                }
                *tx_bytes += off;
                if (failed) {
                    ctx->stop = 1;
                }
            }
        } else if (pr < 0 && errno != EINTR) {
            printf("poll error: %s\n", strerror(errno));
            ctx->stop = 1;
        }

        if (ctx->stop || g_exit) {
            break;
        }

        /* 2. carkit -> TCP : short timeout receive */
        {
            uint32_t n = 0;
            idevice_error_t err;
            pthread_mutex_lock(&ctx->io_lock);
            err = idevice_connection_receive_timeout(
                ctx->conn, (char *)rxbuf, sizeof(rxbuf), &n, 10);
            pthread_mutex_unlock(&ctx->io_lock);

            if (n > 0) {
                if (send_all(ctx->client_fd, rxbuf, n) < 0) {
                    printf("client: send error: %s\n", strerror(errno));
                    ctx->stop = 1;
                } else {
                    *rx_bytes += n;
                }
                /* Drain bursts with timeout=1, checking TCP each iter */
                if (err == IDEVICE_E_SUCCESS && !ctx->stop) {
                    while (!ctx->stop && !g_exit) {
                        /* Check client readability every iteration */
                        struct pollfd pfd2;
                        pfd2.fd = ctx->client_fd;
                        pfd2.events = POLLIN;
                        pfd2.revents = 0;
                        int pr2 = poll(&pfd2, 1, 0);
                        if (pr2 > 0 && (pfd2.revents & (POLLIN | POLLHUP |
                                                       POLLERR))) {
                            ssize_t r = recv(ctx->client_fd, buf,
                                             sizeof(buf), 0);
                            if (r == 0) {
                                ctx->stop = 1;
                            } else if (r < 0) {
                                if (errno != EAGAIN &&
                                    errno != EWOULDBLOCK &&
                                    errno != EINTR) {
                                    ctx->stop = 1;
                                }
                            } else {
                                size_t off = 0;
                                size_t total = (size_t)r;
                                int failed = 0;
                                while (off < total && !ctx->stop) {
                                    size_t chunk = total - off;
                                    if (chunk > 256) {
                                        chunk = 256;
                                    }
                                    uint32_t sent = 0;
                                    idevice_error_t e2;
                                    pthread_mutex_lock(&ctx->io_lock);
                                    e2 = idevice_connection_send(
                                        ctx->conn,
                                        (const char *)(buf + off),
                                        (uint32_t)chunk, &sent);
                                    pthread_mutex_unlock(&ctx->io_lock);
                                    if (e2 != IDEVICE_E_SUCCESS || sent == 0) {
                                        failed = 1;
                                        break;
                                    }
                                    off += sent;
                                }
                                *tx_bytes += off;
                                if (failed) {
                                    ctx->stop = 1;
                                }
                            }
                        }
                        if (ctx->stop || g_exit) {
                            break;
                        }
                        uint32_t n2 = 0;
                        idevice_error_t err2;
                        pthread_mutex_lock(&ctx->io_lock);
                        err2 = idevice_connection_receive_timeout(
                            ctx->conn, (char *)rxbuf, sizeof(rxbuf),
                            &n2, 1);
                        pthread_mutex_unlock(&ctx->io_lock);
                        if (n2 > 0) {
                            if (send_all(ctx->client_fd, rxbuf, n2) < 0) {
                                ctx->stop = 1;
                            } else {
                                *rx_bytes += n2;
                            }
                        }
                        if (err2 == IDEVICE_E_TIMEOUT || n2 == 0) {
                            break;
                        }
                        if (err2 != IDEVICE_E_SUCCESS &&
                            err2 != IDEVICE_E_TIMEOUT) {
                            printf("carkit: receive error %d\n",
                                   (int)err2);
                            ctx->stop = 1;
                            break;
                        }
                        if (err2 != IDEVICE_E_SUCCESS) {
                            break;
                        }
                    }
                }
            } else if (err != IDEVICE_E_SUCCESS && err != IDEVICE_E_TIMEOUT) {
                printf("carkit: receive error %d\n", (int)err);
                ctx->stop = 1;
            }
            /* IDEVICE_E_TIMEOUT with n==0: normal, loop again */
        }
    }
}

int main(int argc, char **argv)
{
    const char *udid = NULL;
    int port = 18710;
    int oneshot = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--udid") == 0 && i + 1 < argc) {
            udid = argv[++i];
        } else if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
            port = atoi(argv[++i]);
            if (port <= 0 || port > 65535) {
                fprintf(stderr, "invalid port\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--oneshot") == 0) {
            oneshot = 1;
        } else {
            fprintf(stderr,
                    "Usage: %s [--udid UDID] [--port PORT] [--oneshot]\n",
                    argv[0]);
            return 1;
        }
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);
    setvbuf(stdout, NULL, _IOLBF, 0);

    int listen_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (listen_fd < 0) {
        perror("socket");
        return 1;
    }
    int opt = 1;
    if (setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &opt,
                   sizeof(opt)) < 0) {
        perror("setsockopt SO_REUSEADDR");
        close(listen_fd);
        return 1;
    }
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((uint16_t)port);
    if (bind(listen_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(listen_fd);
        return 1;
    }
    if (listen(listen_fd, 4) < 0) {
        perror("listen");
        close(listen_fd);
        return 1;
    }
    printf("listening on 127.0.0.1:%d%s\n", port,
           oneshot ? " (oneshot)" : "");

    while (!g_exit) {
        struct sockaddr_in peer;
        socklen_t peer_len = sizeof(peer);
        int client_fd = accept(listen_fd, (struct sockaddr *)&peer,
                               &peer_len);
        if (client_fd < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (g_exit) {
                break;
            }
            perror("accept");
            if (oneshot) {
                break;
            }
            continue;
        }
        int nodelay = 1;
        setsockopt(client_fd, IPPROTO_TCP, TCP_NODELAY, &nodelay,
                   sizeof(nodelay));

        printf("client connected from %s:%d\n",
               inet_ntoa(peer.sin_addr), ntohs(peer.sin_port));

        idevice_t device = NULL;
        lockdownd_client_t lockdown = NULL;
        lockdownd_service_descriptor_t service = NULL;
        idevice_connection_t conn = NULL;
        idevice_error_t err;
        lockdownd_error_t lerr;

        err = idevice_new_with_options(&device, udid, IDEVICE_LOOKUP_USBMUX);
        if (err != IDEVICE_E_SUCCESS || device == NULL) {
            printf("idevice_new_with_options failed: %d\n", (int)err);
            close(client_fd);
            if (oneshot) {
                break;
            }
            continue;
        }
        lerr = lockdownd_client_new_with_handshake(
            device, &lockdown, "is01-carplay-bridge");
        if (lerr != LOCKDOWN_E_SUCCESS || lockdown == NULL) {
            printf("lockdownd_client_new_with_handshake failed: %d\n",
                   (int)lerr);
            idevice_free(device);
            close(client_fd);
            if (oneshot) {
                break;
            }
            continue;
        }
        lerr = lockdownd_start_service(lockdown, "com.apple.carkit.service",
                                       &service);
        if (lerr != LOCKDOWN_E_SUCCESS || service == NULL) {
            printf("lockdownd_start_service failed: %d\n", (int)lerr);
            lockdownd_client_free(lockdown);
            idevice_free(device);
            close(client_fd);
            if (oneshot) {
                break;
            }
            continue;
        }
        err = idevice_connect(device, service->port, &conn);
        if (err != IDEVICE_E_SUCCESS || conn == NULL) {
            printf("idevice_connect failed: %d port %d\n", (int)err,
                   service->port);
            lockdownd_service_descriptor_free(service);
            lockdownd_client_free(lockdown);
            idevice_free(device);
            close(client_fd);
            if (oneshot) {
                break;
            }
            continue;
        }
        if (service->ssl_enabled != 0) {
            err = idevice_connection_enable_ssl(conn);
            if (err != IDEVICE_E_SUCCESS) {
                printf("idevice_connection_enable_ssl failed: %d\n",
                       (int)err);
                idevice_disconnect(conn);
                lockdownd_service_descriptor_free(service);
                lockdownd_client_free(lockdown);
                idevice_free(device);
                close(client_fd);
                if (oneshot) {
                    break;
                }
                continue;
            }
        }

        printf("bridge session started port=%d ssl_enabled=%d\n",
               service->port, service->ssl_enabled);

        bridge_ctx ctx;
        ctx.client_fd = client_fd;
        ctx.conn = conn;
        ctx.stop = 0;
        pthread_mutex_init(&ctx.io_lock, NULL);

        unsigned long long tx_bytes = 0;
        unsigned long long rx_bytes = 0;
        run_bridge(&ctx, &tx_bytes, &rx_bytes);

        pthread_mutex_destroy(&ctx.io_lock);
        printf("session ended tx_bytes=%llu rx_bytes=%llu\n", tx_bytes,
               rx_bytes);

        /* Strict cleanup order: keep lockdown alive until disconnect */
        idevice_disconnect(conn);
        lockdownd_service_descriptor_free(service);
        lockdownd_client_free(lockdown);
        idevice_free(device);
        close(client_fd);

        if (oneshot) {
            break;
        }
    }

    close(listen_fd);
    printf("exiting\n");
    return 0;
}