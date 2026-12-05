#!/bin/bash
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null
apt-get install -y -qq gcc libfuse3-dev pkg-config python3-venv >/dev/null
python3 -m venv /venv && /venv/bin/pip -q install smbus2
B=/tmp/build; mkdir -p $B
gcc -O2 -Wall -o $B/vnav-cuse /spike/vnav-cuse.c $(pkg-config --cflags --libs fuse3)
gcc -O2 -Wall -o $B/client /spike/client.c
$B/vnav-cuse i2c -f & $B/vnav-cuse spi -f &
mknode() { for i in $(seq 50); do [ -e /sys/class/cuse/$1/dev ] && break; sleep 0.1; done
  [ -e /dev/$1 ] || mknod /dev/$1 c $(cut -d: -f1 /sys/class/cuse/$1/dev) $(cut -d: -f2 /sys/class/cuse/$1/dev); }
mknode vnav-spike-i2c; mknode vnav-spike-spidev
ls -l /dev/vnav-spike-*; ls /sys/class/cuse
echo "== C client i2c"; $B/client i2c /dev/vnav-spike-i2c 10000
echo "== C client spi"; $B/client spi /dev/vnav-spike-spidev 10000
echo "== smbus2"; /venv/bin/python /spike/smbus_client.py /dev/vnav-spike-i2c
