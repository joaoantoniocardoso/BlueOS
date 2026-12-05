#!/usr/bin/env bash
# Waits for BlueOS to detect Navigator64 and for the firmware HEARTBEAT. Prints what it sees, never fails the job.
OUT=${OUT:-/tmp/vnav-out}; B=http://127.0.0.1
t0=$(date +%s); restarted=0
el() { echo $(( $(date +%s) - t0 )); }
until curl -sf $B/ardupilot-manager/v1.0/board -o $OUT/board.json; do
    [ "$(el)" -gt 900 ] && { echo "RESULT board: no answer in 900 s"; exit 0; }; sleep 5
done
echo "RESULT board after $(el) s: $(cat $OUT/board.json)"
curl -sf $B/ardupilot-manager/v1.0/available_boards > $OUT/available_boards.json || true
echo "available_boards: $(cat $OUT/available_boards.json)"
until curl -sf $B/mavlink2rest/mavlink/vehicles/1/components/1/messages/HEARTBEAT -o $OUT/heartbeat.json; do
    e=$(el)
    if [ "$e" -gt 240 ] && [ $restarted = 0 ]; then
        echo "no HEARTBEAT after $e s, POST restart"; curl -s -X POST $B/ardupilot-manager/v1.0/restart || true; restarted=1
    fi
    [ "$e" -gt 1200 ] && { echo "RESULT heartbeat: none in 1200 s"; exit 0; }; sleep 5
done
echo "RESULT heartbeat after $(el) s: $(head -c 300 $OUT/heartbeat.json)"
