# isort: skip_file
"""Shared fakes for the kraken tests. Fakes sit only at the process boundary: the aiodocker client, the clock, the
settings folder and the HTTP transport. A test module that uses them imports the fixtures by name, for example
`from test_fakes import fixture_fake_docker  # pylint: disable=unused-import`.
The test_fakes_*.py files test these fakes. test_fakes_docker.py also runs the same scenario on a real daemon."""
import asyncio
import copy
import hashlib
import io
import json as jsonlib
import re
import sys
import tarfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock
from urllib.parse import unquote

import appdirs
import pytest

_KRAKEN_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _KRAKEN_DIR)
# Root pytest also collects the other services, whose top-level `config` and
# `settings` modules would otherwise be the ones imported here.
_saved = {module_name: sys.modules.get(module_name) for module_name in ("config", "settings", "utils")}
for module_name in _saved:
    sys.modules.pop(module_name, None)

from aiodocker.exceptions import DockerError  # noqa: E402
from commonwealth.settings.manager import Manager  # noqa: E402
from config import SERVICE_NAME  # noqa: E402

# Taken from the module that uses them: a full folder run can hold two copies of `settings`
from extension.extension import Extension, ExtensionSettings, SettingsV2  # type: ignore[attr-defined]  # noqa: E402
from jobs import JobsManager  # noqa: E402
from jobs.models import Job, JobMethod  # noqa: E402
from manifest import ManifestManager  # noqa: E402
from manifest.manifest import ManifestSettings  # type: ignore[attr-defined]  # noqa: E402

for module_name, module in _saved.items():
    if module is not None:
        sys.modules[module_name] = module
    else:
        sys.modules.pop(module_name, None)

# Kraken names that the tests of the fakes need. A test file imports them from here and imports no kraken module of
# its own: a second import of `settings` would give classes that differ from the ones that kraken uses, so that a test file imports no kraken module of its own
__all__ = [
    "Extension",
    "ExtensionSettings",
    "Job",
    "JobMethod",
    "JobsManager",
    "Manager",
    "ManifestManager",
    "ManifestSettings",
    "SERVICE_NAME",
    "SettingsV2",
]
ZERO_TIME = "0001-01-01T00:00:00Z"
NAME_RULE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+")
PATH_RULE = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*")
HOST_RULE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?(?::[0-9]+)?")
TAG_RULE = re.compile(r"[\w][\w.-]{0,127}")
STATES = ("created", "restarting", "running", "removing", "paused", "exited", "dead")

_REAL_SLEEP = asyncio.sleep


def docker_error(status: int, message: str) -> DockerError:
    return DockerError(status, {"message": message})  # type: ignore[no-untyped-call]


def make_image_tar(ref: str, labels: Optional[Dict[str, str]] = None, arch: str = "amd64") -> bytes:
    """A `docker load` tarball with one empty layer: the daemon accepts it, but no container can run from it."""
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w"):
        pass
    config = jsonlib.dumps(
        {
            "architecture": arch,
            "os": "linux",
            "config": {"Labels": labels or {}},
            "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer.getvalue()).hexdigest()]},
        }
    ).encode()
    manifest = jsonlib.dumps([{"Config": "config.json", "RepoTags": [ref], "Layers": ["layer.tar"]}]).encode()
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, data in (("config.json", config), ("layer.tar", layer.getvalue()), ("manifest.json", manifest)):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _full_ref(name: str) -> str:
    bare = "@" in name or ":" in name.rpartition("/")[2] or name.startswith("sha256:")
    return name if bare else f"{name}:latest"


def _check_name(name: str) -> None:
    if not NAME_RULE.fullmatch(name.removeprefix("/")):
        raise docker_error(400, f"Invalid container name ({name}), only [a-zA-Z0-9][a-zA-Z0-9_.-] are allowed")


