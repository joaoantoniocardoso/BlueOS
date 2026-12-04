# isort: skip_file
# pylint: disable=redefined-outer-name,too-many-lines
import asyncio
import gc
import hashlib
import json
import os
import sys
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional

import aiohttp
import pytest
from aiohttp import web
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from loguru import logger

_KRAKEN_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _KRAKEN_DIR)
# Root pytest also collects the other services, whose top-level `config` and
# `settings` modules would otherwise be the ones imported here.
_saved = {module_name: sys.modules.get(module_name) for module_name in ("config", "settings", "utils")}
for module_name in _saved:
    sys.modules.pop(module_name, None)

from manifest import catalog_file, manifest as manifest_module  # noqa: E402
from manifest.exceptions import (  # noqa: E402
    ManifestBackendOffline,
    ManifestDataFetchFailed,
    ManifestDataParseFailed,
)
from manifest.manifest import MANIFEST_DOWNLOAD_TIMEOUT, ManifestManager  # noqa: E402
from manifest.models import Manifest, ManifestSource, RepositoryEntry, UpdateManifestSource  # noqa: E402
from settings import ManifestSettings  # noqa: E402

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

pytestmark = pytest.mark.asyncio

CATALOG: List[Dict[str, Any]] = []


def entry(identifier: str) -> Dict[str, Any]:
    return {
        "identifier": identifier,
        "name": identifier,
        "website": "https://example.com",
        "docker": f"example/{identifier}",
        "description": "test entry",
    }


class CatalogServer:  # pylint: disable=too-many-instance-attributes
    def __init__(self) -> None:
        self.requests = 0
        self.release = asyncio.Event()
        self.mode = "answer"
        self.catalog: List[Dict[str, Any]] = CATALOG
        self.etag: Optional[str] = None
        self.if_none_match: List[Optional[str]] = []
        self.body: Optional[bytes] = None
        self.content_type = "application/json"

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
        if self.body is not None:
            response = web.StreamResponse(headers={"Content-Type": self.content_type, **headers})
            await response.prepare(_request)
            for start in range(0, len(self.body), 65536):
                await response.write(self.body[start : start + 65536])
            return response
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
    await asyncio.wait_for(asyncio.gather(*manager._downloads.values(), return_exceptions=True), timeout=5)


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


def downloaded_file(url: str, catalog: Any) -> Any:
    """What the download step hands over: the temporary file and what was read from it"""
    temp = ManifestManager._temp_path(url)
    temp.write_text(json.dumps(catalog))
    return temp, catalog_file.scan_file(temp)


