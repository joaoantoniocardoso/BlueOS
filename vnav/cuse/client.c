/* Clients that copy ArduPilot's call patterns. usage: client i2c|spi <dev> [iterations] */
#include <errno.h>
#include <fcntl.h>
#include <linux/i2c-dev.h>
#include <linux/i2c.h>
#include <linux/spi/spidev.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

static int fails;
#define CHECK(cond, ...) do { int ok_ = !!(cond); printf("%s: ", ok_ ? "PASS" : "FAIL"); printf(__VA_ARGS__); printf("\n"); if (!ok_) fails++; } while (0)

static double now_us(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e6 + t.tv_nsec / 1e3;
}

static int cmpd(const void *a, const void *b) { double x = *(double *)a, y = *(double *)b; return (x > y) - (x < y); }

static void stats(const char *name, double *s, int n)
{
    double sum = 0;
    qsort(s, n, sizeof *s, cmpd);
    for (int i = 0; i < n; i++) sum += s[i];
    printf("LATENCY %s n=%d mean_us=%.1f p50_us=%.1f p99_us=%.1f max_us=%.1f\n", name, n, sum / n, s[n / 2], s[(int)(n * 0.99)], s[n - 1]);
}

static int i2c_xfer(int fd, uint16_t addr, const uint8_t *send, uint32_t sl, uint8_t *recv, uint32_t rl)
{
    struct i2c_msg msgs[2] = {};
    unsigned nmsgs = 0;
    if (send && sl) { msgs[nmsgs].addr = addr; msgs[nmsgs].flags = 0; msgs[nmsgs].buf = (uint8_t *)send; msgs[nmsgs].len = sl; nmsgs++; }
    if (recv && rl) { msgs[nmsgs].addr = addr; msgs[nmsgs].flags = I2C_M_RD; msgs[nmsgs].buf = recv; msgs[nmsgs].len = rl; nmsgs++; }
    struct i2c_rdwr_ioctl_data d = {};
    d.msgs = msgs;
    d.nmsgs = nmsgs;
    return ioctl(fd, I2C_RDWR, &d);
}

static int spi_xfer(int fd, const uint8_t *send, uint32_t sl, uint8_t *recv, uint32_t rl)
{
    struct spi_ioc_transfer msgs[2] = {};
    unsigned n = 0;
    if (send && sl) { msgs[n].tx_buf = (uint64_t)(uintptr_t)send; msgs[n].len = sl; msgs[n].speed_hz = 1000000; msgs[n].bits_per_word = 8; n++; }
    if (recv && rl) { msgs[n].rx_buf = (uint64_t)(uintptr_t)recv; msgs[n].len = rl; msgs[n].speed_hz = 1000000; msgs[n].bits_per_word = 8; n++; }
    return n == 1 ? ioctl(fd, SPI_IOC_MESSAGE(1), msgs) : ioctl(fd, SPI_IOC_MESSAGE(2), msgs);
}

