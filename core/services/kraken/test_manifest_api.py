# isort: skip_file
import importlib.util
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List
from unittest import mock

import pytest

_KRAKEN_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _KRAKEN_DIR)
# Root pytest also collects the other services, whose top-level `config` and
# `settings` modules would otherwise be the ones imported here.
_saved = {module_name: sys.modules.get(module_name) for module_name in ("config", "settings", "utils")}
for module_name in _saved:
    sys.modules.pop(module_name, None)

from fastapi import HTTPException  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from manifest.exceptions import ManifestDataFetchFailed  # noqa: E402
from manifest.models import Manifest, ManifestSource, RepositoryEntry  # noqa: E402

try:
    import fastapi_versioning  # noqa: F401  # pylint: disable=unused-import
except ImportError:  # the root test environment does not carry the kraken service dependencies
    sys.modules["fastapi_versioning"] = mock.Mock(versioned_api_route=lambda *_: APIRoute)

# Loaded by path because importing the `api` package would start the whole service.
_spec = importlib.util.spec_from_file_location(
    "kraken_manifest_router_v2", Path(_KRAKEN_DIR) / "api/v2/routers/manifest.py"
)
manifest_api = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(manifest_api)  # type: ignore[union-attr]

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

pytestmark = pytest.mark.asyncio

IDENTIFIER = "bluerobotics.some ext"


def make_entry() -> RepositoryEntry:
    version: Dict[str, Any] = {
        "type": "tool",
        "images": [],
        "authors": [],
        "filter_tags": [],
        "extra_links": {},
        "readme": "# Hello",
        "docs": "http://docs",
    }
    return RepositoryEntry(
        identifier=IDENTIFIER,
        name="Some ext",
        website="https://example.com",
        docker="bluerobotics/some-ext",
        description="desc",
        versions={"1.0.0": version, "1.1.0": {**version, "readme": "# Newer"}},
    )


@pytest.fixture(name="entries")
def fixture_entries() -> List[RepositoryEntry]:
    return [make_entry()]


@pytest.fixture(autouse=True)
def fixture_manager(entries: List[RepositoryEntry]) -> Any:
    # The readme text is read from the catalog file by the manager: here the entries already hold it.
    with mock.patch.object(
        manifest_api.manifest_manager, "fetch_consolidated", mock.AsyncMock(return_value=entries)
    ), mock.patch.object(
        manifest_api.manifest_manager, "_with_readmes", mock.AsyncMock(side_effect=lambda items: items)
    ):
        yield


async def chunks(text: str) -> AsyncIterator[str]:
    yield text


async def read_body(response: Any) -> str:
    return "".join([chunk async for chunk in response.body_iterator])


async def test_consolidated_with_readme_streams_the_entries_from_the_files() -> None:
    manager = manifest_api.manifest_manager
    with mock.patch.object(manager, "stream_entries", mock.AsyncMock(return_value=chunks("[streamed]"))) as stream:
        response = await manifest_api.fetch_consolidated()
    assert response.media_type == "application/json" and response.status_code == 200
    assert await read_body(response) == "[streamed]"
    manager.fetch_consolidated.assert_awaited_once_with(readme=False)
    stream.assert_awaited_once_with(manager.fetch_consolidated.return_value)


async def test_consolidated_with_readme_is_refused_with_a_status_when_the_files_cannot_be_read() -> None:
    manager = manifest_api.manifest_manager
    refusing = mock.AsyncMock(side_effect=ManifestDataFetchFailed("gone"))
    with mock.patch.object(manager, "stream_entries", refusing), pytest.raises(HTTPException) as error:
        await manifest_api.fetch_consolidated()
    assert error.value.status_code == 502


async def test_consolidated_without_readme_returns_the_entries_with_no_stream(entries: List[RepositoryEntry]) -> None:
    manager = manifest_api.manifest_manager
    with mock.patch.object(manager, "stream_entries", mock.AsyncMock()) as stream:
        assert await manifest_api.fetch_consolidated(readme=False) == entries
    stream.assert_not_awaited()
    manager.fetch_consolidated.assert_awaited_once_with(readme=False)


async def test_listings_of_manifests_and_the_new_source_are_streamed_with_their_status() -> None:
    manager = manifest_api.manifest_manager
    manifest = Manifest(name="n", url="u", enabled=True, identifier="id", priority=0, factory=False, data=[])
    fetched = mock.AsyncMock(return_value=manifest)
    listed = mock.AsyncMock(return_value=[manifest])
    with mock.patch.object(manager, "fetch", listed), mock.patch.object(
        manager, "fetch_by_identifier", fetched
    ), mock.patch.object(manager, "add_source", fetched), mock.patch.object(
        manager, "stream_manifests", mock.AsyncMock(return_value=chunks("[manifests]"))
    ), mock.patch.object(
        manager, "stream_manifest", mock.AsyncMock(side_effect=lambda _: chunks("{manifest}"))
    ):
        listing = await manifest_api.fetch(data=True, enabled=True)
        details = await manifest_api.fetch_by_identifier("id", data=True)
        created = await manifest_api.create(ManifestSource(name="n", url="u", enabled=True), validate_url=False)
    assert [await read_body(item) for item in (listing, details, created)] == [
        "[manifests]",
        "{manifest}",
        "{manifest}",
    ]
    assert [item.status_code for item in (listing, details, created)] == [200, 200, 201]
    assert listed.await_args_list == [mock.call(True, True, readme=False)]
    assert fetched.await_args_list == [
        mock.call("id", True, readme=False),
        mock.call(ManifestSource(name="n", url="u", enabled=True), False, readme=False),
    ]


@pytest.mark.parametrize("tag,readme", [("1.0.0", "# Hello"), ("1.1.0", "# Newer")])
async def test_readme_of_selected_version(tag: str, readme: str) -> None:
    assert await manifest_api.fetch_consolidated_readme(IDENTIFIER, tag) == readme


@pytest.mark.parametrize("identifier,tag", [("unknown.ext", "1.0.0"), (IDENTIFIER, "9.9.9")])
async def test_readme_not_found(identifier: str, tag: str) -> None:
    with pytest.raises(HTTPException) as error:
        await manifest_api.fetch_consolidated_readme(identifier, tag)
    assert error.value.status_code == 404