async def test_failed_write_keeps_old_copy_and_keeps_the_new_body_readable(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
) -> None:
    path = await warm_disk_copy(server, manager)
    before = path.read_text()

    def failing_replace(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    temp, scan = downloaded_file(server.url, [readme_entry("new", "new readme")])
    error = ManifestManager._write_disk_copy(server.url, temp, 'W/"v2"', scan)

    assert error is not None and "disk full" in error
    assert path.read_text() == before
    assert list(path.parent.glob("*.tmp")) == [temp]
    assert any("disk full" in message for message in warnings)
    assert readme_of(await manager._with_readmes(scan.entries), "new") == "new readme"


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
        temp, scan = downloaded_file(url, payload)
        barrier.wait()
        return ManifestManager._write_disk_copy(url, temp, 'W/"x"', scan)

    for _ in range(20):
        with ThreadPoolExecutor(2) as pool:
            errors = list(pool.map(write, payloads))
        assert errors == [None, None]
        assert json.loads(ManifestManager._catalog_path(url).read_text()) in payloads
        assert not list(ManifestManager._catalog_path(url).parent.glob("catalog-*.tmp"))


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
    kept_etag = ManifestManager._etag_path(kept_url)
    gone_etag = ManifestManager._etag_path(gone_url)
    for path in (kept, gone, leftover, settings_file, kept_etag, gone_etag):
        path.write_text("x")
    add_row(kept_url).enabled = False  # a disabled source keeps its copy
    messages: List[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="INFO")
    try:
        monkeypatch.setattr(ManifestManager, "_instance", None)
        ManifestManager.instance()
    finally:
        logger.remove(sink_id)

    assert sorted(path.name for path in folder.iterdir()) == sorted([kept.name, kept_etag.name, settings_file.name])
    assert sum(gone.name in message for message in messages) == 1
    assert sum(leftover.name in message for message in messages) == 1


async def test_parse_failure_is_reported_even_if_the_temp_file_cannot_be_removed(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, warnings: List[str]
) -> None:
    server.release.set()
    add_row(server.url)
    server.body = b"not json"
    original_unlink = Path.unlink

    def read_only_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.suffix == ".tmp":
            raise OSError(30, "Read-only file system")
        original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", read_only_unlink)
    with pytest.raises(ManifestDataParseFailed):
        await manager._fetch_manifest_data(server.url)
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
    assert json.loads(path.with_suffix(".etag").read_text())["etag"] == 'W/"v2"'


@pytest.mark.usefixtures("manager")
def test_copy_is_complete_when_it_is_synced(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: List[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: sizes.append(os.fstat(fd).st_size))
    url = "https://example.invalid/a.json"
    temp, scan = downloaded_file(url, [entry("a")])
    size = temp.stat().st_size
    assert ManifestManager._write_disk_copy(url, temp, None, scan) is None
    assert sizes[0] == size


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
    original = catalog_file.scan

    def recording_scan(source: Any, *args: Any) -> Any:
        threads.append(threading.current_thread())
        return original(source, *args)

    monkeypatch.setattr(catalog_file, "scan", (recording_scan))
    server.release.set()
    await manager.add_source(ManifestSource(name="new", url=server.url, enabled=True), validate_url=True)
    assert ManifestManager._catalog_path(server.url).exists()
    assert server.url in ManifestManager._memory  # type: ignore[attr-defined]
    assert threads and all(
        thread is not threading.main_thread() for thread in threads
    )  # the parse and the hash are off the loop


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


def readme_entry(identifier: str, readme: str, tag: str = "v1") -> Dict[str, Any]:
    version = {"type": "tool", "images": [], "authors": [], "filter_tags": [], "extra_links": {}, "readme": readme}
    return {**entry(identifier), "versions": {tag: version}}


def readme_of(data: Any, identifier: str, tag: str = "v1") -> Optional[str]:
    readme: Optional[str] = next(item for item in data if item.identifier == identifier).versions[tag].readme
    return readme


async def test_download_of_a_big_catalog_never_holds_the_whole_body_in_memory(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.body = json.dumps([readme_entry(f"ext{i}", f"{i} " + "x" * 40_000) for i in range(200)]).encode()
    tracemalloc.start()
    try:
        data = await manager._fetch_manifest_data(server.url)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(data) == 200
    assert peak < len(server.body) / 2


async def test_catalog_in_memory_has_no_readme_and_the_readme_is_read_from_the_file(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "readme a"), readme_entry("b", "readme b \u00e9\U0001f600")]
    cached = await manager._fetch_manifest_data(server.url)
    assert [readme_of(cached, name) for name in "ab"] == [None, None]
    assert [readme_of(manager._memory[server.url].data, name) for name in "ab"] == [None, None]

    version = await manager.fetch_extension_version("b", "v1", readme=True)
    assert version is not None and version.readme == "readme b \u00e9\U0001f600"
    listing = await manager.fetch_consolidated(readme=True)
    assert [readme_of(listing, name) for name in "ab"] == ["readme a", "readme b \u00e9\U0001f600"]
    assert [readme_of(await manager.fetch_consolidated(readme=False), name) for name in "ab"] == [None, None]
    assert [readme_of(manager._memory[server.url].data, name) for name in "ab"] == [None, None]


async def test_listing_without_readme_never_opens_the_file(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "readme a")]
    await manager._fetch_manifest_data(server.url)
    ManifestManager._catalog_path(server.url).unlink()

    assert [item.identifier for item in await manager.fetch_consolidated(readme=False)] == ["a"]
    assert (await manager.fetch_extension("a")) is not None
    with pytest.raises(ManifestDataFetchFailed):
        await manager.fetch_consolidated(readme=True)


async def test_readme_comes_from_the_file_that_was_indexed_when_the_file_was_replaced(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "old a"), readme_entry("b", "old b")]
    await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)
    replacement = path.with_suffix(".replacement")
    replacement.write_text(json.dumps([readme_entry("z", "z" * 5000), readme_entry("b", "new b")]))
    os.replace(replacement, path)

    version = await manager.fetch_extension_version("b", "v1", readme=True)
    assert version is not None and version.readme == "new b"


