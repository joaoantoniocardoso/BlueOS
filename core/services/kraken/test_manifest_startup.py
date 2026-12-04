from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from commonwealth.settings.exceptions import SettingsNotSaved

from manifest.manifest import ManifestManager


def test_default_manifests_are_kept_in_memory_when_the_settings_cannot_be_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MagicMock()
    manager.save.side_effect = SettingsNotSaved("settings-2.json could not be read")
    monkeypatch.setattr(ManifestManager, "_manager", manager)
    monkeypatch.setattr(ManifestManager, "_settings", SimpleNamespace(manifests=[]))

    ManifestManager._set_default_manifests()

    manager.save.assert_called_once()
