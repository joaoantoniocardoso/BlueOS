# isort: skip_file
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

_KRAKEN_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _KRAKEN_DIR)
# Root pytest also collects the other services, whose top-level `config` and
# `settings` modules would otherwise be the ones imported here.
_saved = {module_name: sys.modules.get(module_name) for module_name in ("config", "settings", "utils")}
for module_name in _saved:
    sys.modules.pop(module_name, None)

from extension.extension import Extension  # noqa: E402
from harbor import ContainerManager  # noqa: E402
from kraken import Kraken  # noqa: E402
from settings import ExtensionSettings  # noqa: E402

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

pytestmark = pytest.mark.asyncio


async def clean(extensions: list[ExtensionSettings]) -> mock.AsyncMock:
    remove = mock.AsyncMock()
    with (
        mock.patch.object(Extension, "_settings", SimpleNamespace(extensions=extensions)),
        mock.patch.object(Extension, "locked_entries", {}),
        mock.patch.object(
            ContainerManager,
            "get_running_containers",
            mock.AsyncMock(return_value=[SimpleNamespace(name="/extension-foobar10")]),
        ),
        mock.patch.object(Extension, "remove", remove),
    ):
        await Kraken.kill_dangling_containers(mock.Mock())
    return remove


async def test_cleaner_keeps_containers_while_settings_are_empty() -> None:
    remove = await clean([])
    remove.assert_not_awaited()


async def test_cleaner_removes_dangling_container_when_settings_have_other_extension() -> None:
    other = ExtensionSettings(identifier="a.b", docker="a/b", tag="1", enabled=True)
    remove = await clean([other])
    remove.assert_awaited_once_with("extension-foobar10")
