import logging
import math
import time

import pytest
from blueos.core import BlueOS
from features.vehicle import VirtualNavigator

logger = logging.getLogger(__name__)
THRUSTERS = range(8)
NEUTRAL_US = 1500
METERS_PER_DEGREE = 111_320


def distance_m(before: dict[str, float], after: dict[str, float]) -> float:
    north = (after["lat"] - before["lat"]) * METERS_PER_DEGREE
    east = (after["lon"] - before["lon"]) * METERS_PER_DEGREE * math.cos(math.radians(before["lat"]))
    return math.hypot(north, east)


@pytest.mark.usefixtures("armed")
def test_motors_change_pwm_and_the_vehicle_moves(vehicle: BlueOS, simulator: VirtualNavigator) -> None:
    vehicle.mavlink.hold(2)
    rest = [simulator.pwm_us(channel) for channel in THRUSTERS]
    before = simulator.truth()
    vehicle.mavlink.hold(5, x=500)
    driven = [simulator.pwm_us(channel) for channel in THRUSTERS]
    after = simulator.truth()
    assert max(abs(a - b) for a, b in zip(driven, rest)) >= 50, (rest, driven)
    assert distance_m(before, after) > 0.1, (before, after)


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def pressures(
    vehicle: BlueOS, simulator: VirtualNavigator, seconds: float, **controls: int
) -> list[tuple[float, float]]:
    """Pairs of the pressure the firmware reads from the water sensor (the first barometer measures air) and the
    simulator's own, taken at the same time"""
    samples: list[tuple[float, float]] = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        vehicle.mavlink.manual_control(**controls)
        samples.append((vehicle.mavlink.message("SCALED_PRESSURE2")["press_abs"], simulator.truth()["pressure"]))
        time.sleep(0.1)
    return samples


@pytest.mark.usefixtures("armed")
def test_depth_changes_when_the_vehicle_dives(vehicle: BlueOS, simulator: VirtualNavigator) -> None:
    before = pressures(vehicle, simulator, 3)
    dive = pressures(vehicle, simulator, 10, z=0)
    hud, position = vehicle.mavlink.message("VFR_HUD"), vehicle.mavlink.message("GLOBAL_POSITION_INT")
    firmware = mean([pair[0] for pair in dive[-10:]]) - mean([pair[0] for pair in before])
    simulated = mean([pair[1] for pair in dive[-10:]]) - mean([pair[1] for pair in before])
    logger.info(
        "pressure change firmware %.1f hPa, simulator %.1f hPa, firmware alt %s relative_alt %s",
        firmware, simulated, hud["alt"], position["relative_alt"],
    )  # fmt: skip
    assert simulated > 10, dive
    assert abs(firmware / simulated - 1) < 0.1, dive
