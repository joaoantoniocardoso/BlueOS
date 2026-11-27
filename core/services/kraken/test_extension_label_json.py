from typing import Any

import pytest
from loguru import logger

from extension.extension import Extension


@pytest.fixture(name="logs")
def fixture_logs() -> Any:
    messages: list[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    yield messages
    logger.remove(sink_id)


@pytest.mark.parametrize("raw, reason", [("{bad", "not valid JSON"), ('"text"', "got str"), ("5", "got int")])
def test_malformed_label_logs_warning_and_returns_fallback(logs: list[str], raw: str, reason: str) -> None:
    warnings: list[str] = []
    result = Extension._load_optional_json_label({"links": raw}, "links", {}, warnings)

    assert result == {}
    assert len(warnings) == 1
    assert "links" in warnings[0]
    assert reason in warnings[0]
    assert len(logs) == 1
    assert "links" in logs[0]
    assert reason in logs[0]


def test_valid_and_missing_labels_do_not_log(logs: list[str]) -> None:
    warnings: list[str] = []
    assert Extension._load_optional_json_label({"authors": '[{"name": "a"}]'}, "authors", [], warnings) == [
        {"name": "a"}
    ]
    assert Extension._load_optional_json_label({}, "authors", [], warnings) is None
    assert not logs
    assert not warnings


def test_metadata_from_labels_reports_every_dropped_label() -> None:
    warnings: list[str] = []
    metadata = Extension._metadata_from_labels({"links": "{bad", "company": "5", "authors": "[]"}, warnings)

    assert metadata["links"] == {}
    assert metadata["company"] == {}
    assert metadata["authors"] == []
    assert len(warnings) == 2
    assert any("links" in warning for warning in warnings)
    assert any("company" in warning for warning in warnings)
