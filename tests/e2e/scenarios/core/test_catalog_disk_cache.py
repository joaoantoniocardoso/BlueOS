import base64
import time
import urllib.request
from collections.abc import Iterator

import pytest
from blueos.core import BlueOS
from blueos.http import request
from targets.target import Target
from utils.retry import wait_until

SLOW_PORT = 9198
DOWNLOAD_SECONDS = 45
FRONTEND_LIMIT = 25

# Serves a valid catalog in DOWNLOAD_SECONDS, one chunk per second, and logs one line per request
SLOW_SERVER = f"""
import http.server, json, time
PREFIX = json.dumps([{{"identifier": "slow", "name": "slow", "website": "https://example.com",
                      "docker": "example/slow", "description": "@"}}]).split("@")
CHUNKS = {DOWNLOAD_SECONDS}
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with open("/tmp/e2e-slow/requests", "a") as log:
            log.write("x\\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("ETag", 'W/"e2e"')
        self.send_header("Content-Length", str(len(PREFIX[0]) + CHUNKS + len(PREFIX[1])))
        self.end_headers()
        self.wfile.write(PREFIX[0].encode())
        for _ in range(CHUNKS):
            self.wfile.write(b"x")
            self.wfile.flush()
            time.sleep(1)
        self.wfile.write(PREFIX[1].encode())
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", {SLOW_PORT}), Handler).serve_forever()
"""


@pytest.fixture(name="source_url", scope="module")
def source_url_fixture(target: Target, blueos: BlueOS) -> Iterator[str]:
    encoded = base64.b64encode(SLOW_SERVER.encode()).decode()
    target.shell(
        "sudo docker exec blueos-core mkdir -p /tmp/e2e-slow && "
        f"echo {encoded} | base64 -d | sudo docker exec -i blueos-core sh -c 'cat > /tmp/e2e-slow/slow_server.py'"
    )
    target.shell(
        "sudo docker exec -d blueos-core sh -c 'cd /tmp/e2e-slow && exec /usr/blueos/venv/bin/python slow_server.py'"
    )
    listening = f"import socket; socket.create_connection(('127.0.0.1', {SLOW_PORT}))"
    wait_until(
        lambda: target.shell(f'sudo docker exec blueos-core /usr/blueos/venv/bin/python -c "{listening}"'),
        30,
        interval=1,
        errors=(RuntimeError,),
        description="slow catalog server",
    )
    api = f"{blueos.base_url}/kraken/v2.0/manifest"
    source = {"name": "e2e-slow", "url": f"http://127.0.0.1:{SLOW_PORT}/manifest.json", "enabled": True}
    identifier: str = request("POST", f"{api}/?validate_url=false", source)["identifier"]
    yield f"{api}/{identifier}/details"

    request("DELETE", f"{api}/{identifier}")
    target.shell("sudo docker exec blueos-core sh -c 'pkill -f \"[s]low_server.py\" || true'")


def timed_get(url: str) -> float:
    start = time.monotonic()
    with urllib.request.urlopen(url, timeout=200) as response:
        response.read()
    return time.monotonic() - start


def downloads(target: Target) -> int:
    return len(target.shell("sudo docker exec blueos-core cat /tmp/e2e-slow/requests").split())


def refresh_requested(target: Target) -> None:
    assert downloads(target) >= 2


def refresh_error_reported(source_url: str) -> None:
    assert request("GET", source_url)["error"]


def test_catalog_after_kraken_restart_comes_from_disk(source_url: str, target: Target) -> None:
    list_url = source_url.rsplit("/", 2)[0] + "/?data=false"
    wait_until(lambda: request("GET", list_url), 120, errors=(OSError, RuntimeError), description="kraken")

    first = timed_get(source_url)
    assert first > DOWNLOAD_SECONDS / 2, f"first call took {first} s, the slow server did not slow it"

    # SIGTERM ends kraken cleanly, and run-service restarts a service only when it fails
    target.shell("sudo docker exec blueos-core pkill -9 -f 'python.*services/kraken/main.py'")
    time.sleep(10)
    wait_until(lambda: request("GET", list_url), 120, errors=(OSError, RuntimeError), description="kraken restart")
    after_restart = timed_get(source_url)

    assert after_restart < FRONTEND_LIMIT, f"first call after restart took {after_restart} s"
    wait_until(lambda: refresh_requested(target), 150, errors=(AssertionError,), description="background refresh")

    # The refresh is running now. Killing the server fails it, and the source then shows the copy and the reason.
    target.shell("sudo docker exec blueos-core sh -c 'pkill -f \"[s]low_server.py\" || true'")
    wait_until(
        lambda: refresh_error_reported(source_url),
        60,
        interval=1,
        errors=(AssertionError,),
        description="refresh error on the source",
    )
    answer = request("GET", source_url)
    assert answer["data"], "the failed refresh dropped the data"
    assert "ago" in answer["error"], answer["error"]
