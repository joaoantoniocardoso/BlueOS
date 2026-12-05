/* CUSE spike: one process serves one fake device: "i2c" (vnav-spike-i2c) or "spi" (vnav-spike-spidev). */
#define FUSE_USE_VERSION 31
#include <errno.h>
#include <fuse3/cuse_lowlevel.h>
#include <linux/i2c-dev.h>
#include <linux/i2c.h>
#include <linux/spi/spidev.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/uio.h>

#define I2C_ADDR 0x48
#define MAX_IOV 128
#define I2C_MAX_MSGS 42 /* I2C_RDWR_IOCTL_MAX_MSGS in i2c-dev.c */
#define SPI_BUFSIZ 4096 /* spidev default bufsiz */

static int is_i2c;
static uint8_t regs[256];
static uint8_t spi_regs[256];
static uint8_t spi_mode, spi_lsb, spi_bits = 8;
static uint32_t spi_speed = 500000;

struct fd_state {
    uint16_t addr;
    int tenbit;
};

static void retry(fuse_req_t req, struct iovec *in, int nin, struct iovec *out, int nout)
{
    fuse_reply_ioctl_retry(req, in, nin, out, nout);
}

static void i2c_ioctl(fuse_req_t req, unsigned cmd, void *arg, struct fuse_file_info *fi, const char *in_buf,
                      size_t in_bufsz, size_t out_bufsz)
{
    static uint8_t ptr;
    struct fd_state *st = (struct fd_state *)fi->fh;

    switch (cmd) {
    case I2C_SLAVE:
    case I2C_SLAVE_FORCE: {
        unsigned long a = (unsigned long)arg;
        if (a > 0x3ff || (!st->tenbit && a > 0x7f)) {
            fuse_reply_err(req, EINVAL);
            return;
        }
        st->addr = a;
        fuse_reply_ioctl(req, 0, NULL, 0);
        return;
    }
    case I2C_TENBIT:
        st->tenbit = !!(unsigned long)arg;
        fuse_reply_ioctl(req, 0, NULL, 0);
        return;
    case I2C_RETRIES:
    case I2C_TIMEOUT:
    case I2C_PEC:
        fuse_reply_ioctl(req, 0, NULL, 0);
        return;
    case I2C_FUNCS: {
        /* the kernel does put_user(unsigned long): 8 bytes on arm64 and x86_64 */
        unsigned long f = I2C_FUNC_I2C | I2C_FUNC_SMBUS_EMUL;
        struct iovec out = {arg, sizeof f};
        if (out_bufsz < sizeof f)
            retry(req, NULL, 0, &out, 1);
        else
            fuse_reply_ioctl(req, 0, &f, sizeof f);
        return;
    }
    case I2C_RDWR: {
        struct i2c_rdwr_ioctl_data d;
        struct i2c_msg m[I2C_MAX_MSGS];
        struct iovec in[2 + I2C_MAX_MSGS], out[I2C_MAX_MSGS];
        int nin = 2, nout = 0;
        size_t w = 0, r = 0;

        if (in_bufsz < sizeof d) {
            struct iovec i0 = {arg, sizeof d};
            retry(req, &i0, 1, NULL, 0);
            return;
        }
        memcpy(&d, in_buf, sizeof d);
        if (d.nmsgs < 1 || d.nmsgs > I2C_MAX_MSGS) {
            fuse_reply_err(req, EINVAL);
            return;
        }
        size_t base = sizeof d + d.nmsgs * sizeof(struct i2c_msg);
        in[0] = (struct iovec){arg, sizeof d};
        in[1] = (struct iovec){d.msgs, d.nmsgs * sizeof(struct i2c_msg)};
        if (in_bufsz < base) {
            retry(req, in, 2, NULL, 0);
            return;
        }
        memcpy(m, in_buf + sizeof d, d.nmsgs * sizeof(struct i2c_msg));
        for (unsigned i = 0; i < d.nmsgs; i++) {
            if (m[i].len > 8192 || (m[i].flags & I2C_M_RECV_LEN)) {
                fuse_reply_err(req, EINVAL);
                return;
            }
            if (!m[i].len)
                continue;
            if (m[i].flags & I2C_M_RD) {
                out[nout++] = (struct iovec){m[i].buf, m[i].len};
                r += m[i].len;
            } else {
                in[nin++] = (struct iovec){m[i].buf, m[i].len};
                w += m[i].len;
            }
        }
        if (in_bufsz != base + w || out_bufsz != r) {
            retry(req, in, nin, out, nout);
            return;
        }
        uint8_t *outbuf = malloc(r + 1);
        const uint8_t *wp = (const uint8_t *)in_buf + base;
        size_t o = 0;
        for (unsigned i = 0; i < d.nmsgs; i++) {
            if (m[i].addr != I2C_ADDR) {
                free(outbuf);
                fuse_reply_err(req, EREMOTEIO);
                return;
            }
            if (m[i].flags & I2C_M_RD) {
                for (unsigned j = 0; j < m[i].len; j++)
                    outbuf[o++] = regs[ptr++];
            } else if (m[i].len) {
                ptr = wp[0];
                for (unsigned j = 1; j < m[i].len; j++)
                    regs[ptr++] = wp[j];
                wp += m[i].len;
            }
        }
        fuse_reply_ioctl(req, d.nmsgs, outbuf, r);
        free(outbuf);
        return;
    }
    case I2C_SMBUS: {
        struct i2c_smbus_ioctl_data sd;
        struct iovec in[2], out[1];
        if (in_bufsz < sizeof sd) {
            struct iovec i0 = {arg, sizeof sd};
            retry(req, &i0, 1, NULL, 0);
            return;
        }
        memcpy(&sd, in_buf, sizeof sd);
        if (sd.read_write > 1 || sd.size > I2C_SMBUS_I2C_BLOCK_DATA) {
            fuse_reply_err(req, EINVAL);
            return;
        }
        int nodata = sd.size == I2C_SMBUS_QUICK || (sd.size == I2C_SMBUS_BYTE && sd.read_write == I2C_SMBUS_WRITE);
        if (!nodata && !sd.data) {
            fuse_reply_err(req, EINVAL);
            return;
        }
        if (sd.size > I2C_SMBUS_WORD_DATA) {
            fuse_reply_err(req, EOPNOTSUPP); /* block and proc-call transfers not modelled */
            return;
        }
        size_t dsz = sd.size == I2C_SMBUS_WORD_DATA ? 2 : (nodata ? 0 : 1);
        int rd = sd.read_write == I2C_SMBUS_READ && sd.size != I2C_SMBUS_QUICK;
        if (dsz && (in_bufsz != sizeof sd + dsz || out_bufsz != (rd ? dsz : 0))) {
            in[0] = (struct iovec){arg, sizeof sd};
            in[1] = (struct iovec){sd.data, dsz};
            out[0] = (struct iovec){sd.data, dsz};
            retry(req, in, 2, rd ? out : NULL, rd ? 1 : 0);
            return;
        }
        if (st->addr != I2C_ADDR) {
            fuse_reply_err(req, EREMOTEIO);
            return;
        }
        uint8_t val[2] = {0, 0};
        const uint8_t *din = (const uint8_t *)in_buf + sizeof sd;
        if (sd.size == I2C_SMBUS_BYTE) {
            if (rd)
                val[0] = regs[ptr++];
            else
                ptr = sd.command;
        } else if (sd.size != I2C_SMBUS_QUICK) {
            ptr = sd.command;
            for (size_t j = 0; j < dsz; j++) {
                if (rd)
                    val[j] = regs[ptr++];
                else
                    regs[ptr++] = din[j];
            }
        }
        fuse_reply_ioctl(req, 0, rd ? val : NULL, rd ? dsz : 0);
        return;
    }
    default:
        fuse_reply_err(req, ENOTTY);
    }
}

