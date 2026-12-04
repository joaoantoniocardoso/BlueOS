import base64
import json
from collections.abc import Callable

import pytest
from blueos.core import BlueOS
from blueos.http import request
from targets.target import Target
from utils.retry import wait_until

MANIFEST_PORT = 9199
DIRECTORY = "/tmp/e2e-refresh"


def manifest(identifier: str) -> list[dict[str, object]]:
    return [
        {
            "identifier": identifier,
            "name": identifier,
            "website": "http://example.com",
            "docker": "localhost/e2e-refresh",
            "description": "Extension that the catalog host adds or replaces",
            "versions": {},
        }
    ]


@pytest.fixture(name="host", scope="module")
def host_fixture(target: Target) -> Callable[[str, str], None]:
    """Serves the catalog files that the tests write, from inside the VM, so that a test can change what the host says"""
    target.shell(
        f"sudo docker exec blueos-core mkdir -p {DIRECTORY} && sudo docker exec -d blueos-core sh -c "
        f"'cd {DIRECTORY} && exec /usr/blueos/venv/bin/python -m http.server {MANIFEST_PORT} --bind 127.0.0.1'"
    )

    def write(name: str, content: str) -> None:
        encoded = base64.b64encode(content.encode()).decode()
        target.shell(
            f"echo {encoded} | base64 -d | sudo docker exec -i blueos-core sh -c 'cat > {DIRECTORY}/{name}.json'"
        )

    return write


@pytest.fixture(name="api")
def api_fixture(blueos: BlueOS) -> str:
    return f"{blueos.base_url}/kraken/v2.0/manifest"


def add_source(api: str, host: Callable[[str, str], None], name: str) -> None:
    host(name, json.dumps(manifest(f"e2e.{name}.old")))
    source = {"name": f"e2e-{name}", "url": f"http://127.0.0.1:{MANIFEST_PORT}/{name}.json", "enabled": True}
    wait_until(lambda: request("POST", f"{api}/", source), 60, description="manifest source added")


def identifiers(api: str) -> set[str]:
    return {entry["identifier"] for entry in request("GET", f"{api}/consolidated?readme=false")}


def test_refresh_shows_the_catalog_that_the_host_changed(api: str, host: Callable[[str, str], None]) -> None:
    add_source(api, host, "changed")
    assert "e2e.changed.old" in identifiers(api)

    host("changed", json.dumps(manifest("e2e.changed.new")))
    assert "e2e.changed.new" not in identifiers(api)  # the cache answers until a refresh

    request("POST", f"{api}/refresh")
    assert "e2e.changed.new" in identifiers(api)


def test_failed_refresh_keeps_the_old_catalog(api: str, host: Callable[[str, str], None]) -> None:
    add_source(api, host, "broken")
    assert "e2e.broken.old" in identifiers(api)

    host("broken", "this is not json")
    with pytest.raises(RuntimeError, match=r"failed \(502\).*broken\.json"):
        request("POST", f"{api}/refresh")
    assert "e2e.broken.old" in identifiers(api)
