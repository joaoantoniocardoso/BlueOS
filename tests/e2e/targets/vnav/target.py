import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import tty
from collections.abc import Iterator
from pathlib import Path

from blueos.core import BlueOS
from features.vehicle import SerialPeer, VirtualNavigator
from images import BOOTSTRAP, CORE, CORE_PLATFORM
from targets.sil import docker
from targets.target import Target
from targets.vnav.sitl import Sitl
from utils.retry import wait_until

E2E_DIR = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
BUILD_DIR = E2E_DIR / ".cache" / "vnav"
STATE_DIR = "/var/lib/vnav"
PCA9685_CLOCK_MHZ = 24.576
# The GPIO registers of the BCM2711 as the firmware maps them: the file bound to /dev/mem is as long as this address
GPIO_BASE = 0xFE200000
GPFSEL0, GPSET0, GPCLR0, GPLEV0 = 0x00, 0x1C, 0x28, 0x34
logger = logging.getLogger(__name__)


class PtyPeer:
    """The master side of a pseudo terminal, its slave is the serial port of the firmware"""

    def __init__(self) -> None:
        self.master, self.slave = os.openpty()
        os.set_blocking(self.master, False)
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)

    def write(self, data: bytes) -> None:
        with contextlib.suppress(BlockingIOError):
            os.write(self.master, data)

    def close(self) -> None:
        os.close(self.master)
        os.close(self.slave)


