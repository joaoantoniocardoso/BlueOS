import logging
import re
from pathlib import Path
from typing import Iterator

import pytest
from loguru import logger

from .. import logs

RECORD_START = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z \| ")
FORGED = "2026-01-01T00:00:00.000Z | CRITICAL | forged:line:1 - owned"
# LF is the only control character allowed in a log file.
ALLOWED = {"\n"}


@pytest.fixture(name="log_file")
def fixture_log_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "service.log"
    monkeypatch.setattr(logs, "get_new_log_path", lambda _name: path)
    logs.init_logger("test")
    yield path
    logger.remove()
    logger.configure(patcher=lambda _record: None)


def _read(path: Path) -> str:
    logger.remove()
    return path.read_text(encoding="utf-8")


def _record_starts(text: str) -> int:
    return sum(1 for line in text.splitlines() if RECORD_START.match(line))


def _assert_no_raw_controls(text: str) -> None:
    assert [c for c in text if not c.isprintable() and c not in ALLOWED] == []


@pytest.mark.parametrize(
    "char", ["\n", "\r", "\x0b", "\x0c", "\x1b", "\x00", "\x7f", "\x85", "\u2028", "\u2029", "\u202e", "\u2066"]
)
def test_message_control_character_cannot_forge_a_record(log_file: Path, char: str) -> None:
    logger.info(f"before{char}{FORGED}{char}after")
    text = _read(log_file)
    assert _record_starts(text) == 1
    _assert_no_raw_controls(text)
    assert "before" in text and "after" in text


ESCAPED = [
    *range(0x00, 0x09),
    *range(0x0B, 0x20),
    *range(0x7F, 0xA0),
    0x2028,
    0x2029,
    *range(0x202A, 0x202F),
    *range(0x2066, 0x206A),
]


@pytest.mark.parametrize("code", ESCAPED, ids=lambda code: f"U+{code:04X}")
def test_every_listed_character_is_escaped(log_file: Path, code: int) -> None:
    logger.info(f"a{chr(code)}b")
    text = _read(log_file)
    width = 2 if code < 256 else 4
    marker = f"\\{'x' if code < 256 else 'u'}{code:0{width}x}"
    assert text.endswith(f" - a{marker}b\n")


@pytest.mark.parametrize("char", ["\t", " ", "~", "\u00a0", "\u00a1", "\u00ff", "\u2027", "\u202f", "\u2065", "\u206a"])
def test_other_characters_are_kept(log_file: Path, char: str) -> None:
    logger.info(f"a{char}b")
    assert _read(log_file).endswith(f" - a{char}b\n")


def test_message_linefeed_continuation_is_indented(log_file: Path) -> None:
    logger.info("first\nsecond")
    lines = _read(log_file).rstrip("\n").split("\n")
    assert lines[1] == "    second"


def test_escape_is_visible_as_text(log_file: Path) -> None:
    logger.info("a\x1b[31mb")
    assert "a\\x1b[31mb" in _read(log_file)


def test_clean_message_is_unchanged(log_file: Path) -> None:
    logger.info("plain message, tab\tkept, unicode ação")
    text = _read(log_file)
    assert text.endswith(" - plain message, tab\tkept, unicode ação\n")


def test_braces_in_message_are_not_formatted(log_file: Path) -> None:
    logger.info("{} {name} {0}\n{x}")
    assert " - {} {name} {0}\n    {x}\n" in _read(log_file)


@pytest.mark.parametrize("char", ["\n", "\r", "\x0b", "\x1b", "\u2028"])
def test_exception_text_cannot_forge_a_record(log_file: Path, char: str) -> None:
    try:
        raise ValueError(f"bad{char}{FORGED}")
    except ValueError:
        logger.exception("failed")
    text = _read(log_file)
    assert _record_starts(text) == 1
    _assert_no_raw_controls(text)
    assert "ValueError: bad" in text


def test_exception_traceback_appears_once(log_file: Path) -> None:
    def inner() -> None:
        raise ValueError("boom")

    try:
        inner()
    except ValueError:
        logger.exception("failed")
    text = _read(log_file)
    assert text.count("Traceback (most recent call last)") == 1
    assert text.count("ValueError: boom") == 1
    assert "in inner" in text
    assert text.endswith("ValueError: boom\n")


def test_exception_does_not_render_local_variables(log_file: Path) -> None:
    try:
        secret = "hunter2-secret"
        raise ValueError(len(secret))
    except ValueError:
        logger.exception("failed")
    assert "hunter2-secret" not in _read(log_file)


def test_stdlib_logging_through_intercept_handler_is_escaped(log_file: Path) -> None:
    handler = logs.InterceptHandler()
    stdlib = logging.getLogger("test_logs_stdlib")
    stdlib.addHandler(handler)
    stdlib.propagate = False
    try:
        stdlib.warning("stdlib\n%s", FORGED)
    finally:
        stdlib.removeHandler(handler)
    text = _read(log_file)
    assert _record_starts(text) == 1


def test_init_logger_escapes_before_the_file_sink_exists(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(_name: str) -> Path:
        raise OSError("no log folder")

    monkeypatch.setattr(logs, "get_new_log_path", fail)
    logs.init_logger("test")
    try:
        logger.info(f"a\n{FORGED}")
        logger.complete()
    finally:
        logger.remove()
        logger.configure(patcher=lambda _record: None)
    err = capsys.readouterr().err
    assert _record_starts(err) == 1
