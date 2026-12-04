import base64
import contextlib
import time
from collections.abc import Iterator
from typing import Any, TypedDict

from blueos.cable_guy import CableGuy
from blueos.helper import Helper
from blueos.http import request
from blueos.wifi import Wifi
from targets.target import Target
from utils.retry import wait_until


# Mirrors core/services/versionchooser/utils/chooser.py
class LocalVersion(TypedDict):
    repository: str
    tag: str
    last_modified: str
    sha: str
    parent_sha: str | None


# Mirrors TagMetadata in core/services/versionchooser/utils/dockerhub.py
class RemoteVersion(TypedDict):
    repository: str
    image: str
    tag: str
    last_modified: str
    sha: str | None
    digest: str


class AvailableVersions(TypedDict):
    local: list[LocalVersion]
    remote: list[RemoteVersion]
    error: str | None


class BlueOS:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.cable_guy = CableGuy(base_url)
        self.helper = Helper(base_url)
        self.wifi = Wifi(base_url)

    def wait_ready(self, timeout: float = 600) -> None:
        wait_until(self.version, timeout, errors=(OSError, RuntimeError), description=f"BlueOS at {self.base_url}")

    def version(self) -> dict[str, str]:
        version: dict[str, str] = request("GET", f"{self.base_url}/version-chooser/v1.0/version/current")
        return version

    def available_versions(self, repository: str) -> AvailableVersions:
        versions: AvailableVersions = request(
            "GET", f"{self.base_url}/version-chooser/v1.0/version/available/{repository}"
        )
        return versions

    def restart(self) -> None:
        """Restarts the core like the UI does, returns once it is back"""
        # version-chooser kills the core it runs in, so the answer may never arrive
        with contextlib.suppress(OSError):
            request("POST", f"{self.base_url}/version-chooser/v1.0/version/restart")

        def stopped() -> None:
            with contextlib.suppress(OSError, RuntimeError):
                self.version()
                raise AssertionError("BlueOS is still running")

        wait_until(stopped, 60, interval=0.5, errors=(AssertionError,), description="BlueOS stopping")
        self.wait_ready()

    def containers(self) -> list[dict[str, Any]]:
        containers: list[dict[str, Any]] = request("GET", f"{self.base_url}/kraken/v1.0/list_containers")
        return containers


@contextlib.contextmanager
def server_in_core(target: Target, name: str, source: str, port: int) -> Iterator[None]:
    """Runs the python script `source` inside blueos-core as /tmp/e2e-<name>/server.py and stops it on exit"""
    folder = f"/tmp/e2e-{name}"
    encoded = base64.b64encode(source.encode()).decode()
    target.shell(
        f"sudo docker exec blueos-core mkdir -p {folder} && "
        f"echo {encoded} | base64 -d | sudo docker exec -i blueos-core sh -c 'cat > {folder}/server.py'"
    )
    target.shell(f"sudo docker exec -d blueos-core /usr/blueos/venv/bin/python {folder}/server.py")
    try:
        listening = f"import socket; socket.create_connection(('127.0.0.1', {port}))"
        wait_until(
            lambda: target.shell(f'sudo docker exec blueos-core /usr/blueos/venv/bin/python -c "{listening}"'),
            30,
            interval=1,
            errors=(RuntimeError,),
            description=f"{name} server",
        )
        yield
    finally:
        stop_server_in_core(target, name)


def stop_server_in_core(target: Target, name: str) -> None:
    target.shell(f"sudo docker exec blueos-core sh -c 'pkill -f \"[e]2e-{name}/server.py\" || true'")


def count_lines_in_core(target: Target, path: str) -> int:
    return len(target.shell(f"sudo docker exec blueos-core cat {path}").splitlines())


def count_matching_lines_in_core(target: Target, path_glob: str, text: str) -> int:
    """Counts the lines of the files that match `path_glob` inside blueos-core which contain `text`"""
    output = target.shell(f"sudo docker exec blueos-core sh -c 'cat {path_glob} | grep -c \"{text}\" || true'")
    return int(output.strip())


def restart_kraken(target: Target, blueos: BlueOS) -> None:
    # SIGTERM ends kraken cleanly, and run-service restarts a service only when it fails
    target.shell("sudo docker exec blueos-core pkill -9 -f 'python.*services/kraken/main.py'")
    time.sleep(10)
    list_url = f"{blueos.base_url}/kraken/v2.0/manifest/?data=false"
    wait_until(lambda: request("GET", list_url), 120, errors=(OSError, RuntimeError), description="kraken restart")