async def test_truncated_file_is_an_error_not_a_wrong_readme(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "a" * 3000), readme_entry("b", "b" * 3000)]
    await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)
    path.write_bytes(path.read_bytes()[:4000])

    with pytest.raises(ManifestDataParseFailed):
        await manager.fetch_extension_version("b", "v1", readme=True)


async def test_lone_surrogate_in_a_readme_does_not_break_the_catalog(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.body = json.dumps([readme_entry("a", "x\ud800y"), readme_entry("b", "fine")]).encode()
    assert [item.identifier for item in await manager._fetch_manifest_data(server.url)] == ["a", "b"]
    version = await manager.fetch_extension_version("a", "v1", readme=True)
    assert version is not None and version.readme == "x\ud800y"


@pytest.mark.parametrize(
    "body",
    [
        json.dumps([readme_entry("a", "caf\u00e9")]).replace("\\u00e9", "\xe9").encode("latin-1"),
        json.dumps({"identifier": "a"}).encode(),
        json.dumps([entry("a"), {"identifier": "broken"}]).encode(),
        json.dumps([entry("a")]).encode() + b" garbage",
        b"[" + json.dumps(entry("a")).encode() + b",]",
        b"[" + json.dumps(entry("a")).encode() + b" " + json.dumps(entry("b")).encode() + b"]",
    ],
    ids=["not-utf8", "not-a-list", "broken-element", "trailing-data", "trailing-comma", "missing-comma"],
)
async def test_body_that_is_not_a_good_catalog_raises_parse_failed_and_leaves_no_file(
    server: Any, manager: ManifestManager, body: bytes
) -> None:
    server.release.set()
    add_row(server.url)
    server.body = body
    with pytest.raises(ManifestDataParseFailed):
        await manager._fetch_manifest_data(server.url)
    assert not list(Path(ManifestManager._manager.config_folder).glob("catalog-*"))


@pytest.mark.parametrize("chunk", [1, 3, 7, 64, 1000])
def test_scan_finds_every_element_with_its_bytes_whatever_the_chunk_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, chunk: int
) -> None:
    monkeypatch.setattr(catalog_file, "SCAN_CHUNK", chunk)
    catalog = [readme_entry(f"e{i}", "caf\u00e9 \U0001f600 " * i) for i in range(5)]
    raw = json.dumps(catalog, ensure_ascii=False, indent=1).encode()
    path = tmp_path / "c.json"
    path.write_bytes(raw)
    with path.open("rb") as f:
        entries, spans, digest, _ = catalog_file.scan(f)
    assert [item.identifier for item in entries] == [f"e{i}" for i in range(5)]
    assert [json.loads(raw[start : start + length]) for start, length in spans] == catalog
    assert digest == hashlib.sha256(raw).hexdigest()


async def test_etag_is_not_trusted_for_a_body_it_does_not_belong_to(server: Any, manager: ManifestManager) -> None:
    path = await warm_disk_copy(server, manager)
    path.write_text(json.dumps([entry("other")]))  # replaced without its etag file, like a crash between the two writes
    server.release.set()
    await manager._fetch_manifest_data(server.url)
    await wait_for_refresh(manager)
    assert server.if_none_match == [None]