def _check_ref(ref: str) -> None:
    repo, _, tag = ref.rpartition(":") if ":" in ref.rpartition("/")[2] else (ref, "", "")
    host, slash, path = repo.partition("/")
    has_host = bool(slash) and ("." in host or ":" in host or host == "localhost")
    valid = HOST_RULE.fullmatch(host) and PATH_RULE.fullmatch(path) if has_host else PATH_RULE.fullmatch(repo)
    if not valid or (tag and not TAG_RULE.fullmatch(tag)):
        raise docker_error(400, f"invalid reference format: {ref}")


def _public_image(image: Dict[str, Any]) -> Dict[str, Any]:
    """A copy, as the daemon sends it: its reference lists are sorted."""
    data = copy.deepcopy(image)
    data["RepoTags"], data["RepoDigests"] = sorted(data["RepoTags"]), sorted(data["RepoDigests"])
    return data


@dataclass
class _Box:  # pylint: disable=too-many-instance-attributes
    """A container of the fake daemon: what `containers/<id>/json` reports plus what a test can seed."""

    id: str
    name: str
    config: Dict[str, Any]
    image_id: str
    exits_after_start: bool = False
    state: str = "created"
    exit_code: int = 0
    size_root_fs: int = 0
    created: str = ZERO_TIME
    started_at: str = ZERO_TIME
    finished_at: str = ZERO_TIME
    log_lines: List[str] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def running(self) -> bool:
        return self.state == "running"

    def inspect(self, size: bool) -> Dict[str, Any]:
        state = {
            "Status": self.state,
            "Running": self.running,
            "ExitCode": self.exit_code,
            "StartedAt": self.started_at,
            "FinishedAt": self.finished_at,
        }
        data: Dict[str, Any] = {
            "Id": self.id,
            "Created": self.created,
            "Name": "/" + self.name,
            "Image": self.image_id,
            "Config": copy.deepcopy(self.config),
            "HostConfig": copy.deepcopy(self.config.get("HostConfig", {})),
            "Mounts": [],
            "State": state,
        }
        if size:
            data["SizeRootFs"] = self.size_root_fs
        return data

    def summary(self) -> Dict[str, Any]:
        text = {"created": "Created", "running": "Up 1 second"}.get(
            self.state, f"Exited ({self.exit_code}) 1 second ago"
        )
        return {
            "Id": self.id,
            "Names": ["/" + self.name],
            "Image": self.config["Image"],
            "ImageID": self.image_id,
            "State": self.state,
            "Status": text,
            "Labels": dict(self.config.get("Labels") or {}),
        }


