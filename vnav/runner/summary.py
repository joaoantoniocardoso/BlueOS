"""usage: summary.py OUT_DIR  -> OUT_DIR/summary.md and summary.json (also appended to $GITHUB_STEP_SUMMARY)"""
import csv, glob, json, math, os, re, statistics as st, sys

OUT = sys.argv[1]
res, md = {}, []


def wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def rows(path):
    try:
        return list(csv.DictReader(open(path)))
    except OSError:
        return []


# firmware dataflash PM
try:
    from pymavlink import mavutil
    bins = sorted(glob.glob(f"{OUT}/**/*.BIN", recursive=True), key=os.path.getmtime)
    if bins:
        m = mavutil.mavlink_connection(bins[-1])
        pm = []
        while (x := m.recv_match(type="PM", blocking=False)) is not None:
            pm.append(x.to_dict())
        if pm:
            res["pm_records"] = len(pm)
            for k in ("LR", "NLon", "NL", "MaxT", "Load", "ErrL", "I2CC", "SPIC"):
                if k in pm[0]:
                    v = [p[k] for p in pm]
                    res[f"pm_{k}"] = {"mean": round(st.mean(v), 1), "min": min(v), "max": max(v)}
            nl, nlon = sum(p["NL"] for p in pm), sum(p["NLon"] for p in pm)
            res["pm_NLon_pct"] = round(100 * nlon / nl, 2)
except Exception as e:
    res["pm_error"] = repr(e)

# attitude: firmware vs SIMSTATE
fw = [(float(r["t"]), r["phase"], float(r["roll"]), float(r["pitch"]), float(r["yaw"])) for r in rows(f"{OUT}/fw_att.csv")]
sim = [(float(r["t"]), float(r["a"]), float(r["b"]), float(r["c"])) for r in rows(f"{OUT}/sitl_mon.csv") if r["type"] == "SIM"]
if fw and sim:
    def nearest(t):
        return min(sim, key=lambda s: abs(s[0] - t))
    pairs = [(f, nearest(f[0])) for f in fw[::5]]
    res["roll_err_deg_mean"] = round(st.mean(abs(math.degrees(wrap(f[2] - s[1]))) for f, s in pairs), 2)
    res["pitch_err_deg_mean"] = round(st.mean(abs(math.degrees(wrap(f[3] - s[2]))) for f, s in pairs), 2)
    yaw = [f for f in fw if f[1] == "yaw"]
    if yaw:
        t1, t2 = yaw[0][0], yaw[-1][0]
        fa, fb = fw[min(range(len(fw)), key=lambda i: abs(fw[i][0] - (t1 - 0.5)))], yaw[-1]
        sa, sb = nearest(t1 - 0.5), nearest(t2)
        res["yaw_test_fw_delta_deg"] = round(math.degrees(wrap(fb[4] - fa[4])), 1)
        res["yaw_test_sim_delta_deg"] = round(math.degrees(wrap(sb[3] - sa[3])), 1)
        res["yaw_sign_ok"] = res["yaw_test_fw_delta_deg"] * res["yaw_test_sim_delta_deg"] > 0 and abs(res["yaw_test_sim_delta_deg"]) > 5
    res["fw_att_samples"] = len(fw)
    res["armed_seen"] = any(r["armed"] != "0" for r in rows(f"{OUT}/fw_att.csv"))

# cpu
cpu = {}
for r in rows(f"{OUT}/cpu.csv"):
    cpu.setdefault(r["name"], []).append(float(r["cpu_pct"]))
res["cpu_pct_of_one_core"] = {k: {"mean": round(st.mean(v), 1), "max": max(v)} for k, v in cpu.items()}

# bench
try:
    res["bench"] = [l.strip() for l in open(f"{OUT}/bench.txt") if "p50" in l]
except OSError:
    pass

json.dump(res, open(f"{OUT}/summary.json", "w"), indent=2)
md.append("## virtual Navigator on the arm64 runner\n")
md.append("```json\n" + json.dumps(res, indent=2) + "\n```")
text = "\n".join(md) + "\n"
open(f"{OUT}/summary.md", "w").write(text)
if os.environ.get("GITHUB_STEP_SUMMARY"):
    open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(text)
print(text)
