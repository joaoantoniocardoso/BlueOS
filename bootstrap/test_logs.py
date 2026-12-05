from io import StringIO

from loguru import logger

from bootstrap.logs import sanitize_record


def test_sanitize_record_escapes_controls_and_indents_continuation_lines() -> None:
    sink = StringIO()
    logger.remove()
    logger.configure(patcher=sanitize_record)
    logger.add(sink, format="{message}")
    try:
        logger.info("a\x1b[31m\u2028\nforged")
        try:
            raise ValueError("bad\nforged")
        except ValueError:
            logger.exception("failed")
    finally:
        logger.remove()
        logger.configure(patcher=lambda _record: None)
    output = sink.getvalue()
    assert output.startswith("a\\x1b[31m\\u2028\n    forged\nfailed\n    Traceback")
    assert "    ValueError: bad\n    forged\n" in output
    assert [c for c in output if not c.isprintable() and c != "\n"] == []