class FakeDaemon:  # pylint: disable=too-many-instance-attributes
    """The state behind every FakeDocker client: kraken opens a new client per call, the daemon outlives them.

    `errors` maps an API name ("images.pull", "container.start") to an exception that every call of it raises.
    `calls` records every API call as (name, args, kwargs). `registry` holds the images that a pull can fetch.
    `now` is the time that the daemon writes into `Created`, `StartedAt` and `FinishedAt`.
    Limits: no networks or volumes, no image layers, no real process in a container (a stop leaves the exit code
    that a test seeded, 0 by default, where a real `sleep` gives 137), a stats payload with only the name, the Id
    and what a test seeds (RT-5: use a recorded payload), an image `Created` that is an int where `inspect` sends
    a string, an inspect payload that echoes the create request, no checks of
    environment or port settings, and a pull key is the `fromImage` text that kraken sends.
    """

    def __init__(self) -> None:
        self.images: List[Dict[str, Any]] = []
        self.boxes: List[_Box] = []
        self.registry: Dict[str, Dict[str, Any]] = {}
        self.errors: Dict[str, Exception] = {}
        self.calls: List[Tuple[str, Tuple[Any, ...], Dict[str, Any]]] = []
        self.clients: List[FakeDocker] = []
        self.now = "2026-01-01T00:00:00Z"
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _id(self) -> str:
        return hashlib.sha256(str(self._next()).encode()).hexdigest()

    def client(self, session: Any = None) -> "FakeDocker":
        return FakeDocker(self, session)

    def assert_all_clients_closed(self) -> None:
        assert all(client.closed for client in self.clients), "a Docker client was opened and never closed"

    def add_image(self, ref: str, labels: Optional[Dict[str, str]] = None, digest: Optional[str] = None) -> str:
        """A local image. Returns its Id."""
        ref = _full_ref(ref)
        repo = ref.rsplit(":", 1)[0]
        image: Dict[str, Any] = {
            "Id": "sha256:" + self._id(),
            "RepoTags": [ref],
            "RepoDigests": [f"{repo}@{digest}"] if digest else [],
            "Created": self._seq,
            "Config": {"Labels": labels or {}, "Cmd": ["/bin/sh"]},
        }
        for other in self.images:
            if ref in other["RepoTags"]:
                other["RepoTags"].remove(ref)
        self.images.append(image)
        return str(image["Id"])

    def publish(self, ref: str, labels: Optional[Dict[str, str]] = None, digest: Optional[str] = None) -> None:
        """An image that a pull of `ref` fetches."""
        self.registry[_full_ref(ref)] = {"labels": labels, "digest": digest or "sha256:" + self._id()}

    def seed_exit(self, name: str, log_lines: List[str]) -> None:
        """The container ends on its own right after start, with these log lines."""
        box = self.find_box(name)
        box.log_lines, box.exits_after_start = log_lines, True

    def find_image(self, name: str) -> Dict[str, Any]:
        ref = _full_ref(name)
        for image in reversed(self.images):
            if name in (image["Id"], image["Id"][7:]) or ref in image["RepoTags"] + image["RepoDigests"]:
                return image
        raise docker_error(404, f"No such image: {name}")

    def find_box(self, name: str) -> _Box:
        for box in self.boxes:
            if name in (box.name, box.id) or (len(name) >= 12 and box.id.startswith(name)):
                return box
        raise docker_error(404, f"No such container: {name}")

    def stop_box(self, box: _Box) -> None:
        box.state, box.finished_at = "exited", self.now
        box.stopped.set()


class FakeDocker:
    """An in-memory stand-in for aiodocker 0.21.0 `Docker`, for the calls kraken makes.
    Each method follows the real one. A method the real client does not have, an argument it does not take and
    a call after `close()` all fail here too. test_fakes_docker.py pins the behavior of each call."""

    def __init__(self, daemon: FakeDaemon, session: Any = None) -> None:
        self.daemon = daemon
        self.session = session
        self.connector = None
        self.closed = False
        self.containers = FakeContainers(self)
        self.images = FakeImages(self)
        daemon.clients.append(self)

    def call(self, api: str, /, *args: Any, **kwargs: Any) -> None:
        if self.closed:
            raise RuntimeError("Session is closed")
        self.daemon.calls.append((api, args, kwargs))
        if api in self.daemon.errors:
            raise self.daemon.errors[api]

    async def close(self) -> None:
        self.closed = True
        if hasattr(self.session, "close"):
            await self.session.close()


