import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from commonwealth.settings.exceptions import SettingsNotSaved
from commonwealth.settings.manager import PydanticManager

_CABLE_GUY_DIR = str(Path(__file__).resolve().parent)
# The network libraries are not installed in the unit test environment, and the manager needs them only at import.
_STUBBED = (
    "pyroute2",
    "pyroute2.netlink",
    "pyroute2.netlink.exceptions",
    "pyroute2.netlink.nl80211",
    "pyroute2.netlink.rtnl",
    "pyroute2.netlink.rtnl.ifaddrmsg",
    "sdbus",
    "sdbus_async",
    "sdbus_async.networkmanager",
)
# Other services have top-level modules with the same names, so cable_guy modules must not stay in sys.modules.
_CABLE_GUY_MODULES = ("typedefs", "config", "api", "networksetup")


@pytest.fixture(name="cable_guy")
def fixture_cable_guy() -> Iterator[Dict[str, ModuleType]]:
    saved_modules = dict(sys.modules)
    saved_path = list(sys.path)
    for name in list(sys.modules):
        if name in _CABLE_GUY_MODULES or name.startswith("api."):
            del sys.modules[name]
    for name in _STUBBED:
        sys.modules[name] = MagicMock()
    sys.path.insert(0, _CABLE_GUY_DIR)
    try:
        yield {
            "manager": importlib.import_module("api.manager"),
            "settings": importlib.import_module("api.settings"),
            "config": importlib.import_module("config"),
            "typedefs": importlib.import_module("typedefs"),
        }
    finally:
        sys.path[:] = saved_path
        sys.modules.clear()
        sys.modules.update(saved_modules)


@pytest.fixture(name="unreadable_settings")
def fixture_unreadable_settings(
    cable_guy: Dict[str, ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    service_name = cable_guy["config"].SERVICE_NAME
    folder: Path = tmp_path / service_name.lower()
    folder.mkdir()
    settings_file: Path = folder / "settings-2.json"
    settings_file.write_text(json.dumps({"VERSION": 2}), encoding="utf-8")
    real_open = open

    def fail_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file).endswith("settings-2.json"):
            raise OSError(5, "Input/output error")
        return real_open(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", fail_open)
        manager = PydanticManager(service_name, cable_guy["settings"].SettingsV2, config_folder=tmp_path)
    monkeypatch.setattr(cable_guy["manager"].EthernetManager, "_manager", manager)
    return settings_file


def test_unreadable_settings_file_does_not_stop_the_start(
    cable_guy: Dict[str, ModuleType], unreadable_settings: Path
) -> None:
    manager = cable_guy["manager"].EthernetManager()

    with pytest.raises(SettingsNotSaved):
        manager.save()
    assert json.loads(unreadable_settings.read_text(encoding="utf-8")) == {"VERSION": 2}


@pytest.mark.asyncio
async def test_unreadable_settings_file_does_not_stop_initialize(
    cable_guy: Dict[str, ModuleType], unreadable_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager_module = cable_guy["manager"]
    manager = manager_module.EthernetManager()
    detector = MagicMock(return_value=MagicMock(getHandler=AsyncMock()))
    monkeypatch.setattr(manager_module, "NetworkHandlerDetector", detector)
    monkeypatch.setattr(manager, "set_configuration", AsyncMock())
    item = manager._settings.content[0]
    item.routes = [
        cable_guy["typedefs"].Route(destination="10.0.0.0/8", gateway="192.168.2.1", priority=100, managed=False)
    ]

    await manager.initialize()

    assert item.routes == []
    assert json.loads(unreadable_settings.read_text(encoding="utf-8")) == {"VERSION": 2}
