import re
import traceback
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from loguru import Record

# Copy of commonwealth.utils.logs.sanitize_record: the bootstrap image does not ship commonwealth.
# Control characters, DEL, C1, line and paragraph separators and bidirectional overrides. LF is kept (the next
# lines are indented) and TAB is harmless.
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def _escape(match: "re.Match[str]") -> str:
    code = ord(match.group())
    return f"\\x{code:02x}" if code < 256 else f"\\u{code:04x}"


def sanitize_record(record: "Record") -> None:
    """Keep outside text from forging a log line: escape control characters and indent each line after the first.

    The traceback is rendered here as plain text, so its exception text is escaped too. It also drops the variable
    values that loguru prints with `diagnose` and leaves no exception object to pickle for the enqueued sink.
    """
    message = record["message"]
    exception = record["exception"]
    if exception is not None:
        message += "\n" + "".join(traceback.format_exception(*exception)).rstrip("\n")
        record["exception"] = None
    if not message.isprintable():
        message = _CONTROLS.sub(_escape, message).replace("\n", "\n    ")
    record["message"] = message
