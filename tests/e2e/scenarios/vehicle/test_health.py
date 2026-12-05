import math

import pytest
from blueos.core import BlueOS
from features.vehicle import VirtualNavigator
from utils.retry import wait_until

# MAV_SYS_STATUS_SENSOR_*
GYRO, ACCEL, MAG, ABSOLUTE_PRESSURE, BATTERY = 0x1, 0x2, 0x4, 0x8, 0x2000000
ATTITUDE_TOLERANCE = math.radians(3)
# The firmware has no position, so its yaw is relative to magnetic north. Measured at the SITL home: 0.2000 rad
DECLINATION = 0.2


def wrap(angle: float) -> float:
    return (angle + math.pi) % (2 * math.pi) - math.pi


def wait_for_healthy_sensors(vehicle: BlueOS) -> None:
    def all_healthy() -> None:
        status = vehicle.mavlink.message("SYS_STATUS")
        present = status["onboard_control_sensors_present"]["bits"]
        health = status["onboard_control_sensors_health"]["bits"]
        sensors = {"gyro": GYRO, "accel": ACCEL, "mag": MAG, "baro": ABSOLUTE_PRESSURE, "battery": BATTERY}
        problems = {
            name: "missing" if not present & bit else "unhealthy"
            for name, bit in sensors.items()
            if not present & health & bit
        }
        assert not problems, f"{problems}, present {present:#x}, health {health:#x}"

    # The barometer needs about 15 s to calibrate
    wait_until(all_healthy, 90, interval=2, errors=(AssertionError,), description="the sensors being healthy")


def test_sensors_become_present_and_healthy(vehicle: BlueOS) -> None:
    wait_for_healthy_sensors(vehicle)


def test_firmware_reports_no_degraded_sensor(vehicle: BlueOS) -> None:
    text = "".join(vehicle.mavlink.message("STATUSTEXT")["text"])
    assert "degraded" not in text.lower(), text


@pytest.mark.parametrize("axis", ["roll", "pitch", "yaw"])
def test_attitude_matches_the_simulator(vehicle: BlueOS, simulator: VirtualNavigator, axis: str) -> None:
    attitude, truth = vehicle.mavlink.message("ATTITUDE"), simulator.truth()
    expected = truth[axis] - (DECLINATION if axis == "yaw" else 0)
    assert abs(wrap(attitude[axis] - expected)) < ATTITUDE_TOLERANCE, (attitude, truth)


@pytest.mark.parametrize("message", ["SCALED_PRESSURE", "SCALED_PRESSURE2"])
def test_pressure_is_sane(vehicle: BlueOS, message: str) -> None:
    pressure = vehicle.mavlink.message(message)["press_abs"]
    assert 900 < pressure < 1200, pressure