static void spi_ioctl(fuse_req_t req, unsigned cmd, void *arg, const char *in_buf, size_t in_bufsz, size_t out_bufsz)
{
    if (_IOC_TYPE(cmd) != SPI_IOC_MAGIC) {
        fuse_reply_err(req, ENOTTY);
        return;
    }
    if (_IOC_NR(cmd) == _IOC_NR(SPI_IOC_MESSAGE(0)) && _IOC_DIR(cmd) == _IOC_WRITE) {
        size_t tsz = _IOC_SIZE(cmd);
        if (tsz % sizeof(struct spi_ioc_transfer)) {
            fuse_reply_err(req, EINVAL);
            return;
        }
        unsigned n = tsz / sizeof(struct spi_ioc_transfer);
        if (!n) {
            fuse_reply_ioctl(req, 0, NULL, 0);
            return;
        }
        if (in_bufsz < tsz) {
            struct iovec i0 = {arg, tsz};
            retry(req, &i0, 1, NULL, 0);
            return;
        }
        struct spi_ioc_transfer *t = malloc(tsz);
        struct iovec *in = malloc((1 + n) * sizeof *in), *out = malloc(n * sizeof *out);
        memcpy(t, in_buf, tsz);
        int nin = 1, nout = 0;
        size_t w = 0, r = 0, total = 0;
        in[0] = (struct iovec){arg, tsz};
        for (unsigned i = 0; i < n; i++) {
            total += t[i].len;
            if (!t[i].len)
                continue;
            if (t[i].tx_buf) {
                in[nin++] = (struct iovec){(void *)(uintptr_t)t[i].tx_buf, t[i].len};
                w += t[i].len;
            }
            if (t[i].rx_buf) {
                out[nout++] = (struct iovec){(void *)(uintptr_t)t[i].rx_buf, t[i].len};
                r += t[i].len;
            }
        }
        if (total > SPI_BUFSIZ) {
            fuse_reply_err(req, EMSGSIZE);
        } else if (in_bufsz != tsz + w || out_bufsz != r) {
            retry(req, in, nin, out, nout);
        } else {
            uint8_t *outbuf = malloc(r + 1);
            const uint8_t *tx = (const uint8_t *)in_buf + tsz;
            size_t o = 0, pos = 0;
            uint8_t c = 0;
            for (unsigned i = 0; i < n; i++) {
                const uint8_t *txp = t[i].tx_buf ? tx : NULL;
                for (unsigned j = 0; j < t[i].len; j++, pos++) {
                    uint8_t b = txp ? txp[j] : 0, rx = 0;
                    if (pos == 0) {
                        c = b;
                    } else if (c & 0x80) {
                        rx = spi_regs[(uint8_t)((c & 0x7f) + pos - 1)];
                    } else if (((c & 0x7f) + pos - 1) != 0x75) {
                        spi_regs[(uint8_t)((c & 0x7f) + pos - 1)] = b;
                    }
                    if (t[i].rx_buf)
                        outbuf[o++] = rx;
                }
                if (t[i].tx_buf)
                    tx += t[i].len;
            }
            fuse_reply_ioctl(req, total, outbuf, r);
            free(outbuf);
        }
        free(t);
        free(in);
        free(out);
        return;
    }
    unsigned nr = _IOC_NR(cmd);
    size_t sz = _IOC_SIZE(cmd);
    uint32_t v = 0;
    if (_IOC_DIR(cmd) == _IOC_READ) {
        struct iovec out = {arg, sz};
        if (out_bufsz < sz) {
            retry(req, NULL, 0, &out, 1);
            return;
        }
        switch (nr) {
        case 1: v = spi_mode; break;
        case 2: v = spi_lsb; break;
        case 3: v = spi_bits; break;
        case 4: v = spi_speed; break;
        case 5: v = spi_mode; break;
        default: fuse_reply_err(req, ENOTTY); return;
        }
        fuse_reply_ioctl(req, 0, &v, sz); /* little-endian: low bytes first */
    } else if (_IOC_DIR(cmd) == _IOC_WRITE) {
        struct iovec in = {arg, sz};
        if (in_bufsz < sz) {
            retry(req, &in, 1, NULL, 0);
            return;
        }
        memcpy(&v, in_buf, sz < 4 ? sz : 4);
        switch (nr) {
        case 1: case 5:
            if (v > 0xff) { fuse_reply_err(req, EINVAL); return; }
            spi_mode = v; break;
        case 2: spi_lsb = v; break;
        case 3: spi_bits = v ? v : 8; break;
        case 4: spi_speed = v; break;
        default: fuse_reply_err(req, ENOTTY); return;
        }
        fuse_reply_ioctl(req, 0, NULL, 0);
    } else {
        fuse_reply_err(req, ENOTTY);
    }
}

