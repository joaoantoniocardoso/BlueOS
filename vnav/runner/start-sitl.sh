#!/usr/bin/env bash
# Starts the SITL bridge build. Bridge on 127.0.0.1:5770, SITL MAVLink on TCP 5830 (instance 7).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); AP=$1; OUT=${OUT:-/tmp/vnav-out}
mkdir -p "$OUT" "${RUNNER_TEMP:-/tmp}/sitl-run"; cd "${RUNNER_TEMP:-/tmp}/sitl-run"
SITL_VNAV_PORT=5770 setsid nohup gdb -batch -ex "handle SIGPIPE nostop noprint pass" -ex run -ex bt -ex "info threads" --args "$AP/build/sitl/bin/ardusub" --model vectored --speedup 1 -I7 \
    --defaults "$AP/Tools/autotest/default_params/sub.parm" > "$OUT/sitl.log" 2>&1 < /dev/null &
echo $! > /tmp/vnav-sitl.pid
until ss -ltn | grep -q ':5830 '; do sleep 0.2; done
# SITL waits for the first client on its MAVLink TCP port before it starts the vehicle, and the bridge answers EAGAIN till then.
# This monitor is that client and logs SIMSTATE for the whole run.
setsid nohup /tmp/venv/bin/python "$HERE/sitl_mon.py" "$OUT/sitl_mon.csv" > "$OUT/sitl_mon.log" 2>&1 < /dev/null &
for _ in $(seq 50); do ss -ltn | grep -q ':5770 ' && { echo "sitl up"; exit 0; }; sleep 0.2; done
echo "sitl did not open the bridge port"; tail -20 "$OUT/sitl.log"; exit 1
