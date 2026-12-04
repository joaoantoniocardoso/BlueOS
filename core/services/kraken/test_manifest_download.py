# isort: skip_file
# pylint: disable=redefined-outer-name
import asyncio
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional

import aiohttp
import pytest
from aiohttp import web
from loguru import logger

_KRAKEN_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _KRAKEN_DIR)
# Root pytest also collects the other services, whose top-level `config` and
# `settings` modules would otherwise be the ones imported here.
_saved = {module_name: sys.modules.get(module_name) for module_name in ("config", "settings", "utils")}
for module_name in _saved:
    sys.modules.pop(module_name, None)

from manifest import manifest as manifest_module  # noqa: E402
from manifest.exceptions import ManifestBackendOffline, ManifestDataParseFailed  # noqa: E402
from manifest.manifest import MANIFEST_DOWNLOAD_TIMEOUT, ManifestManager  # noqa: E402
from manifest.models import ManifestSource, UpdateManifestSource  # noqa: E402
from settings import ManifestSettings  # noqa: E402

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

pytestmark = pytest.mark.asyncio

CATALOG: List[Dict[str, Any]] = []
CHUNK = 1000


def entry(identifier: str) -> Dict[str, Any]:
    return {
        "identifier": identifier,
        "name": identifier,
        "website": "https://example.com",
        "docker": f"example/{identifier}",
        "description": "test entry",
    }


class CatalogServer:
    def __init__(self) -> None:
        self.requests = 0
        self.release = asyncio.Event()
        self.mode = "answer"
        self.catalog: List[Dict[str, Any]] = CATALOG
        self.etag: Optional[str] = None
        self.if_none_match: List[Optional[str]] = []

    async def handle(self, _request: web.Request) -> web.StreamResponse:
        self.requests += 1
        self.if_none_match.append(_request.headers.get("If-None-Match"))
        if self.mode == "silent":
            await asyncio.sleep(3600)
        if self.mode == "cut_body":
            response = web.StreamResponse(headers={"Content-Type": "application/json", "Content-Length": "100"})
            await response.prepare(_request)
            await response.write(b"[")
            _request.transport.close()  # type: ignore[union-attr]
            return response
        if self.mode == "not_json":
            return web.Response(text="<html>captive portal</html>", content_type="text/html")
        if self.mode == "stall_body":
            response = web.StreamResponse(headers={"Content-Type": "application/json"})
            await response.prepare(_request)
            await response.write(b"[")
            await asyncio.sleep(3600)
        if self.mode == "progress_body":
            response = web.StreamResponse(headers={"Content-Type": "application/json"})
            await response.prepare(_request)
            await response.write(b"[" + b" " * CHUNK)
            await self.release.wait()
            self.release.clear()
            await response.write(b" " * CHUNK)
            await self.release.wait()
            await response.write(b"]")
            return response
        if self.mode == "slow_body":
            response = web.StreamResponse(headers={"Content-Type": "application/json"})
            await response.prepare(_request)
            for chunk in (b"[", b" ", b" ", b" ", b" ", b" ", b"]"):
                await response.write(chunk)
                await asyncio.sleep(0.1)
            return response
        await self.release.wait()
        headers = {"ETag": self.etag} if self.etag else {}
        if self.etag and _request.headers.get("If-None-Match") == self.etag:
            return web.Response(status=304, headers=headers)
        return web.Response(text=json.dumps(self.catalog), content_type="application/json", headers=headers)


@pytest.fixture
async def server() -> AsyncIterator[Any]:
    catalog = CatalogServer()
    app = web.Application()
    app.router.add_get("/manifest.json", catalog.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    catalog.url = f"http://127.0.0.1:{port}/manifest.json"  # type: ignore[attr-defined]
    yield catalog
    await runner.cleanup()


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ManifestManager:
    monkeypatch.setattr(ManifestManager._manager, "config_folder", tmp_path)
    monkeypatch.setattr(ManifestManager, "_memory", {}, raising=False)
    monkeypatch.setattr(ManifestManager, "_downloads", {})
    monkeypatch.setattr(ManifestManager, "_loads", {}, raising=False)
    monkeypatch.setattr(ManifestManager, "_source_errors", {}, raising=False)
    monkeypatch.setattr(ManifestManager, "_refresh_errors", {}, raising=False)
    monkeypatch.setattr(ManifestManager, "_generations", {}, raising=False)
    monkeypatch.setattr(ManifestManager._settings, "manifests", [])
    monkeypatch.setattr(
        manifest_module,
        "MANIFEST_DOWNLOAD_TIMEOUT",
        aiohttp.ClientTimeout(total=None, sock_connect=0.3, sock_read=0.3),
        raising=False,
    )
    return ManifestManager.__new__(ManifestManager)


async def test_silent_host_raises_offline_with_reason(server: Any, manager: ManifestManager) -> None:
    server.mode = "silent"
    with pytest.raises(ManifestBackendOffline, match="no data for 0.3 s"):
        await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=5)


