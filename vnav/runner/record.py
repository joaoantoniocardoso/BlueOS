"""Records the firmware and SITL for DURATION seconds: ATTITUDE, SIMSTATE, STATUSTEXT, CPU use, bench.
usage: record.py OUT_DIR BENCH_BINARY [DURATION]
Arms at t=0, sends MANUAL_CONTROL yaw (r=400) from t=90 s to t=100 s, disarms at the end."""
import json, os, subprocess, sys, threading, time, urllib.request

OUT, BENCH = sys.argv[1], sys.argv[2]
DURATION = float(sys.argv[3]) if len(sys.argv) > 3 else 200
H = "http://127.0.0.1/mavlink2rest/mavlink"
HDR = {"system_id": 255, "component_id": 240, "sequence": 0}
WATCH = {"firmware": "ardupilot_navigator64", "forwarder": "vnav-forwarder", "sitl": "build/sitl/bin/ardusub"}


def post(msg):
    req = urllib.request.Request(H, json.dumps({"header": HDR, "message": msg}).encode(), {"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=5).read()


def get(name):
    return json.loads(urllib.request.urlopen(f"{H}/vehicles/1/components/1/messages/{name}", timeout=5).read())


def arm(v):
    post({"type": "COMMAND_LONG", "param1": v, "param2": 0, "param3": 0, "param4": 0, "param5": 0, "param6": 0,
          "param7": 0, "command": {"type": "MAV_CMD_COMPONENT_ARM_DISARM"}, "target_system": 1, "target_component": 1,
          "confirmation": 0})


def manual(r):
    post({"type": "MANUAL_CONTROL", "target": 1, "x": 0, "y": 0, "z": 500, "r": r, "buttons": 0})


def pids(pattern):
    found = []
    for p in os.listdir("/proc"):
        if p.isdigit():
            try:
                cmd = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode()
            except OSError:
                continue
            if pattern in cmd and "record.py" not in cmd and "pgrep" not in cmd:
                found.append(int(p))
    return found


def ticks(pid):
    try:
        f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        return int(f[11]) + int(f[12])
    except (OSError, IndexError):
        return None


def sample_cpu(stop, path):
    hz = os.sysconf("SC_CLK_TCK")
    out = open(path, "w")
    out.write("t,name,pid,cpu_pct\n")
    prev = {}
    while not stop.is_set():
        now = time.time()
        for name, pat in WATCH.items():
            for pid in pids(pat):
                tk = ticks(pid)
                if tk is None:
                    continue
                if pid in prev:
                    out.write(f"{now},{name},{pid},{100 * (tk - prev[pid][0]) / hz / (now - prev[pid][1]):.1f}\n")
                prev[pid] = (tk, now)
        out.flush()
        stop.wait(2)


def sample_sitl(stop, path):
    from pymavlink import mavutil
    m = mavutil.mavlink_connection("tcp:127.0.0.1:5830")
    m.mav.request_data_stream_send(1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 10, 1)
    out = open(path, "w")
    out.write("t,type,a,b,c\n")
    while not stop.is_set():
        msg = m.recv_match(type=["ATTITUDE", "SIMSTATE"], blocking=True, timeout=2)
        if msg is None:
            continue
        tag = "ATT" if msg.get_type() == "ATTITUDE" else "SIM"
        out.write(f"{time.time()},{tag},{msg.roll},{msg.pitch},{msg.yaw}\n")
        out.flush()


stop = threading.Event()
threading.Thread(target=sample_cpu, args=(stop, f"{OUT}/cpu.csv"), daemon=True).start()
threading.Thread(target=sample_sitl, args=(stop, f"{OUT}/sitl_mon.csv"), daemon=True).start()

fw = open(f"{OUT}/fw_att.csv", "w")
fw.write("t,phase,roll,pitch,yaw,armed\n")
hb_times, last_st, bench = [], "", None
arm(1)
t0 = time.time()
while time.time() - t0 < DURATION:
    el = time.time() - t0
    phase = "yaw" if 90 <= el < 100 else "armed"
    try:
        manual(400 if phase == "yaw" else 0)
        a = get("ATTITUDE")["message"]
        hb = get("HEARTBEAT")["message"]
        fw.write(f"{time.time()},{phase},{a['roll']},{a['pitch']},{a['yaw']},{hb['base_mode']['bits'] & 128}\n")
        fw.flush()
        st = "".join(c for c in get("STATUSTEXT")["message"]["text"] if c != "\x00")
        if st != last_st:
            print(round(el), "STATUSTEXT", st, flush=True)
            last_st = st
    except Exception as e:
        print(round(el), "poll error", e, flush=True)
    if bench is None and el > 30:
        bench = subprocess.Popen([BENCH, "cuse", "3000"], stdout=open(f"{OUT}/bench.txt", "w"), stderr=subprocess.STDOUT)
    time.sleep(0.1)
try:
    arm(0)
except Exception as e:
    print("disarm error", e)
if bench:
    bench.wait(timeout=120)
stop.set()
time.sleep(1)
print("done")
