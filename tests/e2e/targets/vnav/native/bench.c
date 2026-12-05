/*
 * Round trip of one forwarded transfer.
 *   bench cuse [n]              I2C_RDWR on /dev/i2c-1 (BMP280 id) and SPI_IOC_MESSAGE on /dev/spidev1.2 (WHO_AM_I)
 *   bench check                 one call of each ioctl a client uses, with the answers checked; prints the pointer size
 *   bench raw <host> <port> [n] the same two requests, vnav-bridge protocol on a plain TCP socket (no CUSE)
 *   bench stub <port>           server that answers zeros, for a path with no SITL and no QEMU user networking
 * "bad" counts replies that differ from the expected chip id (I2C 0x58, SPI 0x12).
 */
#include <arpa/inet.h>
#include <fcntl.h>
#include <linux/i2c-dev.h>
#include <linux/i2c.h>
#include <linux/spi/spidev.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

static double now_us(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e6 + t.tv_nsec / 1e3;
}

static int cmp(const void *a, const void *b) { return *(double *)a < *(double *)b ? -1 : *(double *)a > *(double *)b; }

static void report(const char *name, double *v, int n, int errors, int bad)
{
    double sum = 0;
    for (int i = 0; i < n; i++)
        sum += v[i];
    qsort(v, n, sizeof *v, cmp);
    printf("%-34s n=%d errors=%d bad=%d mean=%.1f p50=%.1f p99=%.1f max=%.1f us\n", name, n, errors, bad, sum / n,
           v[n / 2], v[(int)(n * 0.99)], v[n - 1]);
    fflush(stdout);
}

static int recv_all(int fd, void *p, size_t n)
{
    while (n) {
        ssize_t k = recv(fd, p, n, 0);
        if (k <= 0)
            return -1;
        p = (uint8_t *)p + k;
        n -= k;
    }
    return 0;
}

static int bench_cuse(int n)
{
    double *v = malloc(n * sizeof *v);
    int errors = 0, bad = 0;
    int fd = open("/dev/i2c-1", O_RDWR);
    uint8_t reg = 0xD0, id = 0;
    struct i2c_msg m[2] = {{.addr = 0x76, .flags = 0, .len = 1, .buf = &reg},
                           {.addr = 0x76, .flags = I2C_M_RD, .len = 1, .buf = &id}};
    struct i2c_rdwr_ioctl_data d = {.msgs = m, .nmsgs = 2};
    for (int i = 0; i < n; i++) {
        id = 0xff;
        double t = now_us();
        if (ioctl(fd, I2C_RDWR, &d) < 0)
            errors++;
        else if (id != 0x58)
            bad++;
        v[i] = now_us() - t;
    }
    report("cuse i2c-1 0x76 RDWR(w1,r1)", v, n, errors, bad);
    close(fd);
    errors = bad = 0;
    fd = open("/dev/spidev1.2", O_RDWR);
    uint8_t tx[2] = {0x75 | 0x80, 0}, rx[2];
    struct spi_ioc_transfer t = {.tx_buf = (uintptr_t)tx, .rx_buf = (uintptr_t)rx, .len = 2};
    for (int i = 0; i < n; i++) {
        rx[1] = 0xff;
        double s = now_us();
        if (ioctl(fd, SPI_IOC_MESSAGE(1), &t) < 0)
            errors++;
        else if (rx[1] != 0x12)
            bad++;
        v[i] = now_us() - s;
    }
    report("cuse spidev1.2 MESSAGE(1) 2 B", v, n, errors, bad);
    return 0;
}

static int failures;

static void check(int ok, const char *what)
{
    printf("%s: %s\n", ok ? "PASS" : "FAIL", what);
    failures += !ok;
}

/* The ids of the default chips (BMP280, ICM20602) and of the alternative ones (BMP388, LSM6DSV) */
static int is_i2c_id(int id) { return id == 0x58 || id == 0x50; }
static int is_spi_id(int id) { return id == 0x12 || id == 0x70; }

/* A 32-bit build of this runs as a compat client of the 64-bit kernel */
static int check_ioctls(void)
{
    printf("pointer size %zu\n", sizeof(void *));
    int fd = open("/dev/i2c-1", O_RDWR);
    if (fd < 0) {
        perror("open i2c-1");
        return 1;
    }
    unsigned long funcs = 0;
    check(ioctl(fd, I2C_FUNCS, &funcs) == 0 && (funcs & I2C_FUNC_I2C), "I2C_FUNCS");
    check(ioctl(fd, I2C_SLAVE, 0x76) == 0, "I2C_SLAVE");
    struct i2c_smbus_ioctl_data sm;
    union i2c_smbus_data data = {.word = 0xffff};
    sm = (struct i2c_smbus_ioctl_data){I2C_SMBUS_READ, 0xD0, I2C_SMBUS_BYTE_DATA, &data};
    check(ioctl(fd, I2C_SMBUS, &sm) == 0 && is_i2c_id(data.byte), "I2C_SMBUS read byte data, barometer id");
    sm = (struct i2c_smbus_ioctl_data){I2C_SMBUS_WRITE, 0xD0, I2C_SMBUS_BYTE, NULL};
    check(ioctl(fd, I2C_SMBUS, &sm) == 0, "I2C_SMBUS write byte");
    uint8_t reg = 0xD0, id = 0xff;
    struct i2c_msg m[2] = {{.addr = 0x76, .flags = 0, .len = 1, .buf = &reg},
                           {.addr = 0x76, .flags = I2C_M_RD, .len = 1, .buf = &id}};
    struct i2c_rdwr_ioctl_data d = {.msgs = m, .nmsgs = 2};
    check(ioctl(fd, I2C_RDWR, &d) == 2 && is_i2c_id(id), "I2C_RDWR write 1, read 1, barometer id");
    close(fd);
    fd = open("/dev/spidev1.2", O_RDWR);
    if (fd < 0) {
        perror("open spidev1.2");
        return 1;
    }
    uint32_t speed = 0;
    check(ioctl(fd, SPI_IOC_RD_MAX_SPEED_HZ, &speed) == 0 && speed, "SPI_IOC_RD_MAX_SPEED_HZ");
    uint8_t tx[2] = {0x75 | 0x80, 0}, rx[2] = {0xff, 0xff};
    struct spi_ioc_transfer t = {.tx_buf = (uintptr_t)tx, .rx_buf = (uintptr_t)rx, .len = 2};
    check(ioctl(fd, SPI_IOC_MESSAGE(1), &t) == 2 && is_spi_id(rx[1]), "SPI_IOC_MESSAGE(1) full duplex, WHO_AM_I");
    struct spi_ioc_transfer t2[2] = {{.tx_buf = (uintptr_t)tx, .len = 1}, {.rx_buf = (uintptr_t)rx, .len = 1}};
    rx[0] = 0xff;
    check(ioctl(fd, SPI_IOC_MESSAGE(2), t2) == 2 && is_spi_id(rx[0]), "SPI_IOC_MESSAGE(2) write then read, WHO_AM_I");
    close(fd);
    return failures;
}

