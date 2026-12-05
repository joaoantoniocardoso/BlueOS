import statistics
from pathlib import Path
from typing import Any


def loop_stats(log: Path) -> dict[str, float]:
    """Summarizes the PM records of a dataflash log: loop rate, late loops, longest loop and CPU load"""
    from pymavlink import mavutil  # pylint: disable=import-outside-toplevel

    reader = mavutil.mavlink_connection(str(log))
    records: list[dict[str, Any]] = []
    while (record := reader.recv_match(type="PM", blocking=False)) is not None:
        records.append(record.to_dict())
    if not records:
        raise RuntimeError(f"{log} has no PM records")
    loops = sum(record["NL"] for record in records)
    return {
        "records": len(records),
        "loop_rate_hz_min": min(record["LR"] for record in records),
        "long_loops_pct": 100 * sum(record["NLon"] for record in records) / loops,
        "max_loop_us_median": statistics.median(record["MaxT"] for record in records),
        # The first record covers the arming and the start of the log, which block the loop for hundreds of ms
        "max_loop_us_first": records[0]["MaxT"],
        "max_loop_us_after_first": max((record["MaxT"] for record in records[1:]), default=0),
        "load_max": max(record["Load"] for record in records),
        "errors": sum(record["ErrL"] + record["I2CC"] + record["SPIC"] for record in records),
    }


def longest_equal_s(rows: list[dict[str, Any]]) -> float:
    longest, since = 0.0, rows[0]
    for row in rows[1:]:
        if row["Press"] != since["Press"]:
            since = row
        longest = max(longest, (row["TimeUS"] - since["TimeUS"]) / 1e6)
    return round(longest, 2)


def baro_stats(log: Path, settle_s: float = 3, rest_s: float = 10) -> dict[str, Any]:
    """Summarizes the BARO records of a dataflash log per barometer: health after it settled, the longest time its
    pressure did not change (the firmware calls a barometer unhealthy after 2 s for 4.5.3 and 20 s for 4.7), and the
    altitude noise in the first seconds. Also counts the firmware's depth sensor errors."""
    from pymavlink import mavutil  # pylint: disable=import-outside-toplevel

    reader = mavutil.mavlink_connection(str(log))
    records: dict[int, list[dict[str, Any]]] = {}
    sensor_errors = 0
    while (record := reader.recv_match(type=["BARO", "ERR", "MSG"], blocking=False)) is not None:
        fields = record.to_dict()
        if record.get_type() == "BARO":
            records.setdefault(fields["I"], []).append(fields)
        elif record.get_type() == "ERR":
            # BARO (18) code 4 is an unhealthy barometer, FAILSAFE_SENSORS (26) code 3 is the failsafe it starts
            sensor_errors += (fields["Subsys"], fields["ECode"]) in ((18, 4), (26, 3))
        elif "Depth sensor error" in fields["Message"]:
            sensor_errors += 1
    if not records:
        raise RuntimeError(f"{log} has no BARO records")
    stats: dict[str, Any] = {"sensor_errors": sensor_errors}
    for instance, rows in records.items():
        start = rows[0]["TimeUS"] / 1e6
        # 4.5.3 names the health field Health, 4.7 names it H
        unhealthy = [
            row for row in rows if row["TimeUS"] / 1e6 - start >= settle_s and not row.get("Health", row.get("H"))
        ]
        rest = [row["Alt"] for row in rows if row["TimeUS"] / 1e6 - start < rest_s]
        stats[str(instance)] = {
            "records": len(rows),
            "unhealthy_after_settle": len(unhealthy),
            "longest_equal_pressure_s": longest_equal_s(rows),
            "alt_std_rest_m": round(statistics.pstdev(rest), 4) if len(rest) > 1 else 0.0,
        }
    return stats