async def test_element_rewritten_in_place_is_an_error_not_the_readme_of_another_extension(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "readme a"), readme_entry("b", "readme b")]
    await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)
    path.write_bytes(path.read_bytes().replace(b'"b"', b'"c"').replace(b"readme b", b"readme c"))

    with pytest.raises(ManifestDataParseFailed):
        await manager.fetch_extension_version("b", "v1", readme=True)


def test_scan_of_a_long_element_reads_the_file_in_few_steps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(catalog_file, "SCAN_CHUNK", 16)
    path = tmp_path / "c.json"
    path.write_text(json.dumps([readme_entry("a", "x" * 100_000)]))
    with path.open("rb") as f:
        reads: List[int] = []

        class CountingFile:
            def read(self, size: int) -> bytes:
                reads.append(size)
                return f.read(size)

        catalog_file.scan(CountingFile())  # type: ignore[arg-type]
    assert len(reads) < 40


@pytest.mark.parametrize("failing_step", ["fsync", "replace", "etag"])
async def test_catalog_that_could_not_be_stored_still_lists_with_readmes_until_the_next_refresh_stores_it(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch, failing_step: str
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(30, "Read-only file system")

    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "readme a")]
    with monkeypatch.context() as patch:
        target = {"fsync": (os, "fsync"), "replace": (os, "replace"), "etag": (ManifestManager, "_write_etag")}
        patch.setattr(*target[failing_step], refuse)
        assert [item.identifier for item in await manager.fetch_consolidated(readme=False)] == ["a"]
        assert "Read-only" in manager._refresh_errors[server.url]
        assert readme_of(await manager.fetch_consolidated(readme=True), "a") == "readme a"

    server.catalog = [readme_entry("a", "readme a2")]
    ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    await manager.fetch_consolidated(readme=False)
    await wait_for_refresh(manager)
    assert server.url not in manager._refresh_errors
    assert readme_of(await manager.fetch_consolidated(readme=True), "a") == "readme a2"
    folder = Path(ManifestManager._manager.config_folder)
    assert not list(folder.glob("catalog-*.tmp"))
    assert len(list(folder.glob("catalog-*.json"))) == 1 and len(list(folder.glob("catalog-*.etag"))) == 1


async def test_disk_that_refuses_the_download_is_a_fetch_error_with_the_reason(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.release.set()
    add_row(server.url)

    def refuse(_temp: Path) -> Any:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ManifestManager, "_open_temp", staticmethod(refuse))
    with pytest.raises(ManifestDataFetchFailed, match="No space left"):
        await manager._fetch_manifest_data(server.url)
    assert not list(Path(ManifestManager._manager.config_folder).glob("catalog-*"))


async def test_listing_after_a_file_replace_indexes_the_new_file_once(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.release.set()
    add_row(server.url)
    names = [f"e{i}" for i in range(30)]
    server.catalog = [readme_entry(name, f"old {name}") for name in names]
    await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)
    replacement = path.with_suffix(".replacement")
    replacement.write_text(json.dumps([readme_entry(name, f"new {name}") for name in reversed(names)]))
    os.replace(replacement, path)
    scans: List[int] = []
    original = catalog_file.scan
    monkeypatch.setattr(catalog_file, "scan", (lambda source, *args: scans.append(1) or original(source, *args)))  # type: ignore

    listing = await manager.fetch_consolidated(readme=True)
    assert [readme_of(listing, name) for name in names] == [f"new {name}" for name in names]
    assert len(scans) == 1


async def test_source_with_a_failed_readme_read_reports_the_reason(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    row = add_row(server.url)
    server.catalog = [readme_entry("a", "readme a")]
    await manager._fetch_manifest_data(server.url)
    ManifestManager._catalog_path(server.url).unlink()

    manifest = (await manager.fetch(fetch_data=True))[0]
    assert manifest.data is None
    assert manifest.error is not None and "Unable to read catalog copy" in manifest.error
    assert manager._source_errors[row.identifier] == manifest.error


async def test_entries_of_two_generations_of_the_file_are_all_read(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "old a"), readme_entry("b", "old b")]
    old = await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)
    replacement = path.with_suffix(".replacement")
    replacement.write_text(json.dumps([readme_entry("a", "new a"), readme_entry("b", "new b")]))
    os.replace(replacement, path)
    new = ManifestManager._read_disk_copy(server.url)
    assert new is not None

    full = await manager._with_readmes([new.data[0], old[1]])
    assert [readme_of(full, name) for name in "ab"] == ["new a", "new b"]