static int bench_raw(const char *host, int port, int n)
{
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(port)};
    inet_pton(AF_INET, host, &a.sin_addr);
    int fd = socket(AF_INET, SOCK_STREAM, 0), one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    if (connect(fd, (struct sockaddr *)&a, sizeof a) < 0) {
        perror("connect");
        return 1;
    }
    double *v = malloc(n * sizeof *v);
    /* I2C: version 0, op 1, bus 1, target 0x76, 2 msgs: write 1 byte (0xD0), read 1 byte */
    uint8_t i2c[] = {0, 1, 1, 0x76, 2, 0, 0x76, 1, 0, 0xD0, 1, 0x76, 1, 0};
    /* SPI: op 2, bus 1, cs 2, 1 transfer: has tx and wants rx, 2 bytes (0xF5, 0) */
    uint8_t spi[] = {0, 2, 1, 2, 1, 6, 0, 2, 0, 0xF5, 0};
    struct {
        const char *name;
        uint8_t *req;
        size_t len, rx;
        int idx, want;
    } tests[] = {{"raw i2c 1 0x76 (w1,r1)", i2c, sizeof i2c, 1, 0, 0x58}, {"raw spi 1.2 2 B", spi, sizeof spi, 2, 1, 0x12}};
    for (int k = 0; k < 2; k++) {
        int errors = 0, bad = 0;
        for (int i = 0; i < n; i++) {
            int32_t st;
            uint8_t buf[4];
            double t = now_us();
            if (send(fd, tests[k].req, tests[k].len, 0) != (ssize_t)tests[k].len || recv_all(fd, &st, 4) < 0 ||
                (st >= 0 && recv_all(fd, buf, tests[k].rx) < 0)) {
                perror("io");
                return 1;
            }
            v[i] = now_us() - t;
            if (st < 0)
                errors++;
            else if (getenv("BENCH_CHECK") && buf[tests[k].idx] != tests[k].want)
                bad++;
        }
        report(tests[k].name, v, n, errors, bad);
    }
    return 0;
}

static int stub(int port)
{
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(port), .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    int ls = socket(AF_INET, SOCK_STREAM, 0), one = 1;
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    if (bind(ls, (struct sockaddr *)&a, sizeof a) < 0 || listen(ls, 8) < 0) {
        perror("bind");
        return 1;
    }
    for (;;) {
        int fd = accept(ls, NULL, NULL);
        if (fork() == 0) {
            setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
            uint8_t h[5], mh[4], junk[8192], out[8192 + 4];
            while (recv_all(fd, h, 5) == 0) {
                size_t rx = 0;
                for (int i = 0; i < h[4]; i++) {
                    if (recv_all(fd, mh, 4) < 0)
                        return 1;
                    size_t len = mh[2] | mh[3] << 8;
                    int has_payload = h[1] == 1 ? !(mh[0] & 1) : !!(mh[0] & 2);
                    if (has_payload && recv_all(fd, junk, len) < 0)
                        return 1;
                    if (h[1] == 1 ? (mh[0] & 1) : (mh[0] & 4))
                        rx += len;
                }
                int32_t st = h[1] == 1 ? h[4] : 2;
                memcpy(out, &st, 4);
                memset(out + 4, 0, rx);
                if (send(fd, out, 4 + rx, 0) < 0)
                    return 1;
            }
            return 0;
        }
        close(fd);
    }
}

int main(int argc, char **argv)
{
    if (argc >= 2 && !strcmp(argv[1], "cuse"))
        return bench_cuse(argc > 2 ? atoi(argv[2]) : 5000);
    if (argc >= 2 && !strcmp(argv[1], "check"))
        return check_ioctls();
    if (argc >= 4 && !strcmp(argv[1], "raw"))
        return bench_raw(argv[2], atoi(argv[3]), argc > 4 ? atoi(argv[4]) : 5000);
    if (argc >= 3 && !strcmp(argv[1], "stub"))
        return stub(atoi(argv[2]));
    fprintf(stderr, "usage: bench cuse [n] | check | raw <host> <port> [n] | stub <port>\n");
    return 1;
}
