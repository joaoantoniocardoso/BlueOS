# isort: skip_file
import importlib.util
import sys
from pathlib import Path
from typing import List
from unittest import mock

import pytest
from loguru import logger

_KRAKEN_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _KRAKEN_DIR)
# Root pytest also collects the other services, whose top-level `config` and
# `settings` modules would otherwise be the ones imported here.
_saved = {module_name: sys.modules.get(module_name) for module_name in ("config", "settings", "utils")}
for module_name in _saved:
    sys.modules.pop(module_name, None)

from fastapi.routing import APIRoute  # noqa: E402
from manifest import ManifestManager  # noqa: E402
from manifest.models import ManifestDownload, RepositoryEntry  # noqa: E402

try:
    import fastapi_versioning  # noqa: F401  # pylint: disable=unused-import
except ImportError:  # the root test environment does not carry the kraken service dependencies
    sys.modules["fastapi_versioning"] = mock.Mock(versioned_api_route=lambda *_: APIRoute)

# Loaded by path because importing the `api` package would start the whole service.
_spec = importlib.util.spec_from_file_location(
    "kraken_manifest_router_v2", Path(_KRAKEN_DIR) / "api/v2/routers/manifest.py"
)
manifest_api = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
# The real manager writes the default sources to the settings file when the router asks for it
with mock.patch.object(ManifestManager, "instance", return_value=mock.Mock()):
    _spec.loader.exec_module(manifest_api)  # type: ignore[union-attr]

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

pytestmark = pytest.mark.asyncio


async def test_downloads_route_returns_url_and_received_bytes() -> None:
    running = [ManifestDownload(url="http://host/manifest.json", received_bytes=1234)]
    manifest_api.manifest_manager.downloads.return_value = running
    assert await manifest_api.fetch_downloads() == running
    assert any(route.path == "/manifest/downloads" for route in manifest_api.manifest_router_v2.routes)


@pytest.mark.parametrize("client_left", [False, True])
async def test_consolidated_answer_is_not_built_for_a_client_that_left(client_left: bool) -> None:
    entries = [RepositoryEntry(identifier="a", name="a", website="http://a", docker="a/a", description="a")]
    manifest_api.manifest_manager.fetch_consolidated = mock.AsyncMock(return_value=entries)
    request = mock.Mock(is_disconnected=mock.AsyncMock(return_value=client_left))
    messages: List[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="INFO")
    try:
        answer = await manifest_api.fetch_consolidated(request)
    finally:
        logger.remove(sink_id)

    assert answer == ([] if client_left else entries)
    assert any("client" in message and "left" in message for message in messages) == client_left
