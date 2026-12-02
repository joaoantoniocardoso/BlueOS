# isort: skip_file
"""Tests of the settings, clock, ASGI and import helpers of test_fakes.py."""
import asyncio
import email
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import appdirs
import pytest
from aiohttp import web
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from test_fakes import (
    SERVICE_NAME,
    AsgiResponse,
    Extension,
    FakeSleep,
    Job,
    JobMethod,
    JobsManager,
    Manager,
    ManifestManager,
    asgi_call,
    install_fastapi_versioning_stub,
    isolate_state,
    make_image_tar,
    settings_guard,
)

# pylint: disable=unused-import
from test_fakes import fixture_fake_sleep, fixture_isolated_settings, fixture_settings_guard  # noqa: F401

# pylint: enable=unused-import

pytestmark = pytest.mark.asyncio


def test_isolated_settings_live_under_tmp_path_for_every_manager(tmp_path: Path, isolated_settings: Manager) -> None:
    assert isolated_settings.settings_file_path().parent == tmp_path / SERVICE_NAME
    assert Extension._manager is isolated_settings and ManifestManager._manager is isolated_settings
    assert Extension._settings is isolated_settings.settings
    assert os.environ["HOME"] == str(tmp_path)
    ManifestManager.instance()
    saved = json.loads(isolated_settings.settings_file_path().read_text())
    assert [m["identifier"] for m in saved["manifests"]] == ["bluerobotics-production"]
    # A Manager that kraken builds later, as `Kraken()` does, finds the temporary folder too
    assert Path(appdirs.user_config_dir(SERVICE_NAME)) == tmp_path / "xdg" / SERVICE_NAME


def test_isolated_state_is_empty_inside_and_restored_after(tmp_path: Path) -> None:
    Extension.locked_entries["outer"] = True
    JobsManager.add(Job(id="outer", route="r", method=JobMethod.GET, body=None))
    patch = pytest.MonkeyPatch()
    try:
        isolate_state(tmp_path, patch)
        inside = (
            Extension.locked_entries,
            Extension.start_attempts,
            Extension.temp_extension_activity,
            JobsManager.get(),
            ManifestManager._instance,
        )
        assert inside == ({}, {}, {}, [], None)
        Extension.lock("inner")
        JobsManager.add(Job(id="inner", route="r", method=JobMethod.GET, body=None))
        patch.undo()
        assert (list(Extension.locked_entries), [job.id for job in JobsManager.get()]) == (["outer"], ["outer"])
    finally:
        patch.undo()
        Extension.locked_entries.pop("outer", None)
        JobsManager.delete("outer")


@pytest.mark.usefixtures("isolated_settings")
def test_isolated_state_forgets_cached_manifests(tmp_path: Path) -> None:
    hits: List[str] = []

    async def serve(_: web.Request) -> web.Response:
        hits.append("hit")
        return web.json_response([])

    web_app = web.Application()
    web_app.router.add_get("/manifest.json", serve)
    runner = web.AppRunner(web_app)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, "127.0.0.1", 0)
    loop.run_until_complete(site.start())
    try:
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/manifest.json"  # type: ignore[union-attr]
        manager = ManifestManager.instance()
        for _ in range(2):
            loop.run_until_complete(manager._fetch_manifest_data(url))
        assert len(hits) == 1
        with pytest.MonkeyPatch.context() as patch:
            isolate_state(tmp_path / "second", patch)
            loop.run_until_complete(manager._fetch_manifest_data(url))
        assert len(hits) == 2
    finally:
        loop.run_until_complete(runner.cleanup())
        loop.close()


def test_isolated_state_resets_every_container_that_a_class_keeps(tmp_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ManifestManager, "added_later", {"key": 1}, raising=False)
        patch.setattr(Extension, "added_set", {"key"}, raising=False)
        patch.setattr(JobsManager, "added_list", ["key"], raising=False)
        isolate_state(tmp_path, patch)
        state = (ManifestManager.added_later, Extension.added_set, JobsManager.added_list)  # type: ignore[attr-defined]
        assert state == ({}, set(), [])


def test_settings_guard_fails_when_the_user_folder_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    folder = tmp_path / SERVICE_NAME
    folder.mkdir()
    existing = folder / "settings-2.json"
    existing.write_text("{}")
    with settings_guard():
        pass
    cases: Dict[str, Any] = {
        "new file": lambda: (folder / "new.json").write_text("{}"),
        "changed file": lambda: existing.write_text('{"a": 1}'),
        "removed file": existing.unlink,
    }
    for change in cases.values():
        with pytest.raises(AssertionError, match="wrote in"):
            with settings_guard():
                change()
        existing.write_text("{}")
        (folder / "new.json").unlink(missing_ok=True)