async def test_removed_source_takes_the_etag_file_with_its_copy(server: Any, manager: ManifestManager) -> None:
    await warm_disk_copy(server, manager)
    assert ManifestManager._etag_path(server.url).exists()
    ManifestManager._settings.manifests.clear()
    ManifestManager._forget_unused_catalog(server.url)
    assert not list(Path(ManifestManager._manager.config_folder).glob("catalog-*"))


async def collect(chunks: Any) -> str:
    return "".join([chunk async for chunk in chunks])


def fastapi_body(value: Any) -> str:
    """The body FastAPI makes for a route that returns `value` with a response model"""
    return bytes(JSONResponse(jsonable_encoder(value)).body).decode()


async def test_streamed_listing_with_readmes_never_holds_the_response_in_memory(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.body = json.dumps([readme_entry(f"ext{i}", f"{i} " + "x" * 40_000) for i in range(200)]).encode()
    entries = await manager._fetch_manifest_data(server.url)
    size = len(fastapi_body(await manager.fetch_consolidated(readme=True)))
    tracemalloc.start()
    try:
        streamed = 0
        async for chunk in await manager.stream_entries(entries):
            streamed += len(chunk)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert streamed == size
    assert peak < size / 8


async def test_streamed_listings_are_the_same_text_as_the_route_makes(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    row = add_row(server.url)
    other = add_row("http://127.0.0.1:1/none.json", "bad")
    server.catalog = [readme_entry("a", 'readme a \u00e9\U0001f600 "q"'), readme_entry("b", ""), entry("c")]
    await manager._fetch_manifest_data(server.url)

    entries = await manager.fetch_consolidated(readme=False)
    assert await collect(await manager.stream_entries(entries)) == fastapi_body(await manager.fetch_consolidated(True))
    manifests = await manager.fetch(fetch_data=True, readme=False)
    assert [item.identifier for item in manifests] == [row.identifier, other.identifier]
    assert manifests[1].data is None
    assert await collect(await manager.stream_manifests(manifests)) == fastapi_body(
        await manager.fetch(fetch_data=True)
    )
    one = await manager.fetch_by_identifier(row.identifier, True, readme=False)
    assert await collect(await manager.stream_manifest(one)) == fastapi_body(
        await manager.fetch_by_identifier(row.identifier, True)
    )
    assert await collect(await manager.stream_entries([])) == "[]"


async def test_streamed_listing_keeps_a_lone_surrogate_as_an_escape(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.body = json.dumps([readme_entry("a", "x\ud800y"), readme_entry("b", "fine")]).encode()
    entries = await manager._fetch_manifest_data(server.url)
    text = await collect(await manager.stream_entries(entries))
    text.encode("utf-8")
    assert [item["versions"]["v1"]["readme"] for item in json.loads(text)] == ["x\ud800y", "fine"]


async def test_error_in_the_middle_of_a_stream_stops_it_and_is_logged(
    server: Any, manager: ManifestManager, warnings: List[str]
) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "a" * 3000), readme_entry("b", "b" * 3000)]
    entries = await manager._fetch_manifest_data(server.url)
    stream: Any = await manager.stream_entries(entries)
    received = [await anext(stream), await anext(stream)]
    os.truncate(ManifestManager._catalog_path(server.url), 100)  # cut in place: the open file keeps its identity
    with pytest.raises(ManifestDataParseFailed):
        received.append(await anext(stream))
        received.append(await anext(stream))
    assert not "".join(received).endswith("]")
    assert any("stopped in the middle of its response" in message for message in warnings)


async def test_file_replaced_during_a_stream_does_not_mix_generations(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    names = [f"e{i}" for i in range(5)]
    server.catalog = [readme_entry(name, f"old {name}") for name in names]
    entries = await manager._fetch_manifest_data(server.url)
    stream = await manager.stream_entries(entries)
    chunks = [await anext(stream), await anext(stream)]
    path = ManifestManager._catalog_path(server.url)
    replacement = path.with_suffix(".replacement")
    replacement.write_text(json.dumps([readme_entry(name, f"new {name}") for name in reversed(names)]))
    os.replace(replacement, path)
    chunks += [chunk async for chunk in stream]
    streamed = json.loads("".join(chunks))
    assert [item["versions"]["v1"]["readme"] for item in streamed] == [f"old {name}" for name in names]


async def test_stream_that_ends_early_closes_the_file(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: List[bool] = []
    original = catalog_file.ElementReader.close
    monkeypatch.setattr(
        catalog_file.ElementReader, "close", lambda self: closed.append(True) or original(self)  # type: ignore
    )
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "a"), readme_entry("b", "b")]
    entries = await manager._fetch_manifest_data(server.url)
    before = len(os.listdir("/proc/self/fd"))
    stream: Any = await manager.stream_entries(entries)
    await anext(stream)
    await anext(stream)
    assert len(os.listdir("/proc/self/fd")) == before + 1
    await stream.aclose()
    assert closed == [True]
    assert len(os.listdir("/proc/self/fd")) == before


async def test_stream_reads_the_file_off_the_event_loop(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "a"), readme_entry("b", "b")]
    entries = await manager._fetch_manifest_data(server.url)
    threads: List[threading.Thread] = []
    original = catalog_file.parse_element

    def recording(item: Any, raw: bytes, path: Path, *args: Any) -> Any:
        threads.append(threading.current_thread())
        return original(item, raw, path, *args)

    monkeypatch.setattr(catalog_file, "parse_element", recording)
    await collect(await manager.stream_entries(entries))
    assert len(threads) == 2 and all(thread is not threading.main_thread() for thread in threads)


