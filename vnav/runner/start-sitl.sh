#!/usr/bin/env bash
# Starts the SITL bridge build. Bridge on 127.0.0.1:5770, SITL MAVLink on TCP 5830 (instance 7).
set -euo pipefail
AP=$1; OUT=${OUT:-/tmp/vnav-out}
mkdir -p "$OUT" "${RUNNER_TEMP:-/tmp}/sitl-run"; cd "${RUNNER_TEMP:-/tmp}/sitl-run"
SITL_VNAV_PORT=5770 setsid nohup "$AP/build/sitl/bin/ardusub" --model vectored --speedup 1 -I7 \
    --defaults "$AP/Tools/autotest/default_params/sub.parm" > "$OUT/sitl.log" 2>&1 < /dev/null &
echo $! > /tmp/vnav-sitl.pid
for _ in $(seq 50); do ss -ltn | grep -q ':5770 ' && ss -ltn | grep -q ':5830 ' && { echo "sitl up"; exit 0; }; sleep 0.2; done
echo "sitl did not open its ports"; tail -20 "$OUT/sitl.log"; exit 1