async def test_fake_sleep_ends_a_real_loop_and_records_the_delays(fake_sleep: FakeSleep) -> None:
    jobs = JobsManager()
    fake_sleep.hooks[3] = lambda: setattr(jobs, "is_running", False)
    await jobs.start()
    assert fake_sleep.delays == [1, 1, 1]
    assert await fake_sleep(0.5, result="value") == "value"
    assert fake_sleep.delays == [1, 1, 1, 0.5]


@pytest.mark.parametrize("delay", [0, 30])
async def test_fake_sleep_lets_other_tasks_run_without_waiting(fake_sleep: FakeSleep, delay: float) -> None:
    done: List[str] = []

    async def other() -> None:
        done.append("ran")

    task = asyncio.ensure_future(other())
    await fake_sleep(delay)
    assert done == ["ran"]
    await task
    await asyncio.wait_for(fake_sleep(delay), 0.5)  # a real sleep of 30 s, or of 1 s for a zero, would time out


async def test_fake_sleep_passes_a_zero_delay_through_without_counting_it(fake_sleep: FakeSleep) -> None:
    await asyncio.sleep(0)
    assert await fake_sleep(0, result="x") == "x"
    fake_sleep.hooks[1] = lambda: fake_sleep.delays.append(-1)
    await asyncio.sleep(2)
    assert fake_sleep.delays == [2, -1]


class Item(BaseModel):
    name: str


kraken_app = FastAPI()


@kraken_app.get("/items/{item_id}")
def get_item(item_id: int, q: str = "none") -> Dict[str, Any]:
    return {"id": item_id, "q": q}


@kraken_app.post("/items")
def create_item(item: Item) -> Dict[str, str]:
    return {"name": item.name}


@kraken_app.get("/stream")
async def stream() -> StreamingResponse:
    async def chunks() -> Any:
        for part in (b"a", b"b", b"c"):
            yield part

    return StreamingResponse(chunks())


@kraken_app.post("/type")
async def content_type(request: Request) -> Dict[str, Any]:
    return {"type": request.headers.get("content-type"), "length": len(await request.body())}


@kraken_app.post("/echo")
async def echo(request: Request) -> Response:
    return Response(await request.body(), media_type=request.headers["content-type"])


@kraken_app.get("/missing")
def missing() -> None:
    raise HTTPException(404, "nope")


@kraken_app.get("/boom")
def boom() -> None:
    raise RuntimeError("boom")


async def test_asgi_call_runs_routing_validation_and_serialization() -> None:
    ok = await asgi_call(kraken_app, "get", "/items/7?q=x%20y")
    assert (ok.status, ok.json(), ok.headers["content-type"]) == (200, {"id": 7, "q": "x y"}, "application/json")
    assert (await asgi_call(kraken_app, "GET", "/items/seven")).status == 422
    assert (await asgi_call(kraken_app, "POST", "/items", json={"name": "n"})).json() == {"name": "n"}
    assert (await asgi_call(kraken_app, "POST", "/items", json={"other": 1})).status == 422
    typed = (await asgi_call(kraken_app, "POST", "/type", json={"a": 1})).json()
    assert typed == {"type": "application/json", "length": len('{"a": 1}')}
    assert (await asgi_call(kraken_app, "POST", "/type")).json() == {"type": None, "length": 0}
    assert (await asgi_call(kraken_app, "GET", "/nowhere")).status == 404
    gone = await asgi_call(kraken_app, "GET", "/missing")
    assert (gone.status, gone.json()) == (404, {"detail": "nope"})


async def test_asgi_call_returns_a_whole_streaming_body_and_raises_server_errors() -> None:
    assert (await asgi_call(kraken_app, "GET", "/stream")).body == b"abc"
    with pytest.raises(RuntimeError, match="boom"):
        await asgi_call(kraken_app, "GET", "/boom")


async def test_asgi_call_sends_files_as_multipart_form_data() -> None:
    files: Dict[str, Tuple[str, bytes]] = {"file": ("a.tar", b"\x00\x01data"), "other": ("b.txt", b"text")}
    response: AsgiResponse = await asgi_call(kraken_app, "POST", "/echo", files=files)
    message = email.message_from_bytes(
        b"Content-Type: " + response.headers["content-type"].encode() + b"\r\n\r\n" + response.body
    )
    parts = [(p.get_param("name", header="content-disposition"), p.get_filename(), p.get_payload(decode=True)) for p in message.get_payload()]  # type: ignore[union-attr]
    assert parts == [("file", "a.tar", b"\x00\x01data"), ("other", "b.txt", b"text")]
    assert response.body.endswith(b"\r\n--kraken-test-boundary--\r\n")


