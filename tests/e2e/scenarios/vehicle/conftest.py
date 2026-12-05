import os
import time
from collections.abc import Iterator

import pytest
from blueos.core import BlueOS
from features.vehicle import VirtualNavigator
from scenarios.conftest import feature_or_skip
from targets.target import Target
from utils.retry import wait_until

# ardupilot_manager can miss the first start of the firmware while BlueOS is still starting, a restart fixes it
RESTART_AFTER = 240
FIRMWARE_TIMEOUT = 480


@pytest.fixture(name="simulator", scope="session")
def simulator_fixture(target: Target) -> VirtualNavigator:
    return feature_or_skip(target, VirtualNavigator)


@pytest.fixture(name="vehicle", scope="session")
def vehicle_fixture(simulator: VirtualNavigator, blueos: BlueOS) -> BlueOS:
    """BlueOS with the firmware running and its sensors delivering data"""
    del simulator
    restarted = False
    # Boards with newer chips need a newer firmware than the stable one BlueOS installs
    if url := os.environ.get("E2E_FIRMWARE_URL"):
        blueos.ardupilot.install_firmware_from_url(url)
        blueos.ardupilot.restart()

    def firmware_running() -> None:
        nonlocal restarted
        try:
            blueos.mavlink.message("SYS_STATUS")
        except (OSError, RuntimeError):
            if not restarted and time.monotonic() - started > RESTART_AFTER:
                blueos.ardupilot.restart()
                restarted = True
            raise

    started = time.monotonic()
    wait_until(firmware_running, FIRMWARE_TIMEOUT, errors=(OSError, RuntimeError), description="the firmware")
    # The simulated water is 1.024 kg/l, ArduSub assumes 1.0 for the depth
    blueos.mavlink.set_param("BARO_SPEC_GRAV", 1.024)
    return blueos


@pytest.fixture(name="armed")
def armed_fixture(vehicle: BlueOS) -> Iterator[None]:
    def is_armed() -> None:
        # Arming needs the pilot input to have started, and the vehicle disarms when it stops
        vehicle.mavlink.hold(1)
        vehicle.mavlink.arm()
        assert vehicle.mavlink.armed(), vehicle.mavlink.message("STATUSTEXT")

    wait_until(is_armed, 60, interval=2, errors=(AssertionError,), description="the vehicle arming")
    try:
        yield
    finally:
        vehicle.mavlink.disarm()