async def test_listing_that_cannot_be_read_is_refused_before_it_starts(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "readme a")]
    entries = await manager._fetch_manifest_data(server.url)
    await manager.check_readable(entries)

    ManifestManager._catalog_path(server.url).unlink()
    with pytest.raises(ManifestDataFetchFailed, match="Unable to read catalog copy"):
        await manager.check_readable(entries)
    with pytest.raises(ManifestDataFetchFailed, match="Unable to read catalog copy"):
        await manager.stream_entries(entries)
    wrapped = Manifest(name="n", url="u", enabled=True, identifier="i", priority=0, factory=False, data=entries)
    with pytest.raises(ManifestDataFetchFailed, match="Unable to read catalog copy"):
        await manager.stream_manifest(wrapped)
    with pytest.raises(ManifestDataFetchFailed, match="Unable to read catalog copy"):
        await manager.stream_manifests([wrapped])
    with pytest.raises(ManifestDataFetchFailed, match="not on the disk"):
        await manager.check_readable([entry_without_file()])


def entry_without_file() -> Any:
    return RepositoryEntry.parse_obj(entry("lost"))


def refuse_catalog_fsync(monkeypatch: pytest.MonkeyPatch) -> None:
    """A disk that refuses to sync the catalog files, while the settings still save"""
    real_fsync = os.fsync

    def fsync(descriptor: int) -> None:
        if "catalog-" in os.readlink(f"/proc/self/fd/{descriptor}"):
            raise OSError(30, "Read-only file system")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)