async def test_stalled_body_raises_offline_not_parse_error(server: Any, manager: ManifestManager) -> None:
    server.mode = "stall_body"
    with pytest.raises(ManifestBackendOffline):
        await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=5)


async def test_parallel_cache_misses_make_one_request(server: Any, manager: ManifestManager) -> None:
    calls = [asyncio.create_task(manager._fetch_manifest_data(server.url)) for _ in range(5)]
    await asyncio.sleep(0.1)
    server.release.set()
    results = await asyncio.wait_for(asyncio.gather(*calls), timeout=5)
    assert results == [[]] * 5
    assert server.requests == 1


async def test_slow_but_progressing_download_is_not_cut(server: Any, manager: ManifestManager) -> None:
    server.mode = "slow_body"
    start = asyncio.get_running_loop().time()
    assert await manager._fetch_manifest_data(server.url) == []
    assert asyncio.get_running_loop().time() - start > 0.5


async def test_body_that_is_not_json_raises_parse_failed(server: Any, manager: ManifestManager) -> None:
    server.mode = "not_json"
    with pytest.raises(ManifestDataParseFailed):
        await manager._fetch_manifest_data(server.url)


async def test_overlapping_calls_share_one_timeout_error(server: Any, manager: ManifestManager) -> None:
    server.mode = "silent"
    calls = [asyncio.create_task(manager._fetch_manifest_data(server.url)) for _ in range(3)]
    results = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), timeout=5)
    assert [type(result) for result in results] == [ManifestBackendOffline] * 3
    assert server.requests == 1


async def test_timeout_releases_the_download_and_the_error_is_not_cached(server: Any, manager: ManifestManager) -> None:
    server.mode = "silent"
    with pytest.raises(ManifestBackendOffline):
        await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=5)
    await asyncio.sleep(0)
    assert server.url not in manager._downloads
    server.mode = "answer"
    server.release.set()
    assert await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=5) == []
    assert server.requests == 2


async def test_cancelled_caller_does_not_stop_the_download_for_the_others(
    server: Any, manager: ManifestManager
) -> None:
    first = asyncio.create_task(manager._fetch_manifest_data(server.url))
    second = asyncio.create_task(manager._fetch_manifest_data(server.url))
    await asyncio.sleep(0.1)
    first.cancel()
    await asyncio.sleep(0.1)
    server.release.set()
    assert await asyncio.wait_for(second, timeout=5) == []
    assert first.cancelled()
    assert server.requests == 1


async def test_production_limits_cut_only_idle_and_connect() -> None:
    assert MANIFEST_DOWNLOAD_TIMEOUT.total is None
    assert MANIFEST_DOWNLOAD_TIMEOUT.sock_connect and MANIFEST_DOWNLOAD_TIMEOUT.sock_read


async def test_body_cut_by_the_host_raises_offline(server: Any, manager: ManifestManager) -> None:
    server.mode = "cut_body"
    with pytest.raises(ManifestBackendOffline):
        await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=5)