static void vn_ioctl(fuse_req_t req, int cmd, void *arg, struct fuse_file_info *fi, unsigned flags,
                     const void *in_buf, size_t in_bufsz, size_t out_bufsz)
{
    if (flags & FUSE_IOCTL_COMPAT) {
        fuse_reply_err(req, ENOTTY); /* 32-bit client on 64-bit kernel: not covered */
        return;
    }
    if (is_i2c)
        i2c_ioctl(req, (unsigned)cmd, arg, fi, in_buf, in_bufsz, out_bufsz);
    else
        spi_ioctl(req, (unsigned)cmd, arg, in_buf, in_bufsz, out_bufsz);
}

static void vn_open(fuse_req_t req, struct fuse_file_info *fi)
{
    fi->fh = (uintptr_t)calloc(1, sizeof(struct fd_state));
    fuse_reply_open(req, fi);
}

static void vn_release(fuse_req_t req, struct fuse_file_info *fi)
{
    free((void *)fi->fh);
    fuse_reply_err(req, 0);
}

static const struct cuse_lowlevel_ops ops = {.open = vn_open, .release = vn_release, .ioctl = vn_ioctl};

int main(int argc, char **argv)
{
    if (argc < 2 || (strcmp(argv[1], "i2c") && strcmp(argv[1], "spi"))) {
        fprintf(stderr, "usage: %s i2c|spi [-f] [-d]\n", argv[0]);
        return 1;
    }
    is_i2c = !strcmp(argv[1], "i2c");
    regs[0x0f] = 0xA5;
    for (int i = 0; i < 14; i++)
        regs[0x10 + i] = 0x10 + i;
    spi_regs[0x75] = 0x12;
    for (int i = 0; i < 14; i++)
        spi_regs[0x3b + i] = i + 1;
    char name[64];
    snprintf(name, sizeof name, "DEVNAME=%s", is_i2c ? "vnav-spike-i2c" : "vnav-spike-spidev");
    const char *dev_info_argv[] = {name};
    struct cuse_info ci = {.dev_info_argc = 1, .dev_info_argv = dev_info_argv, .flags = CUSE_UNRESTRICTED_IOCTL};
    argv[1] = argv[0];
    return cuse_lowlevel_main(argc - 1, argv + 1, &ci, &ops, NULL);
}
