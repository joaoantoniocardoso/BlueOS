import math

import pytest
from blueos.core import BlueOS
from features.vehicle import VirtualNavigator
from scenarios.vehicle.test_health import wait_for_healthy_sensors
from scenarios.vehicle.test_motion import THRUSTERS, distance_m
from utils.retry import wait_until

ATTITUDE_TOLERANCE = math.radians(3)


@pytest.fixture(name="restarted", scope="module")
def restarted_fixture(vehicle: BlueOS) -> None:
    vehicle.restart_firmware()


@pytest.mark.usefixtures("restarted")
def test_sensors_are_healthy_after_a_restart(vehicle: BlueOS) -> None:
    wait_for_healthy_sensors(vehicle)


@pytest.mark.usefixtures("restarted", "armed")
def test_simulator_drives_the_firmware_after_a_restart(vehicle: BlueOS, simulator: VirtualNavigator) -> None:
    def attitude_agrees() -> None:
        # The vehicle disarms when the pilot input stops
        vehicle.mavlink.hold(1)
        attitude, truth = vehicle.mavlink.message("ATTITUDE"), simulator.truth()
        assert abs(attitude["roll"] - truth["roll"]) < ATTITUDE_TOLERANCE, (attitude, truth)
        assert abs(attitude["pitch"] - truth["pitch"]) < ATTITUDE_TOLERANCE, (attitude, truth)

    wait_until(attitude_agrees, 60, interval=0, errors=(AssertionError,), description="the attitude")
    vehicle.mavlink.hold(2)
    rest = [simulator.pwm_us(channel) for channel in THRUSTERS]
    before = simulator.truth()
    vehicle.mavlink.hold(5, x=500)
    driven = [simulator.pwm_us(channel) for channel in THRUSTERS]
    assert max(abs(a - b) for a, b in zip(driven, rest)) >= 50, (rest, driven)
    assert distance_m(before, simulator.truth()) > 0.1