class VnavVirtualNavigator:
    def __init__(self, target: "VnavTarget") -> None:
        self.target = target

    def truth(self) -> dict[str, float]:
        return self.target.sitl.truth()

    def pwm_us(self, channel: int) -> int:
        registers = [0x06 + 4 * channel + offset for offset in range(4)] + [0xFE]
        reads = "; ".join(f"i2cget -y 4 0x40 {register}" for register in registers)
        values = self.target.shell(f"sudo sh -c '{reads}'").split()
        on_low, on_high, off_low, off_high, prescale = (int(value, 16) for value in values)
        return round((((off_high << 8) | off_low) - ((on_high << 8) | on_low)) * (prescale + 1) / PCA9685_CLOCK_MHZ)

    @staticmethod
    def gpio_register(offset: int, value: int | None = None) -> int:
        """Reads a GPIO register from the file the firmware maps as /dev/mem, writes it when there is a value"""
        with open(f"{STATE_DIR}/mem", "r+b", buffering=0) as memory:
            if value is not None:
                os.pwrite(memory.fileno(), value.to_bytes(4, "little"), GPIO_BASE + offset)
            return int.from_bytes(os.pread(memory.fileno(), 4, GPIO_BASE + offset), "little")

    def set_gpio_input(self, pin: int, level: bool) -> None:
        levels = self.gpio_register(GPLEV0)
        self.gpio_register(GPLEV0, levels | 1 << pin if level else levels & ~(1 << pin))

    def gpio_output(self, pin: int) -> dict[str, bool]:
        mode = self.gpio_register(GPFSEL0 + 4 * (pin // 10)) >> (pin % 10 * 3) & 0b111
        return {
            "output": mode == 1,
            "set": bool(self.gpio_register(GPSET0) & 1 << pin),
            "clear": bool(self.gpio_register(GPCLR0) & 1 << pin),
        }

    @contextlib.contextmanager
    def serial_peer(self) -> Iterator[SerialPeer]:
        peer = PtyPeer()
        try:
            yield peer
        finally:
            peer.close()

    def platform(self) -> str:
        # ardupilot_manager looks at the userland of the core, not at the kernel
        return "navigator" if CORE_PLATFORM == "linux/arm/v7" else "navigator64"

    def check_bus_ioctls(self, bits: int) -> list[str]:
        binary = BUILD_DIR / ("bench" if bits == 64 else f"bench{bits}")
        if not binary.exists():
            raise NotImplementedError(f"{binary.name} was not built, no {bits}-bit compiler on this host")
        return self.target.shell(f"sudo {binary} check").splitlines()

    def round_trip_us(self) -> dict[str, dict[str, float]]:
        result = {}
        for line in self.target.shell(f"sudo {BUILD_DIR}/bench cuse 3000").splitlines():
            if match := re.search(r"^cuse (.*?)\s+n=.* p50=([\d.]+) p99=([\d.]+)", line):
                result[match[1].strip()] = {"p50": float(match[2]), "p99": float(match[3])}
        return result

    def copy_firmware_logs(self, destination: Path) -> list[Path]:
        self.target.shell(
            f"sudo docker cp blueos-core:/root/.config/ardupilot-manager/firmware/logs {destination}"
            f" && sudo chown -R {os.getuid()} {destination}"
        )
        return sorted(destination.rglob("*.BIN"), key=lambda path: path.stat().st_mtime)


class VnavTarget(Target):
    """BlueOS in docker on this arm64 host, which looks like a Pi 4 with a Navigator whose chips are in the SITL"""

    name = "vnav"
    required_tools = ("docker", "sudo", "i2cget")

    def __init__(self) -> None:
        super().__init__()
        if missing := [tool for tool in self.required_tools if not shutil.which(tool)]:
            raise RuntimeError(f"the vnav target needs {', '.join(missing)} installed")
        if not (BUILD_DIR / "ardusub").exists():
            raise RuntimeError("the vnav target needs targets/vnav/build.sh to run first")
        (E2E_DIR / ".run").mkdir(exist_ok=True)
        self.run_dir = Path(tempfile.mkdtemp(prefix="", dir=E2E_DIR / ".run"))
        self.sitl = Sitl(BUILD_DIR / "ardusub", BUILD_DIR / "sub.parm", self.run_dir, os.environ.get("SITL_VNAV_CHIPS"))
        self.features = {VirtualNavigator: VnavVirtualNavigator(self)}

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1"

    def up(self) -> None:
        logger.debug("starting sitl")
        self.sitl.start()
        self.shell(f"sudo {HERE}/setup.sh {BUILD_DIR} {self.run_dir}")
        self.log_chips()
        for image, platform in ((CORE, CORE_PLATFORM), (BOOTSTRAP, "")):
            # CI loads the core image it built, which no registry has
            if subprocess.run(
                ["sudo", "docker", "image", "inspect", image], capture_output=True, check=False
            ).returncode:
                wait_until(
                    lambda image=image, platform=platform: self.shell(  # type: ignore[misc]
                        f"sudo docker pull -q {f'--platform {platform}' if platform else ''} {image}"
                    ),
                    600,
                    errors=(RuntimeError,),
                    description=f"docker pull {image}",
                )
        logger.debug("starting bootstrap")
        self.shell("sudo mkdir -p /root/.config/blueos/bootstrap /var/logs/blueos")
        self.shell(f"sudo install {self.startup_json()} /root/.config/blueos/bootstrap/startup.json")
        self.shell(
            "sudo docker run -d -t --restart unless-stopped --name blueos-bootstrap --net=host "
            "-v /root/.config/blueos/bootstrap:/root/.config/bootstrap "
            "-v /var/run/docker.sock:/var/run/docker.sock -v /var/logs/blueos:/var/logs/blueos "
            f"-e BLUEOS_CONFIG_PATH=/root/.config/blueos {BOOTSTRAP}"
        )
        BlueOS(self.base_url).wait_ready()

    def log_chips(self) -> None:
        """Reads the first register of the chips BlueOS looks for, the same way it does"""
        for bus, address in ((1, 0x48), (1, 0x76), (4, 0x40), (1, 0x0C), (1, 0x1E)):
            try:
                value = self.shell(f"sudo i2cget -y {bus} {address:#x} 0").strip()
            except RuntimeError as error:
                value = str(error)
            logger.debug("i2c-%d %#x register 0: %s", bus, address, value)

    def startup_json(self) -> Path:
        path = docker.startup_json(self.run_dir)
        config = json.loads(path.read_text())
        # The core reads the Pi model and the SoC address range from these
        config["core"]["binds"][f"{STATE_DIR}/cpuinfo"] = {"bind": "/proc/cpuinfo", "mode": "ro"}
        config["core"]["binds"]["/run/vnav-dt"] = {"bind": "/run/vnav-dt", "mode": "ro"}
        path.write_text(json.dumps(config, indent=4))
        return path

    def down(self) -> None:
        logger.debug("stopping blueos")
        self.collect_logs()
        self.shell("sudo docker rm -f blueos-bootstrap blueos-core || true")
        self.shell(f"sudo {HERE}/teardown.sh")
        self.sitl.stop()

    def collect_logs(self) -> None:
        logs = self.run_dir / "logs"
        logs.mkdir()
        commands = {
            "docker-ps.txt": "sudo docker ps -a",
            "bootstrap.log": "sudo docker logs blueos-bootstrap 2>&1",
            "core.log": "sudo docker logs blueos-core 2>&1",
            "ps.txt": "ps aux",
            "dmesg.txt": "sudo dmesg | tail -300",
            "tmux.txt": "sudo docker exec blueos-core bash -c "
            """'for s in $(tmux ls -F "#S"); do echo "== $s"; tmux capture-pane -p -S - -t "$s"; done'""",
        }
        for name, command in commands.items():
            result = subprocess.run(command, shell=True, capture_output=True, text=True, check=False)
            (logs / name).write_text(result.stdout + result.stderr)
        try:
            VnavVirtualNavigator(self).copy_firmware_logs(self.run_dir / "firmware-logs")
        except RuntimeError as error:
            logger.warning("no firmware logs: %s", error)

    def shell(self, command: str) -> str:
        result = subprocess.run(command, shell=True, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"'{command}' failed ({result.returncode}): {result.stdout}{result.stderr}")
        return result.stdout

    def reboot(self) -> None:
        raise NotImplementedError("the vnav target runs on the host, it does not reboot it")
