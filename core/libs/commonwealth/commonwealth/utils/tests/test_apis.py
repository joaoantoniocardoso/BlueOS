import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List, MutableMapping, Tuple

import pytest
from fastapi import FastAPI, HTTPException
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import apis
from ..apis import GenericErrorHandlingRoute


async def chained_step() -> None:
    try:
        raise RuntimeError("inner")
    except RuntimeError as inner:
        raise ValueError("outer") from inner


def make_app() -> FastAPI:
    app = FastAPI()
    app.router.route_class = GenericErrorHandlingRoute

    @app.get("/http-error")
    async def http_500() -> None:
        raise HTTPException(status_code=500, detail="http boom")

    @app.get("/http-long-detail")
    async def http_long_detail() -> None:
        raise HTTPException(status_code=503, detail="first\nsecond " + "x" * 1_000_000)

    @app.get("/needs-number")
    async def needs_number(number: int) -> int:
        return number

    @app.get("/starlette-400")
    async def starlette_400() -> None:
        # Starlette raises this class itself, for example for a malformed multipart body.
        raise StarletteHTTPException(status_code=400, detail="bad body")

    @app.get("/starlette-503")
    async def starlette_503() -> None:
        raise StarletteHTTPException(status_code=503, detail="busy")

    @app.get("/http-missing")
    async def http_404() -> None:
        raise HTTPException(status_code=404, detail="not here")

    @app.get("/unhandled")
    async def unhandled() -> None:
        raise RuntimeError("boom")

    @app.get("/unhandled-twin")
    async def unhandled_twin() -> None:
        raise RuntimeError("boom")

    reasons = iter(["first reason", "second reason", "second reason"])

    @app.get("/flaky")
    async def flaky() -> None:
        raise RuntimeError(next(reasons))

    @app.get("/chained")
    async def chained() -> None:
        await chained_step()

    return app


# Hand-rolled ASGI call: httpx (TestClient) is not a workspace dependency.
def call(app: FastAPI, path: str) -> Tuple[int, Dict[str, Any]]:
    sent: List[MutableMapping[str, Any]] = []

    async def receive() -> Dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "server": ("test", 80),
        "client": ("test", 1),
        "scheme": "http",
        "http_version": "1.1",
        "root_path": "",
        "app": app,
    }
    asyncio.run(app(scope, receive, send))
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], json.loads(body)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(name="clock", autouse=True)
def clock_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(apis, "time", SimpleNamespace(monotonic=clock.monotonic), raising=False)
    monkeypatch.setattr(apis, "_logged_errors", {}, raising=False)
    return clock


def test_first_log_line_names_route_status_and_detail(records: List[Any]) -> None:
    call(make_app(), "/http-error")

    first_line = records[0].splitlines()[0]
    assert "GET /http-error" in first_line
    assert "500" in first_line
    assert "http boom" in first_line
    assert "HTTPException" in records[0]


def test_first_log_line_keeps_the_detail_short_and_on_one_line(records: List[Any]) -> None:
    call(make_app(), "/http-long-detail")

    first_line = records[0].splitlines()[0]
    assert "GET /http-long-detail" in first_line
    assert "first" in first_line
    assert len(first_line) < 500


def test_unhandled_error_writes_one_error_record(records: List[Any]) -> None:
    call(make_app(), "/unhandled")

    assert len(records) == 1
    assert records[0].record["level"].name == "ERROR"
    assert "RuntimeError: boom" in records[0]


def test_chained_error_log_has_the_whole_chain(records: List[Any]) -> None:
    call(make_app(), "/chained")

    assert "ValueError: outer" in records[0]
    assert "RuntimeError: inner" in records[0]


@pytest.mark.parametrize(
    "path,expected_status", [("/http-missing", 404), ("/starlette-400", 400), ("/needs-number", 422)]
)
def test_expected_errors_are_not_logged(records: List[Any], path: str, expected_status: int) -> None:
    status, _ = call(make_app(), path)

    assert status == expected_status
    assert not records


def test_starlette_http_exception_503_is_logged(records: List[Any]) -> None:
    call(make_app(), "/starlette-503")

    assert "GET /starlette-503" in records[0].splitlines()[0]


@pytest.mark.parametrize(
    "path,expected_status,expected_body",
    [
        ("/http-error", 500, {"detail": "http boom"}),
        ("/http-missing", 404, {"detail": "not here"}),
        ("/starlette-400", 400, {"detail": "bad body"}),
        ("/starlette-503", 503, {"detail": "busy"}),
        ("/unhandled", 500, {"detail": "boom"}),
        ("/chained", 500, {"detail": "outer inner"}),
    ],
)
def test_answers_keep_status_and_detail(path: str, expected_status: int, expected_body: Dict[str, Any]) -> None:
    assert call(make_app(), path) == (expected_status, expected_body)


def test_repeated_error_logs_the_traceback_once_and_a_short_line_after(records: List[Any]) -> None:
    app = make_app()
    for _ in range(3):
        assert call(app, "/unhandled") == (500, {"detail": "boom"})

    assert len(records) == 3
    assert "Traceback" in records[0]
    for repeat in records[1:]:
        assert "Traceback" not in repeat
        assert len(repeat.splitlines()) == 1
        assert "GET /unhandled" in repeat
        assert "RuntimeError" in repeat


def test_repeated_http_exception_500_logs_a_short_line(records: List[Any]) -> None:
    app = make_app()
    call(app, "/http-error")
    call(app, "/http-error")

    assert "Traceback" in records[0]
    assert "Traceback" not in records[1]
    assert "GET /http-error" in records[1]
    assert "http boom" in records[1]


def test_error_logs_the_traceback_again_after_the_window(records: List[Any], clock: FakeClock) -> None:
    app = make_app()
    call(app, "/unhandled")
    clock.now += 61
    call(app, "/unhandled")

    assert "Traceback" in records[0]
    assert "Traceback" in records[1]


def test_distinct_errors_each_log_their_traceback(records: List[Any]) -> None:
    app = make_app()
    call(app, "/unhandled")
    call(app, "/chained")
    call(app, "/http-error")

    assert len(records) == 3
    assert all("Traceback" in record for record in records)


def test_same_error_on_another_path_logs_its_own_traceback(records: List[Any]) -> None:
    app = make_app()
    call(app, "/unhandled")
    call(app, "/unhandled-twin")

    assert "Traceback" in records[1]
    assert "GET /unhandled-twin" in records[1]


def test_expired_errors_are_forgotten(clock: FakeClock) -> None:
    app = make_app()
    call(app, "/unhandled")
    call(app, "/chained")
    clock.now += 61
    call(app, "/http-error")

    assert len(apis._logged_errors) == 1  # pylint: disable=protected-access


def test_log_origin_is_the_route_handler(records: List[Any]) -> None:
    call(make_app(), "/unhandled")

    assert records[0].record["name"] == "commonwealth.utils.apis"
    assert records[0].record["function"] == "custom_route_handler"


def test_new_error_on_the_same_path_logs_its_own_traceback(records: List[Any]) -> None:
    app = make_app()
    for _ in range(3):
        call(app, "/flaky")

    assert "Traceback" in records[0] and "first reason" in records[0]
    assert "Traceback" in records[1] and "second reason" in records[1]
    assert "Traceback" not in records[2]
