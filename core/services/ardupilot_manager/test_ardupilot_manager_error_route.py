# isort: skip_file
import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, MutableMapping, Tuple, Type
from unittest import mock

import pytest

_SERVICE_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _SERVICE_DIR)
# commonwealth is not installed in the 1.4 test env, so it is loaded by path
sys.path.append(str(Path(__file__).resolve().parents[2] / "libs" / "commonwealth"))
# Root pytest also collects the other services, whose top-level modules have the same names.
_MODULE_NAMES = ("fastapi_versioning",)
_saved = {module_name: sys.modules.get(module_name) for module_name in _MODULE_NAMES}
for module_name in _MODULE_NAMES:
    sys.modules.pop(module_name, None)

import autopilot_manager  # noqa: E402
from commonwealth.utils.apis import GenericErrorHandlingRoute  # noqa: E402
from commonwealth.utils.logs import exception_to_text  # noqa: E402
from fastapi import APIRouter, FastAPI, HTTPException  # noqa: E402
from fastapi.dependencies import utils as fastapi_dependencies_utils  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from loguru import logger  # noqa: E402

# The root test environment does not carry the service dependencies. The stubs keep the route_class argument.
try:
    import fastapi_versioning  # noqa: F401  # pylint: disable=unused-import
except ImportError:

    def _versioned_api_route(major: int = 1, minor: int = 0, route_class: Type[APIRoute] = APIRoute) -> Type[APIRoute]:
        class VersionedAPIRoute(route_class):  # type: ignore[valid-type, misc]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.endpoint._api_version = (major, minor)  # type: ignore[attr-defined]

        return VersionedAPIRoute

    sys.modules["fastapi_versioning"] = mock.Mock(
        versioned_api_route=_versioned_api_route, VersionedFastAPI=lambda app, **_kwargs: app
    )


def _load_router(version: str, name: str) -> Any:
    # Loaded by path because importing the `api` package would start the whole service.
    spec = importlib.util.spec_from_file_location(
        f"ardupilot_manager_{name}_router_{version}", Path(_SERVICE_DIR) / f"api/{version}/routers/{name}.py"
    )
    router = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(router)  # type: ignore[union-attr]
    return router


# The routers create an AutoPilotManager at import, which starts the whole manager.
# The index router declares UploadFile parameters, and FastAPI refuses them without python-multipart.
# FastAPI 0.105 checks with check_file_field and 0.125 with ensure_multipart_is_installed: patch both to load on each.
with mock.patch.object(autopilot_manager, "AutoPilotManager"), mock.patch.object(
    fastapi_dependencies_utils, "check_file_field", lambda *_: None, create=True
), mock.patch.object(fastapi_dependencies_utils, "ensure_multipart_is_installed", lambda *_: None, create=True):
    v1_endpoints = _load_router("v1", "endpoints")
    v1_index = _load_router("v1", "index")
    v2_index = _load_router("v2", "index")

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

ROUTERS = {
    "v1 endpoints": v1_endpoints.endpoints_router_v1,
    "v1 index": v1_index.index_router_v1,
    "v2 index": v2_index.index_router_v2,
}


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


def app_with_route(router: APIRouter, endpoint: Any) -> FastAPI:
    # A new router that takes the route class of the real one: the real routes need a running manager.
    test_router = APIRouter(route_class=router.route_class)
    test_router.get("/route")(endpoint)
    app = FastAPI()
    app.include_router(test_router)
    return app


@pytest.fixture(name="error_records")
def error_records_fixture() -> Iterator[List[Any]]:
    # init_logger sets this patcher in the service; the traceback text reaches record["message"] only with it.
    logger.configure(patcher=exception_to_text)
    records: List[Any] = []
    sink_id = logger.add(records.append, level="ERROR")
    yield records
    logger.remove(sink_id)
    logger.configure(patcher=lambda _record: None)


@pytest.mark.parametrize("router", ROUTERS.values(), ids=ROUTERS.keys())
def test_router_route_class_has_the_generic_error_route(router: APIRouter) -> None:
    assert GenericErrorHandlingRoute in router.route_class.__mro__


@pytest.mark.parametrize("router", ROUTERS.values(), ids=ROUTERS.keys())
def test_unexpected_error_in_a_route_is_logged_and_answers_500(router: APIRouter, error_records: List[Any]) -> None:
    async def failing_route() -> None:
        raise RuntimeError("boom")

    status_code, body = call(app_with_route(router, failing_route), "/route")

    assert (status_code, body) == (500, {"detail": "boom"})
    assert len(error_records) == 1
    assert "GET /route" in error_records[0].record["message"].splitlines()[0]
    assert "RuntimeError: boom" in error_records[0].record["message"]


@pytest.mark.parametrize("router", ROUTERS.values(), ids=ROUTERS.keys())
def test_unexpected_error_behind_the_wrapper_writes_one_error_record_that_names_the_route(
    router: APIRouter, error_records: List[Any]
) -> None:
    async def failing_route() -> None:
        raise RuntimeError("boom")

    status_code, body = call(app_with_route(router, v1_index.index_to_http_exception(failing_route)), "/route")

    assert (status_code, body) == (500, {"detail": "boom"})
    assert len(error_records) == 1
    assert "GET /route" in error_records[0].record["message"].splitlines()[0]
    assert "RuntimeError: boom" in error_records[0].record["message"]


@pytest.mark.parametrize("router", ROUTERS.values(), ids=ROUTERS.keys())
def test_expected_error_behind_the_wrapper_keeps_its_answer_and_writes_no_error_record(
    router: APIRouter, error_records: List[Any]
) -> None:
    async def missing_route() -> None:
        raise HTTPException(status_code=404, detail="no board")

    status_code, body = call(app_with_route(router, v1_index.index_to_http_exception(missing_route)), "/route")

    assert (status_code, body) == (404, {"detail": "no board"})
    assert not error_records
