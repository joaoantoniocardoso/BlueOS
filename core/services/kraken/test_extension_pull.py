import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, List
from unittest import mock

import aiohttp
import pytest
from aiodocker.exceptions import DockerError
from aiohttp import web

_KRAKEN_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _KRAKEN_DIR)
# Root pytest also collects the other services, whose top-level `config` and
# `settings` modules would otherwise be the ones imported here.
_saved = {module_name: sys.modules.get(module_name) for module_name in ("config", "settings", "utils")}
for module_name in _saved:
    sys.modules.pop(module_name, None)

from extension.exceptions import ExtensionPullFailed  # noqa: E402
from extension.extension import Extension  # noqa: E402
from extension.models import ExtensionSource  # noqa: E402

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

pytestmark = pytest.mark.asyncio

DIGEST = "sha256:" + "1" * 64


def make_source(docker: str = "bluerobotics/blueos-ping-viewer-next", tag: str = "1.0.0") -> ExtensionSource:
    return ExtensionSource(
        identifier="blueos-ping-viewer-next",
        tag=tag,
        name="Ping Viewer",
        docker=docker,
        enabled=False,
        permissions="{}",
    )


async def progress() -> Any:
    yield {"status": "Pulling"}


def pull_client() -> Any:
    """A DockerCtx stand-in that records the pull request instead of making it."""
    client = mock.MagicMock()
    client.images.pull = mock.MagicMock(side_effect=lambda *_args, **_kwargs: progress())
    client.images.tag = mock.AsyncMock()
    client.images.inspect = mock.AsyncMock(return_value={"Id": "sha256:" + "2" * 64})

    context = mock.MagicMock()
    context.__aenter__ = mock.AsyncMock(return_value=client)
    context.__aexit__ = mock.AsyncMock(return_value=None)
    return context, client


async def drain(extension: Extension) -> List[bytes]:
    return [line async for line in extension._pull_docker_image(None)]


async def test_pull_sends_a_single_reference() -> None:
    """`repo` and `tag` alongside a tagged `fromImage` ask Podman for `repo:tag:tag`."""
    context, client = pull_client()
    with mock.patch("extension.extension.DockerCtx", return_value=context):
        await drain(Extension(make_source()))

    assert client.images.pull.call_args.args == ("bluerobotics/blueos-ping-viewer-next:1.0.0",)
    assert client.images.pull.call_args.kwargs == {"auth": None, "stream": True, "timeout": None}


async def test_pull_pins_a_digest_in_the_reference() -> None:
    context, client = pull_client()
    with mock.patch("extension.extension.DockerCtx", return_value=context):
        await drain(Extension(make_source(), digest=DIGEST))

    assert client.images.pull.call_args.args == (f"bluerobotics/blueos-ping-viewer-next:1.0.0@{DIGEST}",)


async def test_digest_pull_is_tagged_for_the_settings_entry() -> None:
    """A digest pull leaves the image untagged, and the settings name the tag."""
    context, client = pull_client()
    with mock.patch("extension.extension.DockerCtx", return_value=context):
        await drain(Extension(make_source(), digest=DIGEST))

    client.images.tag.assert_awaited_once_with(
        f"bluerobotics/blueos-ping-viewer-next@{DIGEST}",
        "bluerobotics/blueos-ping-viewer-next",
        tag="1.0.0",
    )


async def test_tagged_pull_is_not_tagged_again() -> None:
    context, client = pull_client()
    with mock.patch("extension.extension.DockerCtx", return_value=context):
        await drain(Extension(make_source()))

    client.images.tag.assert_not_awaited()


async def test_pull_outlasts_the_default_client_timeout() -> None:
    """aiodocker gives a request a total of 300 s by default. A pull with progress must not stop at that limit."""
    socket_dir = tempfile.mkdtemp()
    socket_path = os.path.join(socket_dir, "d.sock")

    async def create(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(8):
            await response.write(b'{"status": "Downloading"}\n')
            await asyncio.sleep(0.05)
        return response

    async def engine_version(_request: web.Request) -> web.Response:
        return web.json_response({"ApiVersion": "1.41"})

    async def inspect_image(_request: web.Request) -> web.Response:
        return web.json_response({"Id": "sha256:" + "2" * 64})

    app = web.Application()
    app.router.add_get("/version", engine_version)
    app.router.add_get("/{version}/images/{name:.+}/json", inspect_image)
    app.router.add_post("/{version}/images/create", create)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.UnixSite(runner, socket_path).start()
    try:
        with mock.patch.dict(os.environ, {"DOCKER_HOST": f"unix://{socket_path}"}), mock.patch.object(
            aiohttp.client, "DEFAULT_TIMEOUT", aiohttp.ClientTimeout(total=0.2, sock_connect=30)
        ):
            lines = await drain(Extension(make_source()))
    finally:
        await runner.cleanup()
        shutil.rmtree(socket_dir, ignore_errors=True)

    assert len(lines) == 8


async def test_start_pull_has_no_total_timeout() -> None:
    client = mock.MagicMock()
    client.images.inspect = mock.AsyncMock(side_effect=DockerError(404, {"message": "no such image"}))
    client.images.pull = mock.MagicMock(side_effect=lambda *_args, **_kwargs: progress())
    context = mock.MagicMock()
    context.__aenter__ = mock.AsyncMock(return_value=client)
    context.__aexit__ = mock.AsyncMock(return_value=None)
    extension_settings = mock.MagicMock()
    extension_settings.settings.return_value = {}
    extension_settings.fullname.return_value = "bluerobotics/blueos-ping-viewer-next:1.0.0"
    with mock.patch("extension.extension.DockerCtx", return_value=context), mock.patch.object(
        Extension, "settings", new_callable=mock.PropertyMock, return_value=extension_settings
    ), pytest.raises(ExtensionPullFailed):
        await Extension(make_source()).start()

    assert client.images.pull.call_args.kwargs["timeout"] is None
