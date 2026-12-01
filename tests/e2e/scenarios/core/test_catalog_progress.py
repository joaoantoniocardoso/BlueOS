import time
import urllib.request
from collections.abc import Iterator

import pytest
from blueos.core import (
    BlueOS,
    count_lines_in_core,
    count_matching_lines_in_core,
    server_in_core,
)
from blueos.http import request
from targets.target import Target
from utils.retry import wait_until

SLOW_PORT = 9197
DOWNLOAD_SECONDS = 45
CLIENT_LIMIT = 5
DEFAULT_SOURCE = "bluerobotics-production"
KRAKEN_LOGS = "/var/logs/blueos/services/kraken/logfile_*.log"
CLIENT_LEFT = "client of the consolidated catalog left"

# Serves a valid catalog of about 100 KB per second for DOWNLOAD_SECONDS, and logs one line per request
SLOW_SERVER = f"""
import http.server, json, time
PREFIX = json.dumps([{{"identifier": "slow", "name": "slow", "website": "https://example.com",
                      "docker": "example/slow", "description": "@"}}]).split("@")
CHUNKS = {DOWNLOAD_SECONDS * 10}
CHUNK = b"x" * 10000
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with open("/tmp/e2e-progress/requests", "a") as log:
            log.write("x\\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(PREFIX[0]) + CHUNKS * len(CHUNK) + len(PREFIX[1])))
        self.end_headers()
        self.wfile.write(PREFIX[0].encode())
        for _ in range(CHUNKS):
            self.wfile.write(CHUNK)
            self.wfile.flush()
            time.sleep(0.1)
        self.wfile.write(PREFIX[1].encode())
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", {SLOW_PORT}), Handler).serve_forever()
"""
SOURCE_URL = f"http://127.0.0.1:{SLOW_PORT}/manifest.json"


@pytest.fixture(name="api", scope="module")
def api_fixture(target: Target, blueos: BlueOS) -> Iterator[str]:
    api = f"{blueos.base_url}/kraken/v2.0/manifest"
    wait_until(lambda: request("GET", f"{api}/?data=false"), 120, errors=(OSError, RuntimeError), description="kraken")
    # The default source would add its own download to the route and to the consolidated list
    request("POST", f"{api}/{DEFAULT_SOURCE}/disable")
    try:
        with server_in_core(target, "progress", SLOW_SERVER, SLOW_PORT):
            source = {"name": "e2e-progress", "url": SOURCE_URL, "enabled": True}
            identifier: str = request("POST", f"{api}/?validate_url=false", source)["identifier"]
            try:
                yield api
            finally:
                request("DELETE", f"{api}/{identifier}")
    finally:
        request("POST", f"{api}/{DEFAULT_SOURCE}/enable")


def received_bytes(api: str) -> int:
    running = [item for item in request("GET", f"{api}/downloads") if item["url"] == SOURCE_URL]
    assert running, "no download runs for the slow source"
    received: int = running[0]["received_bytes"]
    return received


def test_slow_catalog_reports_progress_and_is_downloaded_once(api: str, target: Target) -> None:
    left_before = count_matching_lines_in_core(target, KRAKEN_LOGS, CLIENT_LEFT)
    start = time.monotonic()
    with pytest.raises(OSError):
        with urllib.request.urlopen(f"{api}/consolidated", timeout=CLIENT_LIMIT) as response:
            response.read()
    assert time.monotonic() - start < DOWNLOAD_SECONDS / 2, "the first call answered before the client limit"

    first = received_bytes(api)
    assert first > 0, "the download shows no bytes after the client limit"
    time.sleep(3)
    assert received_bytes(api) > first, "the received bytes did not grow"

    # A second call while the download runs must join it, not start a second one.
    with urllib.request.urlopen(f"{api}/consolidated", timeout=DOWNLOAD_SECONDS * 3) as response:
        answer = response.read()
    assert b'"slow"' in answer, answer[:200]
    requests_seen = count_lines_in_core(target, "/tmp/e2e-progress/requests")
    assert requests_seen == 1, f"{requests_seen} requests for two calls"
    assert request("GET", f"{api}/downloads") == []

    # The first client gave up through nginx, so kraken must have skipped the answer for it. Its handler logs that
    # when the download ends, at the same time as the answer of the second call.
    wait_until(
        lambda: _client_left_once(target, left_before),
        30,
        interval=1,
        errors=(AssertionError,),
        description="kraken log line of the client that left",
    )


def _client_left_once(target: Target, left_before: int) -> None:
    left = count_matching_lines_in_core(target, KRAKEN_LOGS, CLIENT_LEFT) - left_before
    assert left == 1, f"{left} answers skipped for one client that left"
