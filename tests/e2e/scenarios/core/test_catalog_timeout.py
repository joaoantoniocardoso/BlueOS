import time
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from blueos.core import BlueOS, count_lines_in_core, server_in_core
from blueos.http import request
from targets.target import Target

SILENT_PORT = 9199
CALLS = 3
CLIENT_TIMEOUT = 200
ANSWER_LIMIT = 150

# Accepts connections, logs one line per connection and never answers
SILENT_SERVER = f"""
import socket, threading
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", {SILENT_PORT}))
server.listen()
clients = []
while True:
    client, _ = server.accept()
    clients.append(client)
    with open("/tmp/e2e-silent/connections", "a") as log:
        log.write("x\\n")
"""


@pytest.fixture(name="api", scope="module")
def api_fixture(target: Target, blueos: BlueOS) -> Iterator[str]:
    with server_in_core(target, "silent", SILENT_SERVER, SILENT_PORT):
        api = f"{blueos.base_url}/kraken/v2.0/manifest"
        source = {"name": "e2e-silent", "url": f"http://127.0.0.1:{SILENT_PORT}/manifest.json", "enabled": True}
        identifier: str = request("POST", f"{api}/?validate_url=false", source)["identifier"]
        yield api

        request("DELETE", f"{api}/{identifier}")


def consolidated(api: str) -> float:
    start = time.monotonic()
    with urllib.request.urlopen(f"{api}/consolidated", timeout=CLIENT_TIMEOUT) as response:
        response.read()
    return time.monotonic() - start


def test_silent_catalog_host_is_cut_off_and_downloaded_once(api: str, target: Target) -> None:
    # The readiness check of server_in_core connects once
    before = count_lines_in_core(target, "/tmp/e2e-silent/connections")
    with ThreadPoolExecutor(CALLS) as pool:
        elapsed = list(pool.map(lambda _: consolidated(api), range(CALLS)))

    downloads = count_lines_in_core(target, "/tmp/e2e-silent/connections") - before
    assert max(elapsed) < ANSWER_LIMIT, f"calls took {elapsed} s"
    assert downloads == 1, f"{downloads} downloads for {CALLS} calls"