def test_the_versioning_stub_replaces_only_a_missing_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "fastapi_versioning", None)
    install_fastapi_versioning_stub()
    assert sys.modules["fastapi_versioning"].versioned_api_route(1, 0) is APIRoute
    present = object()
    monkeypatch.setitem(sys.modules, "fastapi_versioning", present)
    install_fastapi_versioning_stub()
    assert sys.modules["fastapi_versioning"] is present


def test_image_tar_is_a_docker_save_archive_with_an_empty_layer() -> None:
    with tarfile.open(fileobj=io.BytesIO(make_image_tar("a/b:1", {"k": "v"}, "arm"))) as archive:
        files = {m.name: archive.extractfile(m).read() for m in archive.getmembers()}  # type: ignore[union-attr]
    manifest = json.loads(files["manifest.json"])
    config = json.loads(files[manifest[0]["Config"]])
    assert (manifest[0]["RepoTags"], manifest[0]["Layers"]) == (["a/b:1"], ["layer.tar"])
    assert (config["architecture"], config["config"]["Labels"], config["os"]) == ("arm", {"k": "v"}, "linux")
    with tarfile.open(fileobj=io.BytesIO(files["layer.tar"])) as layer:
        assert layer.getmembers() == []


def test_importing_the_fakes_leaves_no_kraken_top_level_module_behind() -> None:
    kraken_dir = str(Path(__file__).resolve().parent)
    for name in ("config", "settings", "utils"):
        module = sys.modules.get(name)
        assert module is None or not str(getattr(module, "__file__", "")).startswith(kraken_dir), name


def child_env(**extra: str) -> Dict[str, str]:
    """The environment of a child process. pytest-cov puts COV_CORE_* in it, and a child that inherits them writes
    line data into the coverage file of the parent, which then fails to combine it with the branch data."""
    kept = {key: value for key, value in os.environ.items() if not key.startswith(("COV_CORE", "COVERAGE"))}
    return {**kept, **extra}


def test_importing_the_fakes_next_to_the_modules_of_another_service_keeps_both() -> None:
    # Root pytest collects every service, and each has a top-level config, settings and utils module
    kraken_dir = Path(__file__).resolve().parent
    script = (
        "import importlib.util, sys, types\n"
        "stubs = {name: types.ModuleType(name) for name in ('config', 'settings', 'utils')}\n"
        "sys.modules.update(stubs)\n"
        f"spec = importlib.util.spec_from_file_location('test_fakes', {str(kraken_dir / 'test_fakes.py')!r})\n"
        "fakes = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(fakes)\n"
        "assert fakes.SERVICE_NAME == 'kraken'\n"
        "assert all(sys.modules[name] is stub for name, stub in stubs.items())\n"
        "assert 'harbor' in sys.modules and 'extension.extension' in sys.modules\n"
    )
    path = os.pathsep.join(entry for entry in sys.path if entry and Path(entry).resolve() != kraken_dir)
    run = subprocess.run(
        [sys.executable, "-c", script],
        cwd=kraken_dir.parent,
        env=child_env(PYTHONPATH=path),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (run.returncode, run.stderr.splitlines()[-1:] if run.returncode else []) == (0, [])


INNER_TESTS = """
import pathlib

import appdirs
import pytest

from test_fakes import fixture_fake_docker, fixture_settings_guard  # noqa: F401  # pylint: disable=unused-import

pytestmark = pytest.mark.asyncio


async def test_leaks_a_client(fake_docker):
    fake_docker.client()


async def test_closes_its_client(fake_docker):
    await fake_docker.client().close()


def test_writes_the_user_config():
    folder = pathlib.Path(appdirs.user_config_dir("kraken"))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "settings-2.json").write_text("{}")


def test_writes_nothing():
    pass
"""


def test_the_fixtures_error_a_test_that_leaks_a_client_or_writes_the_user_config(tmp_path: Path) -> None:
    (tmp_path / "test_inner.py").write_text(INNER_TESTS)
    env = child_env(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        PYTHONPATH=os.pathsep.join(path for path in sys.path if path),
    )
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", "/dev/null", "-p", "no:cacheprovider", "-rA", "-q", "test_inner.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    verdicts = {
        line.split("::")[1].split(" ")[0]: line.split(" ")[0]
        for line in run.stdout.splitlines()
        if line.startswith(("PASSED", "FAILED", "ERROR")) and "::" in line
    }
    assert verdicts == {
        "test_leaks_a_client": "ERROR",
        "test_closes_its_client": "PASSED",
        "test_writes_the_user_config": "ERROR",
        "test_writes_nothing": "PASSED",
    }, run.stdout
    assert "never closed" in run.stdout and "the test wrote in" in run.stdout
