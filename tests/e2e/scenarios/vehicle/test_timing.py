import json
import logging

import pytest
from blueos.core import BlueOS
from blueos.dataflash import baro_stats, loop_stats
from features.vehicle import VirtualNavigator

ARMED_SECONDS = 45
NOMINAL_LOOP_RATE_HZ = 200
# Measured on ubuntu-24.04-arm: 200 Hz, 0.26 % long loops in 20 records
MAX_LONG_LOOPS_PCT = 2.0
MAX_LOOP_US = 25_000
MAX_ROUND_TRIP_US = 2_000
logger = logging.getLogger(__name__)


def test_firmware_loop_keeps_its_rate(
    vehicle: BlueOS, simulator: VirtualNavigator, tmp_path_factory: pytest.TempPathFactory
) -> None:
    vehicle.mavlink.arm()
    vehicle.mavlink.hold(ARMED_SECONDS)
    vehicle.mavlink.disarm()
    vehicle.mavlink.hold(3)
    logs = simulator.copy_firmware_logs(tmp_path_factory.mktemp("firmware-logs"))
    stats = loop_stats(logs[-1])
    (tmp_path_factory.getbasetemp() / "loop-stats.json").write_text(json.dumps(stats, indent=2))
    logger.info("loop stats: %s", json.dumps(stats))
    assert stats["errors"] == 0, stats
    assert stats["loop_rate_hz_min"] >= NOMINAL_LOOP_RATE_HZ * 0.95, stats
    assert stats["long_loops_pct"] < MAX_LONG_LOOPS_PCT, stats
    assert stats["max_loop_us_after_first"] < MAX_LOOP_US, stats


def test_bus_round_trip_is_fast(
    vehicle: BlueOS, simulator: VirtualNavigator, tmp_path_factory: pytest.TempPathFactory
) -> None:
    del vehicle
    times = simulator.round_trip_us()
    logger.info("bus round trip: %s", json.dumps(times))
    (tmp_path_factory.getbasetemp() / "round-trip.json").write_text(json.dumps(times, indent=2))
    assert times, "the benchmark printed no result"
    # Measured on ubuntu-24.04-arm with the firmware running: p50 0.1 ms, p99 0.3 ms
    assert all(device["p99"] < MAX_ROUND_TRIP_US for device in times.values()), times


def test_barometers_stay_healthy(
    vehicle: BlueOS, simulator: VirtualNavigator, tmp_path_factory: pytest.TempPathFactory
) -> None:
    vehicle.mavlink.arm()
    vehicle.mavlink.hold(ARMED_SECONDS)
    vehicle.mavlink.disarm()
    vehicle.mavlink.hold(3)
    logs = simulator.copy_firmware_logs(tmp_path_factory.mktemp("firmware-logs"))
    stats = baro_stats(logs[-1])
    (tmp_path_factory.getbasetemp() / "baro-stats.json").write_text(json.dumps(stats, indent=2))
    logger.info("baro stats: %s", json.dumps(stats))
    assert stats["sensor_errors"] == 0, stats
    for instance, barometer in stats.items():
        if instance != "sensor_errors":
            assert barometer["unhealthy_after_settle"] == 0, stats