@pytest.fixture
def warnings() -> Iterator[List[str]]:
    messages: List[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    yield messages
    logger.remove(sink_id)


def add_row(url: str, identifier: str = "row") -> Any:
    row = ManifestSettings(identifier=identifier, enabled=True, priority=99, factory=False, name="row", url=url)
    ManifestManager._settings.manifests.append(row)
    return row


async def warm_disk_copy(server: Any, manager: ManifestManager, source: bool = True) -> Path:
    """Download once so the disk copy exists, then forget the memory copy like a kraken restart does.
    A catalog is only stored for a URL that a source uses, so the source "warm" stays unless `source` is false."""
    server.release.set()
    server.etag = 'W/"v1"'
    server.catalog = [entry("old")]
    warm = add_row(server.url, "warm")
    await manager._fetch_manifest_data(server.url)
    if not source:
        ManifestManager._settings.manifests.remove(warm)
    files = list(Path(ManifestManager._manager.config_folder).glob("catalog-*.json"))
    assert len(files) == 1
    ManifestManager._memory.clear()  # type: ignore[attr-defined]
    server.release.clear()
    server.requests = 0
    server.if_none_match.clear()
    return files[0]


async def wait_for_refresh(manager: ManifestManager) -> None:
    await asyncio.wait_for(
        asyncio.gather(*[download.task for download in manager._downloads.values()], return_exceptions=True), timeout=5
    )


async def received_bytes(manager: ManifestManager, url: str, at_least: int) -> int:
    async def wait() -> int:
        while True:
            for download in manager.downloads():
                if download.url == url and download.received_bytes >= at_least:
                    return download.received_bytes
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(wait(), timeout=5)


async def test_downloads_list_shows_url_and_bytes_while_the_body_arrives(server: Any, manager: ManifestManager) -> None:
    server.mode = "progress_body"
    add_row(server.url)
    assert manager.downloads() == []

    caller = asyncio.create_task(manager._fetch_manifest_data(server.url))
    first = await received_bytes(manager, server.url, CHUNK)
    server.release.set()
    second = await received_bytes(manager, server.url, first + CHUNK)
    server.release.set()
    await asyncio.wait_for(caller, timeout=5)

    assert second >= 2 * CHUNK
    assert manager.downloads() == []


@pytest.mark.parametrize(("mode", "received"), [("silent", 0), ("stall_body", 1)])
async def test_downloads_list_shows_a_download_from_its_start_and_drops_it_after_a_failure(
    server: Any, manager: ManifestManager, mode: str, received: int
) -> None:
    server.mode = mode
    add_row(server.url)
    caller = asyncio.create_task(manager._fetch_manifest_data(server.url))
    await asyncio.sleep(0.1)
    assert server.requests == 1
    assert [(item.url, item.received_bytes) for item in manager.downloads()] == [(server.url, received)]

    with pytest.raises(ManifestBackendOffline):
        await asyncio.wait_for(caller, timeout=5)
    assert manager.downloads() == []


async def body_started(manager: ManifestManager, url: str) -> None:
    async def wait() -> None:
        while manager._downloads.get(url) is None or manager._downloads[url].stream is None:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout=5)


async def finish_progress_body(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    await asyncio.sleep(0.2)
    server.release.set()
    await wait_for_refresh(manager)


async def test_downloads_list_leaves_out_the_background_refresh_of_a_copy(
    server: Any, manager: ManifestManager
) -> None:
    await warm_disk_copy(server, manager)
    server.mode = "progress_body"
    await manager._fetch_manifest_data(server.url)
    await body_started(manager, server.url)

    assert manager.downloads() == []
    await finish_progress_body(server, manager)


async def test_downloads_list_shows_the_validation_of_a_url_that_has_a_copy(
    server: Any, manager: ManifestManager
) -> None:
    await warm_disk_copy(server, manager)
    server.mode = "progress_body"
    source = ManifestSource(name="validated", url=server.url, enabled=True)
    validation = asyncio.create_task(manager.add_source(source, validate_url=True))
    await body_started(manager, server.url)

    assert [item.url for item in manager.downloads()] == [server.url]
    await finish_progress_body(server, manager)
    await asyncio.wait_for(validation, timeout=5)


async def test_disk_copy_answers_cold_call_while_server_is_slow(server: Any, manager: ManifestManager) -> None:
    await warm_disk_copy(server, manager)
    server.etag = 'W/"v2"'
    server.catalog = [entry("new")]

    data = await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=1)
    assert [item.identifier for item in data] == ["old"]

    server.release.set()
    await wait_for_refresh(manager)
    data = await manager._fetch_manifest_data(server.url)
    assert [item.identifier for item in data] == ["new"]
    assert server.requests == 1


async def test_not_modified_uses_disk_copy_and_sends_etag(server: Any, manager: ManifestManager) -> None:
    path = await warm_disk_copy(server, manager)
    before = path.read_text()
    server.release.set()

    data = await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)
    assert [item.identifier for item in data] == ["old"]
    assert server.if_none_match == ['W/"v1"']
    assert path.read_text() == before

    assert [item.identifier for item in await manager._fetch_manifest_data(server.url)] == ["old"]
    await wait_for_refresh(manager)
    assert server.requests == 1