int main(int argc, char **argv)
{
    int N = argc > 3 ? atoi(argv[3]) : 10000;
    int fd = open(argv[2], O_RDWR);
    if (fd < 0) { perror("open"); return 2; }
    double *s = malloc(N * sizeof *s);
    uint8_t rx[14], tx[16];
    int r;

    if (!strcmp(argv[1], "i2c")) {
        unsigned long funcs = 0;
        CHECK(ioctl(fd, I2C_FUNCS, &funcs) == 0 && (funcs & I2C_FUNC_I2C), "I2C_FUNCS 0x%lx", funcs);
        uint8_t reg = 0x10;
        r = i2c_xfer(fd, 0x48, &reg, 1, rx, 14);
        CHECK(r == 2 && rx[0] == 0x10 && rx[13] == 0x1d, "I2C_RDWR 2 msgs present: ret=%d rx0=0x%02x rx13=0x%02x", r, rx[0], rx[13]);
        tx[0] = 0x80; tx[1] = 0x55; tx[2] = 0x66;
        r = i2c_xfer(fd, 0x48, tx, 3, NULL, 0);
        reg = 0x80;
        i2c_xfer(fd, 0x48, &reg, 1, rx, 2);
        CHECK(r == 1 && rx[0] == 0x55 && rx[1] == 0x66, "I2C_RDWR write data then read back: ret=%d 0x%02x 0x%02x", r, rx[0], rx[1]);
        errno = 0; r = i2c_xfer(fd, 0x49, &reg, 1, rx, 1);
        CHECK(r == -1 && errno == EREMOTEIO, "I2C_RDWR absent 0x49: ret=%d errno=%d (%s)", r, errno, strerror(errno));
        struct i2c_rdwr_ioctl_data d = {};
        errno = 0; r = ioctl(fd, I2C_RDWR, &d);
        CHECK(r == -1 && errno == EINVAL, "I2C_RDWR nmsgs=0: errno=%d", errno);
        errno = 0; r = ioctl(fd, I2C_SLAVE, 0x80);
        CHECK(r == -1 && errno == EINVAL, "I2C_SLAVE 0x80 (7 bit): errno=%d", errno);
        errno = 0; r = ioctl(fd, 0x7777, 0);
        CHECK(r == -1 && errno == ENOTTY, "unknown ioctl: errno=%d", errno);
        CHECK(ioctl(fd, I2C_SLAVE, 0x48) == 0, "I2C_SLAVE 0x48");
        struct i2c_smbus_ioctl_data sd; union i2c_smbus_data u = {};
        sd.read_write = I2C_SMBUS_READ; sd.command = 0x0f; sd.size = I2C_SMBUS_BYTE_DATA; sd.data = &u;
        r = ioctl(fd, I2C_SMBUS, &sd);
        CHECK(r == 0 && u.byte == 0xA5, "I2C_SMBUS read_byte_data 0x0f: ret=%d val=0x%02x", r, u.byte);
        CHECK(ioctl(fd, I2C_SLAVE, 0x49) == 0, "I2C_SLAVE 0x49 (no device is not an error here)");
        errno = 0; r = ioctl(fd, I2C_SMBUS, &sd);
        CHECK(r == -1 && errno == EREMOTEIO, "I2C_SMBUS absent: errno=%d", errno);

        reg = 0x10;
        for (int i = 0; i < N; i++) { double t = now_us(); i2c_xfer(fd, 0x48, &reg, 1, rx, 14); s[i] = now_us() - t; }
        stats("I2C_RDWR_1w+14r", s, N);
    } else {
        uint8_t mode = 3, m2 = 0;
        CHECK(ioctl(fd, SPI_IOC_WR_MODE, &mode) == 0, "SPI_IOC_WR_MODE 3");
        CHECK(ioctl(fd, SPI_IOC_RD_MODE, &m2) == 0 && m2 == 3, "SPI_IOC_RD_MODE = %u", m2);
        uint32_t m32 = 0xffff; errno = 0;
        CHECK(ioctl(fd, SPI_IOC_WR_MODE32, &m32) == -1 && errno == EINVAL, "SPI_IOC_WR_MODE32 0xffff: errno=%d", errno);
        uint8_t who = 0x75 | 0x80, v = 0;
        r = spi_xfer(fd, &who, 1, &v, 1);
        CHECK(r == 2 && v == 0x12, "SPI_IOC_MESSAGE(2) WHO_AM_I: ret=%d val=0x%02x", r, v);
        who = 0x3b | 0x80;
        r = spi_xfer(fd, &who, 1, rx, 14);
        CHECK(r == 15 && rx[0] == 1 && rx[13] == 14, "SPI_IOC_MESSAGE(2) 1+14: ret=%d rx0=%u rx13=%u", r, rx[0], rx[13]);
        struct spi_ioc_transfer one = {.tx_buf = (uint64_t)(uintptr_t)tx, .rx_buf = (uint64_t)(uintptr_t)rx, .len = 2};
        tx[0] = 0x75 | 0x80; tx[1] = 0;
        r = ioctl(fd, SPI_IOC_MESSAGE(1), &one);
        CHECK(r == 2 && rx[1] == 0x12, "SPI_IOC_MESSAGE(1) full duplex (transfer_fullduplex): ret=%d rx1=0x%02x", r, rx[1]);
        struct spi_ioc_transfer big = {.rx_buf = (uint64_t)(uintptr_t)rx, .len = 5000};
        errno = 0; r = ioctl(fd, SPI_IOC_MESSAGE(1), &big);
        CHECK(r == -1 && errno == EMSGSIZE, "len 5000 > bufsiz: errno=%d", errno);
        errno = 0; r = ioctl(fd, _IOC(_IOC_WRITE, 'k', 0, 33), &one);
        CHECK(r == -1 && errno == EINVAL, "size not multiple of 32: errno=%d", errno);
        errno = 0; r = ioctl(fd, 0x7777, 0);
        CHECK(r == -1 && errno == ENOTTY, "unknown ioctl: errno=%d", errno);

        who = 0x3b | 0x80;
        for (int i = 0; i < N; i++) { double t = now_us(); spi_xfer(fd, &who, 1, rx, 14); s[i] = now_us() - t; }
        stats("SPI_IOC_MESSAGE_1+14", s, N);
    }
    printf("%s\n", fails ? "SOME FAILED" : "ALL PASSED");
    return fails != 0;
}
