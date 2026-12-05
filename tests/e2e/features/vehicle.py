from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol


class SerialPeer(Protocol):
    """The other end of a serial port the firmware uses"""

    path: str
    """Where the firmware opens the port"""

    def write(self, data: bytes) -> None:
        """Sends bytes to the firmware, drops them when its input buffer is full"""


class VirtualNavigator(Protocol):
    """A Navigator whose sensors and motors are simulated, so tests know what the vehicle really did"""

    def truth(self) -> dict[str, float]:
        """The simulator's own state: roll, pitch, yaw (rad), lat, lon (deg), alt (m above sea level), rel_alt (m above home), pressure (the simulator's own baro, only its changes mean something)"""

    def pwm_us(self, channel: int) -> int:
        """The pulse width the PCA9685 gives to channel (0 is SERVO1)"""

    def platform(self) -> str:
        """The platform ardupilot_manager must report for this Navigator: "navigator" (32-bit userland) or "navigator64"""

    def check_bus_ioctls(self, bits: int) -> list[str]:
        """Runs one call of each I2C and SPI ioctl as a client of this many bits and returns its PASS and FAIL lines"""

    def round_trip_us(self) -> dict[str, dict[str, float]]:
        """The time of one I2C or SPI transfer from a process to the simulated chip, as p50 and p99 per device"""

    def copy_firmware_logs(self, destination: Path) -> list[Path]:
        """Copies the dataflash logs of the firmware, oldest first"""

    def set_gpio_input(self, pin: int, level: bool) -> None:
        """Drives a GPIO pin the firmware reads, like a sensor wired to it"""

    def gpio_output(self, pin: int) -> dict[str, bool]:
        """What the firmware did to a GPIO pin: "output" (mode), "set" and "clear" (it wrote the pin high or low at
        least once, the target keeps no order)"""

    def serial_peer(self) -> AbstractContextManager[SerialPeer]:
        """A serial port that works only for the duration of the context"""