async def test_invalid_disk_copy_warns_and_downloads(
    server: Any, manager: ManifestManager, warnings: List[str]
) -> None:
    path = await warm_disk_copy(server, manager)
    path.write_text("not json")
    server.release.set()
    server.catalog = [entry("new")]

    data = await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=5)
    assert [item.identifier for item in data] == ["new"]
    assert server.if_none_match == [None]
    assert any(path.name in message for message in warnings)


async def test_failed_refresh_keeps_disk_copy_and_retries_after_a_delay(
    server: Any, manager: ManifestManager, warnings: List[str]
) -> None:
    await warm_disk_copy(server, manager)
    server.mode = "silent"

    for calls, requests in ((1, 1), (3, 1)):
        for _ in range(calls):
            data = await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=1)
            assert [item.identifier for item in data] == ["old"]
            await wait_for_refresh(manager)
        assert server.requests == requests

    ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)
    assert server.requests == 2
    assert sum("no data for 0.3 s" in message for message in warnings) == 2


async def test_parallel_cold_calls_with_disk_copy_make_one_request_and_one_read(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    await warm_disk_copy(server, manager)
    reads: List[str] = []
    original = ManifestManager._read_disk_copy

    def counting_read(url: str) -> Any:
        reads.append(url)
        return original(url)

    monkeypatch.setattr(ManifestManager, "_read_disk_copy", staticmethod(counting_read))
    results = await asyncio.wait_for(
        asyncio.gather(*[manager._fetch_manifest_data(server.url) for _ in range(5)]), timeout=1
    )
    assert all([item.identifier for item in data] == ["old"] for data in results)
    server.release.set()
    await wait_for_refresh(manager)
    assert server.requests == 1
    assert len(reads) == 1


async def test_every_refresh_cycle_sends_the_etag(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    await warm_disk_copy(server, manager)
    server.release.set()
    monkeypatch.setattr(manifest_module, "MANIFEST_CACHE_TTL", 0)

    for _ in range(2):
        await manager._fetch_manifest_data(server.url)
        await wait_for_refresh(manager)
    assert server.if_none_match == ['W/"v1"', 'W/"v1"']


async def test_failed_write_keeps_old_copy_and_leaves_no_temp_file(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
) -> None:
    path = await warm_disk_copy(server, manager)
    before = path.read_text()

    def failing_replace(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    error = ManifestManager._write_disk_copy(server.url, json.dumps({"etag": 'W/"v2"', "data": [entry("new")]}))

    assert error is not None and "disk full" in error
    assert path.read_text() == before
    assert not list(path.parent.glob("*.tmp"))
    assert any("disk full" in message for message in warnings)


async def test_download_survives_cancel_of_the_first_caller(server: Any, manager: ManifestManager) -> None:
    add_row(server.url)
    caller = asyncio.create_task(manager._fetch_manifest_data(server.url))
    await asyncio.sleep(0.1)
    assert server.requests == 1
    caller.cancel()
    server.release.set()
    await wait_for_refresh(manager)
    assert len(list(Path(ManifestManager._manager.config_folder).glob("catalog-*.json"))) == 1


async def test_validation_needs_a_live_host_even_with_a_copy(server: Any, manager: ManifestManager) -> None:
    await warm_disk_copy(server, manager)
    server.mode = "silent"
    source = ManifestSource(name="copy-only", url=server.url, enabled=True)

    with pytest.raises(ManifestBackendOffline):
        await asyncio.wait_for(manager.add_source(source, validate_url=True), timeout=5)


@pytest.mark.parametrize("page_call", [False, True])
async def test_validations_and_the_page_share_one_download_of_one_url(
    server: Any, manager: ManifestManager, page_call: bool
) -> None:
    if not page_call:
        await warm_disk_copy(server, manager, source=False)
    row = add_row(server.url) if page_call else None
    calls = [manager.add_source(ManifestSource(name=f"new{i}", url=server.url, enabled=True), True) for i in range(2)]
    if row:
        calls.append(manager._fetch_manifest_data(server.url))  # type: ignore[arg-type]
    tasks = [asyncio.create_task(call) for call in calls]
    await asyncio.sleep(0.2)
    server.release.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    assert server.requests == 1


async def test_validation_fails_when_the_running_refresh_fell_back_to_the_copy(
    server: Any, manager: ManifestManager
) -> None:
    await warm_disk_copy(server, manager)
    server.mode = "silent"
    assert [item.identifier for item in await manager._fetch_manifest_data(server.url)] == ["old"]
    assert manager._downloads  # the refresh runs and will fall back to the copy
    source = ManifestSource(name="copy-only", url=server.url, enabled=True)

    with pytest.raises(ManifestBackendOffline):
        await asyncio.wait_for(manager.add_source(source, validate_url=True), timeout=5)


async def test_validation_after_a_stale_refresh_sends_the_etag_that_refresh_stored(
    server: Any, manager: ManifestManager
) -> None:
    await warm_disk_copy(server, manager)
    await manager._load_disk_copy(server.url)
    ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    server.etag = 'W/"v2"'
    server.catalog = [entry("new")]
    page = asyncio.create_task(manager._fetch_manifest_data(server.url))
    await asyncio.sleep(0.05)
    source = ManifestSource(name="new-source", url=server.url, enabled=True)
    add = asyncio.create_task(manager.add_source(source, validate_url=True))
    await asyncio.sleep(0.2)
    server.release.set()
    await asyncio.wait_for(asyncio.gather(page, add), timeout=5)

    assert server.if_none_match == ['W/"v1"', 'W/"v2"']


async def test_shared_url_copy_goes_with_the_last_source_that_uses_it(server: Any, manager: ManifestManager) -> None:
    path = await warm_disk_copy(server, manager, source=False)
    first, second = add_row(server.url, "first"), add_row(server.url, "second")
    server.release.set()
    await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)

    await manager.remove_source(first.identifier)
    assert path.exists() and server.url in ManifestManager._memory  # type: ignore[attr-defined]
    await manager.remove_source(second.identifier)
    assert not path.exists() and server.url not in ManifestManager._memory  # type: ignore[attr-defined]


async def test_old_url_copy_goes_with_the_last_source_that_moves_away(server: Any, manager: ManifestManager) -> None:
    path = await warm_disk_copy(server, manager, source=False)
    first, second = add_row(server.url, "first"), add_row(server.url, "second")
    # The duplicate check refuses two sources with the same name and url, so the two rows need different names
    second.name = "second"
    server.release.set()
    await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)

    await manager.update_source(first.identifier, UpdateManifestSource(url=server.url + "?moved"), False)
    assert path.exists() and server.url in ManifestManager._memory  # type: ignore[attr-defined]
    await manager.update_source(second.identifier, UpdateManifestSource(url=server.url + "?moved"), False)
    assert not path.exists() and server.url not in ManifestManager._memory  # type: ignore[attr-defined]


async def test_failed_refresh_reports_reason_and_age_until_a_refresh_works(
    server: Any, manager: ManifestManager
) -> None:
    await warm_disk_copy(server, manager)
    server.mode = "silent"
    row = add_row(server.url)
    cold = await manager.fetch_by_identifier(row.identifier, True)
    assert cold.error is None  # a refresh still in progress is not an error
    await wait_for_refresh(manager)

    failed = await manager.fetch_by_identifier(row.identifier, True)
    assert [item.identifier for item in failed.data or []] == ["old"]
    assert failed.error is not None and "no data for 0.3 s" in failed.error and "ago" in failed.error
    listed = await manager.fetch_by_identifier(row.identifier, False)
    assert listed.error == failed.error

    server.mode = "answer"
    server.release.set()
    ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    await manager.fetch_by_identifier(row.identifier, True)
    await wait_for_refresh(manager)
    assert (await manager.fetch_by_identifier(row.identifier, True)).error is None
    assert (await manager.fetch_by_identifier(row.identifier, False)).error is None


@pytest.mark.parametrize("added_again", [False, True])
async def test_refresh_that_ends_after_remove_source_keeps_the_copy_only_for_a_source_that_uses_it(
    server: Any, manager: ManifestManager, added_again: bool
) -> None:
    path = await warm_disk_copy(server, manager, source=False)
    row = add_row(server.url)
    await manager._fetch_manifest_data(server.url)
    await asyncio.sleep(0.1)
    assert server.requests == 1

    await manager.remove_source(row.identifier)
    if added_again:
        add_row(server.url, "second")
    server.etag = 'W/"v2"'
    server.catalog = [entry("new")]
    server.release.set()
    await wait_for_refresh(manager)

    assert path.exists() == added_again
    assert server.url not in ManifestManager._memory  # type: ignore[attr-defined]


@pytest.mark.parametrize("etag", [None, 'W/"v1"'])
async def test_failed_write_is_reported_and_retried_by_the_next_refresh(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, etag: Optional[str]
) -> None:
    server.release.set()
    server.etag = etag
    row = add_row(server.url)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
        first = await manager.fetch_by_identifier(row.identifier, True)
    assert first.data == [] and first.error is not None and "disk full" in first.error

    ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    await manager.fetch_by_identifier(row.identifier, True)
    await wait_for_refresh(manager)
    assert server.if_none_match == [None, None]  # the first copy was not stored, so no ETag was kept
    assert (await manager.fetch_by_identifier(row.identifier, True)).error is None
    assert len(list(Path(ManifestManager._manager.config_folder).glob("catalog-*.json"))) == 1


@pytest.mark.usefixtures("manager")
def test_writes_of_one_url_do_not_overlap() -> None:
    url = "https://example.invalid/manifest.json"
    payloads = [[{**entry(f"{kind}{i}"), "description": kind * 2000} for i in range(2000)] for kind in "ab"]
    barrier = threading.Barrier(2)

    def write(payload: Any) -> Optional[str]:
        barrier.wait()
        return ManifestManager._write_disk_copy(url, json.dumps({"etag": 'W/"x"', "data": payload}))

    for _ in range(20):
        with ThreadPoolExecutor(2) as pool:
            errors = list(pool.map(write, payloads))
        assert errors == [None, None]
        assert json.loads(ManifestManager._catalog_path(url).read_text())["data"] in payloads


async def test_rename_checks_the_host_with_the_etag_of_the_copy(server: Any, manager: ManifestManager) -> None:
    path = await warm_disk_copy(server, manager)
    server.release.set()
    before = path.read_text()
    row = add_row(server.url)
    await manager.update_source(row.identifier, UpdateManifestSource(name="renamed"), validate_url=True)
    assert server.if_none_match == ['W/"v1"']
    assert path.read_text() == before


async def test_retried_edit_is_checked_again(server: Any, manager: ManifestManager) -> None:
    server.mode = "silent"
    row = add_row(server.url + "?old")
    for _ in range(2):  # the first failed call leaves the new URL in memory, like a timed-out edit
        with pytest.raises(ManifestBackendOffline):
            await asyncio.wait_for(
                manager.update_source(row.identifier, UpdateManifestSource(url=server.url), validate_url=True),
                timeout=5,
            )


async def test_url_change_with_validation_needs_a_live_host(server: Any, manager: ManifestManager) -> None:
    await warm_disk_copy(server, manager)
    server.mode = "silent"
    row = add_row(server.url + "?old")
    with pytest.raises(ManifestBackendOffline):
        await asyncio.wait_for(
            manager.update_source(row.identifier, UpdateManifestSource(url=server.url), validate_url=True),
            timeout=5,
        )


async def test_removed_source_leaves_no_refresh_error(server: Any, manager: ManifestManager) -> None:
    await warm_disk_copy(server, manager, source=False)
    server.mode = "silent"
    row = add_row(server.url)
    await manager._fetch_manifest_data(server.url)
    await asyncio.sleep(0.1)
    await manager.remove_source(row.identifier)
    await wait_for_refresh(manager)
    assert server.url not in ManifestManager._refresh_errors  # type: ignore[attr-defined]


@pytest.mark.parametrize(("seconds_later", "text"), [(-100, "0:00:00 ago"), (3600, "1:00:00 ago")])
async def test_age_text_counts_from_the_last_check_and_is_never_negative(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, seconds_later: int, text: str
) -> None:
    os.utime(await warm_disk_copy(server, manager), (1000, 1000))
    server.mode = "silent"
    row = add_row(server.url)
    monkeypatch.setattr(time, "time", lambda: 1000.0 + seconds_later)
    await manager.fetch_by_identifier(row.identifier, True)
    await wait_for_refresh(manager)
    error = (await manager.fetch_by_identifier(row.identifier, False)).error
    assert error is not None and text in error


@pytest.mark.usefixtures("manager")
def test_startup_sweep_removes_only_unused_catalog_files(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = Path(ManifestManager._manager.config_folder)
    kept_url, gone_url = "https://example.invalid/kept.json", "https://example.invalid/gone.json"
    kept = ManifestManager._catalog_path(kept_url)
    gone = ManifestManager._catalog_path(gone_url)
    leftover = kept.with_suffix(".tmp")
    settings_file = folder / "settings-2.json"
    for path in (kept, gone, leftover, settings_file):
        path.write_text("x")
    add_row(kept_url).enabled = False  # a disabled source keeps its copy
    messages: List[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="INFO")
    try:
        monkeypatch.setattr(ManifestManager, "_instance", None)
        ManifestManager.instance()
    finally:
        logger.remove(sink_id)

    assert sorted(path.name for path in folder.iterdir()) == sorted([kept.name, settings_file.name])
    assert sum(gone.name in message for message in messages) == 1
    assert sum(leftover.name in message for message in messages) == 1


async def test_write_failure_is_reported_even_if_the_temp_file_cannot_be_removed(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
) -> None:
    server.release.set()
    row = add_row(server.url)
    original_unlink = Path.unlink

    def read_only_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.suffix == ".tmp":
            raise OSError(30, "Read-only file system")
        original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", read_only_unlink)
    monkeypatch.setattr(os, "fsync", lambda *_a: (_ for _ in ()).throw(OSError(30, "Read-only file system")))
    listed = await manager.fetch_by_identifier(row.identifier, True)
    assert listed.data == [] and listed.error is not None and "Read-only" in listed.error
    assert any("remove temporary catalog file" in message for message in warnings)


async def test_remove_source_clears_the_refresh_error(server: Any, manager: ManifestManager) -> None:
    await warm_disk_copy(server, manager, source=False)
    server.mode = "silent"
    row = add_row(server.url)
    await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)
    assert server.url in ManifestManager._refresh_errors  # type: ignore[attr-defined]
    await manager.remove_source(row.identifier)
    assert server.url not in ManifestManager._refresh_errors  # type: ignore[attr-defined]


async def test_host_without_etag_does_not_rewrite_an_unchanged_catalog(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [entry("old")]
    await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)

    # A rewrite makes a new file, so a new inode. The check of an unchanged body only touches the old one.
    for catalog, rewritten in (([entry("old")], False), ([entry("new")], True)):
        server.catalog = catalog
        inode = path.stat().st_ino
        os.utime(path, (1000, 1000))
        ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
        await manager._fetch_manifest_data(server.url)
        await wait_for_refresh(manager)
        assert (path.stat().st_ino != inode) == rewritten
        assert path.stat().st_mtime != 1000  # written, or touched by the check
    ManifestManager._memory.clear()  # type: ignore[attr-defined]
    inode = path.stat().st_ino
    assert [item.identifier for item in await manager._fetch_manifest_data(server.url)] == ["new"]
    await wait_for_refresh(manager)
    assert path.stat().st_ino == inode  # the copy that was loaded from the disk is known too


@pytest.mark.parametrize("restart", [False, True])
async def test_age_counts_from_the_last_good_check(server: Any, manager: ManifestManager, restart: bool) -> None:
    path = await warm_disk_copy(server, manager)
    os.utime(path, (1000, 1000))  # a copy stored a long time ago
    server.release.set()
    row = add_row(server.url)
    await manager.fetch_by_identifier(row.identifier, True)  # a 304 confirms the copy
    await wait_for_refresh(manager)
    server.mode = "silent"
    if restart:
        ManifestManager._memory.clear()  # type: ignore[attr-defined]
    else:
        ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    await manager.fetch_by_identifier(row.identifier, True)
    await wait_for_refresh(manager)
    error = (await manager.fetch_by_identifier(row.identifier, False)).error
    assert error is not None and "days" not in error


async def test_new_etag_for_the_same_body_is_stored(server: Any, manager: ManifestManager) -> None:
    path = await warm_disk_copy(server, manager)
    server.release.set()
    server.etag = 'W/"v2"'
    await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)
    assert json.loads(path.read_text())["etag"] == 'W/"v2"'


