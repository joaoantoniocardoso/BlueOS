import json
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest
from blueos.core import BlueOS
from blueos.http import request as blueos_request
from targets.target import Target
from utils.retry import wait_until

# Nothing listens on this port: the registry is offline. The image is only local.
IMAGE = "localhost:5000/e2e-moving"
TAG = "latest"
OLD_PERMISSIONS = '{"Env": ["E2E_VERSION=old"]}'
NEW_PERMISSIONS = '{"Env": ["E2E_VERSION=new"]}'


@pytest.fixture(name="local_image", scope="module")
def local_image_fixture(target: Target, blueos: BlueOS) -> Iterator[str]:
    target.shell(
        "echo old > /tmp/e2e-moving.txt && tar -cf /tmp/e2e-moving.tar -C /tmp e2e-moving.txt "
        f"&& sudo docker import /tmp/e2e-moving.tar {IMAGE}:{TAG}"
    )
    wait_until(
        lambda: blueos_request("GET", f"{blueos.base_url}/kraken/v2.0/extension/"),
        120,
        errors=(RuntimeError,),
        description="kraken",
    )
    yield IMAGE
    target.shell(f"sudo docker rm -f $(sudo docker ps -aq --filter ancestor={IMAGE}:{TAG}); true")
    target.shell(f"sudo docker rmi -f {IMAGE}:{TAG}; true")


def install_stream(blueos: BlueOS, identifier: str, permissions: str, pull: str) -> str:
    body = {"identifier": identifier, "name": "e2e", "docker": IMAGE, "tag": TAG, "enabled": False,
            "permissions": permissions, "pull": pull}  # fmt: skip
    request = urllib.request.Request(
        f"{blueos.base_url}/kraken/v2.0/extension/",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return b"".join(response).decode()
    except urllib.error.HTTPError as error:
        return error.read().decode()


def installed_permissions(blueos: BlueOS, identifier: str) -> list[str]:
    extensions = blueos_request("GET", f"{blueos.base_url}/kraken/v2.0/extension/")
    return [extension["permissions"] for extension in extensions if extension["identifier"] == identifier]


def test_pull_always_with_the_registry_offline_reports_the_failure(blueos: BlueOS, local_image: str) -> None:
    identifier = "e2e.moving-always"
    answer = install_stream(blueos, identifier, OLD_PERMISSIONS, "always")
    assert "Failed to pull extension" in answer, answer[-500:]
    assert installed_permissions(blueos, identifier) == [], "the failed install left a settings entry"


def test_pull_never_applies_a_permission_edit_with_the_registry_offline(blueos: BlueOS, local_image: str) -> None:
    identifier = "e2e.moving-never"
    first = install_stream(blueos, identifier, OLD_PERMISSIONS, "never")
    assert "Failed to pull extension" not in first, first[-500:]
    edit = install_stream(blueos, identifier, NEW_PERMISSIONS, "never")
    assert "Failed to pull extension" not in edit, edit[-500:]
    assert installed_permissions(blueos, identifier) == [NEW_PERMISSIONS]
