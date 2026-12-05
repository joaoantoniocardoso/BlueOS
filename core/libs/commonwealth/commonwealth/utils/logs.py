import logging
import re
import sys
import traceback
from datetime import datetime, timezone
from logging import LogRecord
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any, Optional, TextIO, Union

from loguru import logger

if TYPE_CHECKING:
    from loguru import Record

# ISO 8601 UTC (e.g. 2026-08-11T19:15:00.123Z), with loguru's default colors.
# Tags are stripped automatically when the sink is not a terminal.
ISO8601_LOG_FORMAT = (
    "<green>{time:YYYY-MM-DDTHH:mm:ss.SSS!UTC}Z</green> | <level>{level:<8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>"
)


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


class LogRotator:
    def __init__(self, period_seconds: int):
        self._last_time = datetime.now(timezone.utc)
        self._period_seconds = period_seconds

    def should_rotate(self, message: Any, _file: TextIO) -> bool:
        if (message.record["time"] - self._last_time).total_seconds() > self._period_seconds:
            self._last_time = datetime.now(timezone.utc)
            return True
        return False


class InterceptHandler(logging.Handler):
    def emit(self, record: LogRecord) -> None:
        # Get corresponding Loguru level if it exists
        level: Union[int, str]
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        # Find caller from where originated the logged message
        frame: Optional[FrameType]
        frame, depth = logging.currentframe(), 2
        while frame and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


def get_new_log_path(service_name: str) -> Path:
    """Get default Path to a new log for a given service."""
    # Prevent problematic service names
    if service_name == "":
        raise ValueError("Service name cannot be empty")
    if "/" in service_name:
        raise ValueError("Service name cannot contain forward slash character ('/').")
    if "." in service_name:
        raise ValueError("Service name cannot contain extension-separation character ('.').")

    # Create folder for service logs if it doesn't exist yet
    default_log_folder = Path("/var/logs/blueos/services")
    service_log_folder = default_log_folder.joinpath(service_name)
    service_log_folder.mkdir(parents=True, exist_ok=True)

    # Returned log path are service-specific and store datetime information
    # ISO 8601 basic format, since the extended one is not filename friendly
    datetime_now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return service_log_folder.joinpath(f"logfile_{datetime_now}.log")


def init_logger(service_name: str) -> None:
    try:
        logger.remove()
        logger.configure(patcher=sanitize_record)
        logger.add(sys.stderr, format=ISO8601_LOG_FORMAT, enqueue=True)
        logger.add(get_new_log_path(service_name), rotation="10 MB", format=ISO8601_LOG_FORMAT)
    except Exception as e:
        print(f"Error: unable to set logging path: {e}")


def stack_trace_message(error: BaseException) -> str:
    """Get string containing joined messages from all exceptions in stack trace, beginning with the most recent one."""
    message = str(error)
    sub_error = error.__cause__
    while sub_error is not None:
        message = f"{message} {sub_error}"
        sub_error = sub_error.__cause__
    return message