@pytest.mark.usefixtures("manager")
def test_copy_is_flushed_before_it_is_synced(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: List[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: sizes.append(os.fstat(fd).st_size))
    text = json.dumps({"etag": None, "data": [entry("a")]})
    assert ManifestManager._write_disk_copy("https://example.invalid/a.json", text) is None
    assert sizes == [len(text)]


async def test_source_removed_while_its_copy_loads_leaves_nothing_in_memory(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    await warm_disk_copy(server, manager, source=False)
    row = add_row(server.url)
    read, release = threading.Event(), threading.Event()
    original = ManifestManager._read_disk_copy

    def slow_read(url: str) -> Any:
        entry_read = original(url)
        read.set()
        release.wait(5)
        return entry_read

    monkeypatch.setattr(ManifestManager, "_read_disk_copy", staticmethod(slow_read))
    call = asyncio.create_task(manager._fetch_manifest_data(server.url))
    await asyncio.to_thread(read.wait, 5)
    await manager.remove_source(row.identifier)
    release.set()
    await call

    assert server.url not in ManifestManager._memory  # type: ignore[attr-defined]
    server.etag = 'W/"v2"'
    server.catalog = [entry("new")]
    server.release.set()
    await wait_for_refresh(manager)  # the refresh that the discarded copy started must not store the URL either
    assert server.url not in ManifestManager._memory  # type: ignore[attr-defined]
    assert not ManifestManager._catalog_path(server.url).exists()


async def test_source_removed_while_the_copy_is_marked_as_checked_leaves_nothing(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = await warm_disk_copy(server, manager, source=False)
    row = add_row(server.url)
    server.release.set()
    started, release = threading.Event(), threading.Event()
    original = ManifestManager._touch_disk_copy

    def slow_touch(url: str) -> Optional[str]:
        started.set()
        release.wait(5)
        return original(url)

    monkeypatch.setattr(ManifestManager, "_touch_disk_copy", staticmethod(slow_touch))
    await manager._fetch_manifest_data(server.url)
    await asyncio.to_thread(started.wait, 5)
    await manager.remove_source(row.identifier)
    release.set()
    await wait_for_refresh(manager)

    assert server.url not in ManifestManager._memory  # type: ignore[attr-defined]
    assert not path.exists()


async def test_failed_check_mark_is_reported_like_a_failed_write(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
) -> None:
    await warm_disk_copy(server, manager)
    server.release.set()
    monkeypatch.setattr(os, "utime", lambda *_a: (_ for _ in ()).throw(OSError("Read-only file system")))
    await manager.fetch_by_identifier("warm", True)
    await wait_for_refresh(manager)
    error = (await manager.fetch_by_identifier("warm", False)).error
    assert error is not None and "marked as checked" in error and "Read-only" in error
    assert any("Read-only" in message for message in warnings)


async def test_catalog_of_a_source_that_is_being_added_is_stored(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: List[threading.Thread] = []
    original = ManifestManager._digest

    def recording_digest(text: str) -> str:
        threads.append(threading.current_thread())
        return original(text)

    monkeypatch.setattr(ManifestManager, "_digest", staticmethod(recording_digest))
    server.release.set()
    await manager.add_source(ManifestSource(name="new", url=server.url, enabled=True), validate_url=True)
    assert ManifestManager._catalog_path(server.url).exists()
    assert server.url in ManifestManager._memory  # type: ignore[attr-defined]
    assert threads and all(thread is not threading.main_thread() for thread in threads)  # the hash is off the loop


async def test_failed_check_mark_drops_the_etag_so_the_next_refresh_writes_the_copy_again(
    server: Any, manager: ManifestManager
) -> None:
    path = await warm_disk_copy(server, manager)
    await manager._fetch_manifest_data(server.url)  # loads the copy, and the refresh waits for the host
    await asyncio.sleep(0.1)
    path.unlink()  # a missing file makes the touch fail
    server.release.set()
    await wait_for_refresh(manager)
    assert server.url in ManifestManager._refresh_errors  # type: ignore[attr-defined]

    ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)
    assert server.if_none_match == ['W/"v1"', None]
    assert path.exists()


async def test_failed_check_mark_of_an_unchanged_body_makes_the_next_refresh_write_the_copy_again(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)
    path.unlink()
    for _ in range(2):
        ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
        await manager._fetch_manifest_data(server.url)
        await wait_for_refresh(manager)
    assert path.exists()