async def test_new_source_whose_copy_could_not_be_stored_is_added_with_a_readable_copy(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.release.set()
    server.catalog = [readme_entry("a", "readme a")]
    refuse_catalog_fsync(monkeypatch)
    created = await manager.add_source(ManifestSource(name="new", url=server.url, enabled=True), True, readme=False)
    assert [item.identifier for item in created.data or []] == ["a"]
    assert len(ManifestManager._settings.manifests) == 1
    assert readme_of(await manager._with_readmes(created.data or []), "a") == "readme a"


async def test_manifest_stream_that_ends_early_closes_the_file_at_once(server: Any, manager: ManifestManager) -> None:
    server.release.set()
    add_row(server.url)
    server.catalog = [readme_entry("a", "a"), readme_entry("b", "b")]
    entries = await manager._fetch_manifest_data(server.url)
    one = Manifest(name="n", url="u", enabled=True, identifier="i", priority=0, factory=False, data=entries)
    before = len(os.listdir("/proc/self/fd"))
    stream: Any = await manager.stream_manifests([one])
    for _ in range(4):  # the envelope, the first element of the data
        await anext(stream)
    assert len(os.listdir("/proc/self/fd")) == before + 1
    await stream.aclose()
    gc_was_enabled = gc.isenabled()
    gc.disable()  # the descriptor must not wait for the garbage collector
    try:
        assert len(os.listdir("/proc/self/fd")) == before
    finally:
        if gc_was_enabled:
            gc.enable()


async def test_copy_kept_after_a_failed_store_goes_with_its_source_or_when_nothing_wants_it(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_catalog_fsync(monkeypatch)
    server.release.set()
    server.catalog = [readme_entry("a", "readme a")]
    folder = Path(ManifestManager._manager.config_folder)

    row = add_row(server.url)
    await manager._fetch_manifest_data(server.url)
    assert len(list(folder.glob("catalog-*.tmp"))) == 1
    await manager.remove_source.__wrapped__(manager, row.identifier)  # type: ignore[attr-defined]
    assert not list(folder.glob("catalog-*"))

    await manager._fetch_manifest_data(server.url)  # no source uses the URL: the refresh drops what it made
    assert not list(folder.glob("catalog-*"))


@pytest.mark.parametrize("restart", [False, True])
async def test_catalog_in_the_charset_of_the_response_header_is_read_and_kept_with_it(
    server: Any, manager: ManifestManager, restart: bool
) -> None:
    server.release.set()
    add_row(server.url)
    server.etag = 'W/"latin"'
    server.content_type = "application/json; charset=ISO-8859-1"
    server.body = json.dumps(
        [readme_entry("a", "caf\u00e9 \u00fc"), readme_entry("b", "x")], ensure_ascii=False
    ).encode("latin-1")
    await manager._fetch_manifest_data(server.url)
    if restart:
        ManifestManager._memory.clear()  # type: ignore[attr-defined]
        server.release.clear()  # the copy on the disk must be readable, a new download would wait for the host
    entries = await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=1)
    assert [item.identifier for item in entries] == ["a", "b"]
    assert readme_of(await manager._with_readmes(entries), "a") == "caf\u00e9 \u00fc"
    full = await collect(await manager.stream_entries(entries))
    assert [item["versions"]["v1"]["readme"] for item in json.loads(full)] == ["caf\u00e9 \u00fc", "x"]
    server.release.set()  # lets the refresh that the cold call started finish
    await wait_for_refresh(manager)


async def test_charset_that_python_does_not_know_is_read_as_utf8_like_aiohttp_does(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.content_type = "application/json; charset=no-such-charset"
    server.catalog = [readme_entry("a", "caf\u00e9")]
    server.body = json.dumps(server.catalog, ensure_ascii=False).encode()
    entries = await manager._fetch_manifest_data(server.url)
    assert readme_of(await manager._with_readmes(entries), "a") == "caf\u00e9"


async def test_charset_that_needs_a_byte_order_mark_is_refused_with_the_reason(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.content_type = "application/json; charset=utf-16"
    server.body = json.dumps([entry("a")]).encode("utf-16")
    with pytest.raises(ManifestDataParseFailed):
        await manager._fetch_manifest_data(server.url)
    assert not list(Path(ManifestManager._manager.config_folder).glob("catalog-*"))


@pytest.mark.parametrize("stored", ["null", "[]", "not json", '{"etag": 1}'])
async def test_unusable_etag_file_drops_the_etag_and_keeps_the_copy(
    server: Any, manager: ManifestManager, stored: str
) -> None:
    path = await warm_disk_copy(server, manager)
    path.with_suffix(".etag").write_text(stored)
    entries = await asyncio.wait_for(manager._fetch_manifest_data(server.url), timeout=1)
    assert [item.identifier for item in entries] == ["old"]
    server.release.set()
    await wait_for_refresh(manager)
    assert server.if_none_match == [None]


async def test_file_replaced_in_the_same_charset_is_indexed_again_with_that_charset(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.content_type = "application/json; charset=ISO-8859-1"
    server.body = json.dumps([readme_entry("a", "caf\u00e9"), readme_entry("b", "old")], ensure_ascii=False).encode(
        "latin-1"
    )
    entries = await manager._fetch_manifest_data(server.url)
    path = ManifestManager._catalog_path(server.url)
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(
        json.dumps([readme_entry("z", "z" * 99), readme_entry("b", "n\u00fc\u00e9w")], ensure_ascii=False).encode(
            "latin-1"
        )
    )
    os.replace(replacement, path)
    only_b = [item for item in entries if item.identifier == "b"]
    assert readme_of(await manager._with_readmes(only_b), "b") == "n\u00fc\u00e9w"


async def test_download_that_cannot_be_opened_for_the_sync_leaves_no_file_and_no_readme_source(
    manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.invalid/open.json"
    temp, scan = downloaded_file(url, [readme_entry("a", "readme a")])
    real_open = os.open

    def refuse(path: Any, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith(".tmp"):
            raise OSError(5, "Input/output error")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", refuse)
    error = ManifestManager._write_disk_copy(url, temp, None, scan)
    assert error is not None and "Input/output error" in error
    assert not temp.exists() and not ManifestManager._catalog_path(url).exists()
    with pytest.raises(ManifestDataFetchFailed, match="not on the disk"):
        await manager._with_readmes(scan.entries)


async def test_etag_file_that_could_not_be_replaced_does_not_lend_its_old_charset_to_the_new_body(
    server: Any, manager: ManifestManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.release.set()
    add_row(server.url)
    server.content_type = "application/json; charset=ISO-8859-1"
    server.body = json.dumps([readme_entry("a", "old")], ensure_ascii=False).encode("latin-1")
    await manager._fetch_manifest_data(server.url)
    assert ManifestManager._etag_path(server.url).exists()

    server.content_type = "application/json; charset=utf-8"
    server.body = json.dumps([readme_entry("a", "caf\u00e9")], ensure_ascii=False).encode()
    ManifestManager._memory[server.url].expires = 0.0  # type: ignore[attr-defined]
    with monkeypatch.context() as patch:
        patch.setattr(
            ManifestManager, "_write_etag", staticmethod(lambda *_a: (_ for _ in ()).throw(OSError(30, "ro")))
        )
        await manager._fetch_manifest_data(server.url)
        await wait_for_refresh(manager)
    ManifestManager._memory.clear()  # type: ignore[attr-defined]
    entries = await manager._fetch_manifest_data(server.url)
    assert readme_of(await manager._with_readmes(entries), "a") == "caf\u00e9"
    server.release.set()
    await wait_for_refresh(manager)


async def test_charset_of_the_etag_file_is_only_used_for_the_body_it_was_stored_with(
    server: Any, manager: ManifestManager
) -> None:
    server.release.set()
    add_row(server.url)
    server.content_type = "application/json; charset=ISO-8859-1"
    server.body = json.dumps([readme_entry("a", "old")], ensure_ascii=False).encode("latin-1")
    await manager._fetch_manifest_data(server.url)
    # A crash between the move of the new body and the write of its etag file leaves the old etag file
    ManifestManager._catalog_path(server.url).write_bytes(
        json.dumps([readme_entry("a", "caf\u00e9")], ensure_ascii=False).encode()
    )
    copy = ManifestManager._read_disk_copy(server.url)
    assert copy is not None and copy.etag is None
    assert readme_of(await manager._with_readmes(copy.data), "a") == "caf\u00e9"
