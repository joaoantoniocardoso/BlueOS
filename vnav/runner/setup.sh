#!/usr/bin/env bash
# Runs as root on the runner before BlueOS starts. Makes the runner look like a Pi 4 with a Navigator.
# Needs: vnav/dtlink built (dtlink.ko), vnav/forwarder built (vnav-forwarder), OUT set to a log directory.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT=${OUT:-/tmp/vnav-out}
D=/var/lib/vnav
mkdir -p $D $OUT
export VNAV_HOST=${VNAV_HOST:-127.0.0.1} VNAV_PORT=${VNAV_PORT:-5770}

# /proc/device-tree: the arm64 runner boots with ACPI, so it has none. soc/ranges is the Pi 4 value.
mkdir -p /run/vnav-dt/soc
printf '\x7e\x00\x00\x00\x00\x00\x00\x00\xfe\x00\x00\x00\x01\x80\x00\x00' > /run/vnav-dt/soc/ranges
lsmod | grep -q '^dtlink' || insmod "$ROOT/vnav/dtlink/dtlink.ko"
od -A x -t x1 /proc/device-tree/soc/ranges

modprobe cuse
for dev in i2c-1 i2c-4 i2c-6 spidev0.0 spidev1.1 spidev1.2; do
    if [ -e /dev/$dev ]; then echo "real /dev/$dev exists" >&2; exit 1; fi
done
start() { # name, args...
    local name=$1; shift
    setsid nohup "$ROOT/vnav/forwarder/vnav-forwarder" "$@" -s -f >"$OUT/forwarder-$name.log" 2>&1 < /dev/null &
    echo $! >> $D/forwarder.pids
}
: > $D/forwarder.pids
start i2c-1 i2c 1; start i2c-4 i2c 4; start i2c-6 i2c 6
start spidev0.0 spi 0 0; start spidev1.1 spi 1 1; start spidev1.2 spi 1 2
for _ in $(seq 50); do
    ok=1; for dev in i2c-1 i2c-4 i2c-6 spidev0.0 spidev1.1 spidev1.2; do [ -e /dev/$dev ] || ok=0; done
    [ $ok = 1 ] && break; sleep 0.2
done
ls -l /dev/i2c-* /dev/spidev*

# /dev/mem: the firmware mmaps GPIO at 0xfe200000
mountpoint -q /dev/mem || { truncate -s $((0xfe201000)) $D/mem; mount --bind $D/mem /dev/mem; }

{ cat /proc/cpuinfo; printf 'Hardware\t: BCM2711\nRevision\t: d03115\nModel\t\t: Raspberry Pi 4 Model B Rev 1.5\n'; } > $D/cpuinfo

# Skips the startup patches: blueos_startup_update.py reboots the host once for a real Pi
mkdir -p /root/.config/blueos && touch /root/.config/blueos/.boot_loop_detector
# ardupilot_manager does not make the firmware log directory
mkdir -p /root/.config/blueos/ardupilot-manager/firmware/logs

# Serial ports of the Navigator: ardupilot_manager only checks that the paths exist
for n in 1 2 3 4 5; do [ -e /dev/ttyAMA$n ] || ln -s null /dev/ttyAMA$n; done
echo "setup done"
