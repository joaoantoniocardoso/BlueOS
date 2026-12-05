#!/usr/bin/env bash
# Runs as root after the tests. Stops the processes setup.sh started and removes its files.
STATE=/var/lib/vnav
umount /dev/mem 2> /dev/null
[ -L "$STATE/mem" ] && losetup --detach "$(readlink "$STATE/mem")"
[ -f "$STATE/forwarder.pids" ] && xargs -r kill < "$STATE/forwarder.pids" 2> /dev/null
rm -rf "$STATE" /run/vnav-dt /root/.config/blueos/.boot_loop_detector
for n in 1 2 3 4 5; do [ "$(readlink "/dev/ttyAMA$n")" = null ] && rm "/dev/ttyAMA$n"; done
exit 0