class FakeContainer:
    """aiodocker `DockerContainer`: `show()` replaces the data that `container[key]` reads."""

    def __init__(self, client: FakeDocker, key: str, data: Dict[str, Any]) -> None:
        self._client = client
        self._key = key
        self._container = data
        self.id = data.get("Id", data.get("id"))

    def __getitem__(self, key: str) -> Any:
        return self._container[key]

    def _box(self, api: str, **kwargs: Any) -> _Box:
        self._client.call(api, **kwargs)
        return self._client.daemon.find_box(self._key)

    async def show(self, *, size: Any = None) -> Dict[str, Any]:
        self._container = self._box("container.show", size=size).inspect(bool(size))
        return self._container

    async def start(self) -> None:
        box = self._box("container.start")
        if not box.running:  # a container that already runs answers 304, which aiodocker does not treat as an error
            box.state, box.stopped = "running", asyncio.Event()
            box.started_at, box.finished_at = self._client.daemon.now, ZERO_TIME
            if box.exits_after_start:
                self._client.daemon.stop_box(box)

    async def stop(self, *, t: Optional[int] = None) -> None:
        box = self._box("container.stop", t=t)
        if box.running:
            self._client.daemon.stop_box(box)

    async def wait(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        box = self._box("container.wait", timeout=timeout)
        if box.running:
            await asyncio.wait_for(box.stopped.wait(), timeout)
        return {"StatusCode": box.exit_code}

    async def delete(self, *, force: bool = False) -> None:
        box = self._box("container.delete", force=force)
        if box.running and not force:
            raise docker_error(409, f"You cannot remove a running container {box.id}. Stop it before removal")
        self._client.daemon.stop_box(box)
        self._client.daemon.boxes.remove(box)

    async def rename(self, newname: str) -> None:
        box = self._box("container.rename", newname=newname)
        _check_name(newname)
        if any(other.name == newname for other in self._client.daemon.boxes):
            raise docker_error(409, f'Conflict. The container name "/{newname}" is already in use')
        box.name = newname

    def log(self, *, stdout: bool = False, stderr: bool = False, follow: bool = False, stream: bool = False) -> Any:
        del stream  # a query parameter that the daemon ignores for a log read
        if stdout is False and stderr is False:
            raise TypeError("Need one of stdout or stderr")
        return self._log_stream() if follow else self._log_list()

    async def _log_list(self) -> List[str]:
        await self.show()  # the real call reads the container first, which gives the 404 for a missing one
        return list(self._box("container.log").log_lines)

    async def _log_stream(self) -> AsyncIterator[str]:
        await self.show()
        box = self._box("container.log", follow=True)
        for line in list(box.log_lines):
            yield line
        if box.running:
            await box.stopped.wait()

    def stats(self, *, stream: bool = True) -> Any:
        if stream:
            raise NotImplementedError("kraken never streams stats")
        return self._stats()

    async def _stats(self) -> List[Dict[str, Any]]:
        box = self._box("container.stats")
        return [copy.deepcopy({"name": "/" + box.name, "id": box.id, **box.stats})]


class FakeContainers:
    def __init__(self, client: FakeDocker) -> None:
        self._client = client

    async def list(
        self, *, all: bool = False, filters: Optional[Dict[str, Any]] = None  # pylint: disable=redefined-builtin
    ) -> List[FakeContainer]:
        self._client.call("containers.list", all=all, filters=filters)
        listed_all = all or "status" in (filters or {})
        found = list(reversed(self._client.daemon.boxes))  # the daemon lists the newest container first
        for key, wanted in (filters or {}).items():
            # Docker matches a name filter as a regular expression, so a bare word matches a part of a name
            if key == "name":
                found = [b for b in found if any(re.search(p, n) for p in wanted for n in (b.name, "/" + b.name))]
            elif key == "status":
                for state in wanted:
                    if state not in STATES:
                        raise docker_error(400, f"invalid filter 'status={state}'")
                found = [b for b in found if b.state in wanted]
            else:
                raise NotImplementedError(f"filter {key}")
        return [FakeContainer(self._client, b.id, self._summary(b)) for b in found if listed_all or b.running]

    def _summary(self, box: _Box) -> Dict[str, Any]:
        data = box.summary()
        try:
            same_image = self._client.daemon.find_image(box.config["Image"])["Id"] == box.image_id
        except DockerError:
            same_image = False
        if not same_image:  # the reference moved or is gone: the daemon names the image by its Id
            data["Image"] = box.image_id
        return data

    async def get(self, container: str, *, size: Any = None) -> FakeContainer:
        self._client.call("containers.get", container, size=size)
        box = self._client.daemon.find_box(container)
        return FakeContainer(self._client, box.id, box.inspect(bool(size)))

    async def create(self, config: Dict[str, Any], *, name: Optional[str] = None) -> FakeContainer:
        self._client.call("containers.create", config, name=name)
        daemon = self._client.daemon
        image = daemon.find_image(config["Image"])
        if not any(c.get(key) for c in (config, image["Config"]) for key in ("Cmd", "Entrypoint")):
            raise docker_error(400, "no command specified")
        name = name or None  # aiodocker sends no name for an empty one
        if name is not None:
            _check_name(name)
        if any(box.name == name for box in daemon.boxes):
            raise docker_error(409, f'Conflict. The container name "/{name}" is already in use')
        box_id = daemon._id()
        kept = jsonlib.loads(jsonlib.dumps(config))
        # The container reports the labels of its image too. Other image settings (Cmd, Env) are not merged here
        kept["Labels"] = {**(image["Config"].get("Labels") or {}), **kept.get("Labels", {})}
        box = _Box(box_id, name or box_id[:12], kept, image["Id"], created=daemon.now)
        daemon.boxes.append(box)
        return FakeContainer(self._client, box_id, {"id": box_id})


class FakeImages:
    def __init__(self, client: FakeDocker) -> None:
        self._client = client

    async def list(self) -> List[Dict[str, Any]]:
        self._client.call("images.list")
        images = sorted(self._client.daemon.images, key=lambda image: image["Created"], reverse=True)  # newest first
        return [{k: v for k, v in _public_image(image).items() if k != "Config"} for image in images]

    async def inspect(self, name: str) -> Dict[str, Any]:
        self._client.call("images.inspect", name)
        return _public_image(self._client.daemon.find_image(name))

    async def tag(self, name: str, repo: str, *, tag: Optional[str] = None) -> bool:
        self._client.call("images.tag", name, repo, tag=tag)
        daemon = self._client.daemon
        image = daemon.find_image(name)
        # The daemon takes a `repo:tag` in `repo` when `tag` is empty
        ref = f"{repo}:{tag}" if tag else _full_ref(repo)
        _check_ref(ref)
        for other in daemon.images:
            if ref in other["RepoTags"]:
                other["RepoTags"].remove(ref)
        image["RepoTags"].append(ref)
        return True

    async def delete(self, name: str, *, force: bool = False, noprune: bool = False) -> List[Dict[str, str]]:
        self._client.call("images.delete", name, force=force, noprune=noprune)
        daemon = self._client.daemon
        image = daemon.find_image(name)
        refs = image["RepoTags"] + image["RepoDigests"]
        ref = _full_ref(name)
        removing = sorted(refs) if name in (image["Id"], image["Id"][7:]) else [ref]
        repo = ref.rpartition(":")[0]
        if "@" not in ref and not any(t != ref and t.rpartition(":")[0] == repo for t in image["RepoTags"]):
            # The daemon drops the digest references of a repository together with its last tag
            removing += [digest for digest in image["RepoDigests"] if digest.partition("@")[0] == repo]
        if len(removing) < len(refs):
            image["RepoTags"] = [r for r in image["RepoTags"] if r not in removing]
            image["RepoDigests"] = [r for r in image["RepoDigests"] if r not in removing]
            return [{"Untagged": r} for r in removing]
        users = [box for box in daemon.boxes if box.image_id == image["Id"]]
        if any(box.running for box in users) or (users and not force):
            raise docker_error(409, f"conflict: unable to delete {image['Id'][7:19]} - image is used by a container")
        daemon.images.remove(image)
        return [{"Untagged": r} for r in refs] + [{"Deleted": image["Id"]}]

    def pull(  # pylint: disable=too-many-arguments
        self,
        from_image: str,
        *,
        auth: Any = None,
        tag: Optional[str] = None,
        repo: Optional[str] = None,
        stream: bool = False,
    ) -> Any:
        if auth is not None and "/" not in from_image:
            raise ValueError("Image should have registry host when auth information is provided")
        lines = self._pull(from_image, auth=auth, tag=tag, repo=repo)
        return lines if stream else self._collect(lines)

    @staticmethod
    async def _collect(lines: AsyncIterator[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [line async for line in lines]

    async def _pull(self, from_image: str, **params: Any) -> AsyncIterator[Dict[str, Any]]:
        self._client.call("images.pull", from_image, **params)
        daemon = self._client.daemon
        name, _, digest = from_image.partition("@")
        ref = f"{name}:{params['tag']}" if params["tag"] and ":" not in name.rpartition("/")[2] else _full_ref(name)
        _check_ref(ref)
        remote = daemon.registry.get(ref)
        if remote is None or (digest and digest != remote["digest"]):
            raise docker_error(404, f"pull access denied for {ref}, repository does not exist or may require login")
        yield {"status": f"Pulling from {ref.rsplit(':', 1)[0]}", "id": ref.rsplit(":", 1)[1]}
        local = next(
            (i for i in daemon.images if f"{ref.rsplit(':', 1)[0]}@{remote['digest']}" in i["RepoDigests"]), None
        )
        if local is None:
            daemon.add_image(ref, remote["labels"], remote["digest"])
        elif ref not in local["RepoTags"]:
            local["RepoTags"].append(ref)
        yield {"status": f"Digest: {remote['digest']}"}
        yield {
            "status": f"Status: {'Image is up to date' if local else 'Downloaded newer image'} for {ref}{'@' + digest if digest else ''}"
        }

    def import_image(self, data: bytes, stream: bool = False) -> Any:
        lines = self._import(data)
        return lines if stream else self._collect(lines)

    async def _import(self, data: bytes) -> AsyncIterator[Dict[str, Any]]:
        self._client.call("images.import_image", data)
        daemon = self._client.daemon
        try:
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                files = {m.name: archive.extractfile(m).read() for m in archive.getmembers() if m.isfile()}  # type: ignore[union-attr]
            entries = jsonlib.loads(files["manifest.json"])
        except (tarfile.ReadError, KeyError) as error:
            # The daemon answers 200 and reports a bad tarball in the stream
            yield {"errorDetail": {"message": str(error)}, "error": str(error)}
            return
        for entry in entries:
            config = files[entry["Config"]]
            image_id = "sha256:" + hashlib.sha256(config).hexdigest()
            if not any(image["Id"] == image_id for image in daemon.images):
                daemon.images.append(
                    {
                        "Id": image_id,
                        "RepoTags": [],
                        "RepoDigests": [],
                        "Created": 0,
                        "Config": jsonlib.loads(config)["config"],
                    }
                )
            image = daemon.find_image(image_id)
            for ref in entry.get("RepoTags") or []:
                for other in daemon.images:
                    if ref in other["RepoTags"]:
                        other["RepoTags"].remove(ref)
                image["RepoTags"].append(ref)
                yield {"stream": f"Loaded image: {ref}\n"}
            if not entry.get("RepoTags"):
                yield {"stream": f"Loaded image ID: {image_id}\n"}


@pytest.fixture(name="fake_docker")
def fixture_fake_docker(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDaemon]:
    """Every `DockerCtx()` of kraken builds its client from `harbor.contexts.Docker`, the only seam."""
    daemon = FakeDaemon()
    monkeypatch.setattr("harbor.contexts.Docker", daemon.client)
    yield daemon
    daemon.assert_all_clients_closed()


def isolate_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Manager:
    """A real settings Manager on `tmp_path` for every kraken class that keeps one, and clean class-level state."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    manager = Manager(SERVICE_NAME, SettingsV2, config_folder=tmp_path)
    assert str(manager.settings_file_path()).startswith(str(tmp_path)), "settings path is outside tmp_path"
    for owner in (Extension, ManifestManager):
        monkeypatch.setattr(owner, "_manager", manager)  # fake-ok: real Manager on tmp_path
        monkeypatch.setattr(owner, "_settings", manager.settings)  # fake-ok: real Manager on tmp_path
    for owner in (Extension, ManifestManager, JobsManager):
        # Every dict, list or set that a class keeps is state of a run, so the list cannot go stale as kraken grows
        for name, value in list(vars(owner).items()):
            if isinstance(value, (dict, list, set)) and not name.startswith("__"):
                monkeypatch.setattr(owner, name, type(value)())  # fake-ok: class-level state reset
    monkeypatch.setattr(ManifestManager, "_instance", None)  # fake-ok: class-level state reset
    monkeypatch.setattr(JobsManager, "_executing_job", None)  # fake-ok: class-level state reset
    loop = asyncio.new_event_loop()
    loop.run_until_complete(ManifestManager._fetch_manifest_data.cache.clear())  # type: ignore[attr-defined]
    loop.close()
    return manager


@pytest.fixture(name="isolated_settings")
def fixture_isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Manager:
    return isolate_state(tmp_path, monkeypatch)


@contextmanager
def settings_guard() -> Iterator[None]:
    """Fails when the test changed a file in the user's kraken config folder (written twice by old tests)."""
    folder = Path(appdirs.user_config_dir(SERVICE_NAME))

    def snapshot() -> Dict[str, bytes]:
        return {str(p): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    before = snapshot()
    yield
    assert snapshot() == before, f"the test wrote in {folder}"


@pytest.fixture(name="settings_guard", autouse=True)
def fixture_settings_guard() -> Iterator[None]:
    with settings_guard():
        yield


class FakeSleep:
    """`asyncio.sleep` that records its delays and runs `hooks[n]` on call n, so a test ends a `while` loop.
    A zero delay only gives the loop a turn (aiohttp does it), so it is neither recorded nor counted."""

    def __init__(self) -> None:
        self.delays: List[float] = []
        self.hooks: Dict[int, Callable[[], None]] = {}

    async def __call__(self, delay: float, result: Any = None) -> Any:
        if delay == 0:
            await _REAL_SLEEP(0)
            return result
        self.delays.append(delay)
        if (hook := self.hooks.get(len(self.delays))) is not None:
            hook()
        await _REAL_SLEEP(0)
        return result


@pytest.fixture(name="fake_sleep")
def fixture_fake_sleep(monkeypatch: pytest.MonkeyPatch) -> FakeSleep:
    sleep = FakeSleep()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sleep


@dataclass
class AsgiResponse:
    status: int
    headers: Dict[str, str]
    body: bytes

    def json(self) -> Any:
        return jsonlib.loads(self.body)


async def asgi_call(  # pylint: disable=too-many-locals
    app: Any, method: str, path: str, json: Any = None, files: Optional[Dict[str, Tuple[str, bytes]]] = None
) -> AsgiResponse:
    """Runs one request through the ASGI app with real routing, validation and serialization. No server, no httpx.
    `files` maps a form field to (file name, content) and goes out as multipart/form-data.
    Limits: no lifespan events, no client disconnect, and the route prefixes of `VersionedFastAPI` need the real
    fastapi_versioning, which the root test environment lacks."""
    headers = [(b"host", b"testserver")]
    body = b""
    if json is not None:
        body = jsonlib.dumps(json).encode()
        headers.append((b"content-type", b"application/json"))
    if files:
        boundary = "kraken-test-boundary"
        for field_name, (file_name, content) in files.items():
            disposition = f'form-data; name="{field_name}"; filename="{file_name}"'
            head = (
                f"--{boundary}\r\nContent-Disposition: {disposition}\r\nContent-Type: application/octet-stream\r\n\r\n"
            )
            body += head.encode() + content + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        headers.append((b"content-type", f"multipart/form-data; boundary={boundary}".encode()))
    raw_path, _, query = path.partition("?")
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method.upper(), "scheme": "http",
        "path": unquote(raw_path), "raw_path": raw_path.encode(), "query_string": query.encode(), "root_path": "",
        "headers": headers + [(b"content-length", str(len(body)).encode())], "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }  # fmt: skip
    sent = False
    messages: List[Dict[str, Any]] = []

    async def receive() -> Dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        while True:  # a real server reports no disconnect while the response is open, and streams rely on it
            await asyncio.Event().wait()

    async def send(message: Dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    return AsgiResponse(
        start["status"],
        {k.decode().lower(): v.decode() for k, v in start["headers"]},
        b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body"),
    )


def install_fastapi_versioning_stub() -> None:
    """The root test environment lacks the kraken service dependencies, as test_manifest_api.py already handles."""
    from fastapi.routing import APIRoute  # pylint: disable=import-outside-toplevel

    try:
        import fastapi_versioning  # noqa: F401  # pylint: disable=import-outside-toplevel,unused-import
    except ImportError:
        sys.modules["fastapi_versioning"] = mock.Mock(versioned_api_route=lambda *_: APIRoute)
