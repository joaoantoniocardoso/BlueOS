# isort: skip_file
"""Pins the behavior of each FakeDocker call. `scenario` runs on the fake in the gate and on a real daemon when
KRAKEN_CONTRACT_IMAGE names a local image that has /bin/sh and sleep and KRAKEN_CONTRACT_PULL names a small image
that the daemon can pull, for example hello-world:latest (marker `docker`, one image of that name must not exist yet).
Both runs must give the transcript in EXPECTED, so the fake cannot drift from the daemon on what the scenario covers.
Reference for the real side: aiodocker 0.21.0 (containers.py, images.py, docker.py)."""
import asyncio
import io
import json
import os
import tarfile
from typing import Any, Awaitable, Callable, Dict, List, Tuple

import aiodocker
import pytest
from aiodocker.exceptions import DockerError

from harbor import ContainerManager
from harbor.exceptions import ContainerNotFound
from test_fakes import ZERO_TIME, FakeDaemon, docker_error, make_image_tar
from test_fakes import fixture_fake_docker, fixture_settings_guard  # noqa: F401  # pylint: disable=unused-import

pytestmark = pytest.mark.asyncio

NAME = "kraken-contract-"


async def status(awaitable: Awaitable[Any]) -> Any:
    try:
        await awaitable
    except DockerError as error:
        return error.status
    return "ok"


async def names(containers: Any, **params: Any) -> List[str]:
    return [item["Names"][0] for item in await containers.list(**params)]


ALIAS, TINY = "kraken-contract/alias", "kraken-contract/tiny:1"
Seen = Dict[str, Any]


async def images_step(docker: Any, image: str, seen: Seen) -> str:
    images, containers = docker.images, docker.containers
    # Missing things answer 404 everywhere
    seen["get missing"] = await status(containers.get(NAME + "none"))
    seen["create missing image"] = await status(containers.create({"Image": ALIAS + ":none"}, name=NAME + "none"))
    seen["inspect missing"] = await status(images.inspect(ALIAS + ":none"))
    seen["tag missing"] = await status(images.tag(ALIAS + ":none", ALIAS, tag="none"))
    seen["delete missing"] = await status(images.delete(ALIAS + ":none"))
    # `repo` may carry the tag, kraken tags both ways
    seen["tag"] = await images.tag(image, ALIAS + ":t2"), await images.tag(image, ALIAS, tag="t1")
    seen["invalid references"] = [
        await status(images.tag(image, "Kraken-Contract/Upper", tag="x")),
        await status(images.tag(image, ALIAS, tag="bad tag")),
    ]
    image_id = (await images.inspect(image))["Id"]
    seen["same id"] = [(await images.inspect(f"{ALIAS}:{tag}"))["Id"] == image_id for tag in ("t1", "t2")]
    seen["inspect by id"] = (await images.inspect(image_id))["Id"] == image_id
    listed = await images.list()
    seen["list tags"] = [t for i in listed if i["Id"] == image_id for t in i["RepoTags"] if t.startswith(ALIAS)]
    created = [i["Created"] for i in listed]
    seen["list newest first"] = created == sorted(created, reverse=True)
    untagged = await images.delete(ALIAS + ":t1", force=True)
    seen["untag keeps the image"] = untagged, await status(images.inspect(ALIAS + ":t1"))
    seen["still tagged"] = await status(images.inspect(ALIAS + ":t2"))
    return str(image_id)


async def containers_step(docker: Any, image_id: str, seen: Seen) -> Tuple[Any, Any]:
    containers = docker.containers
    # create gives an id only, the name filter is a regular expression, the newest container comes first
    config = {"Image": ALIAS + ":t2", "Cmd": ["sleep", "300"], "Labels": {"kraken.contract": "1"}}
    first = await containers.create(config, name=NAME + "a")
    try:
        first["Config"]
    except KeyError:
        seen["create has no data"] = len(first.id) == 64
    seen["name in use"] = await status(containers.create(config, name=NAME + "a"))
    seen["stopped is not listed"] = await names(containers, filters={"name": {NAME + "a": True}})
    seen["all lists stopped"] = await names(containers, all=True, filters={"name": {NAME + "a": True}})
    info = await containers.get(NAME + "a")
    seen["inspect"] = (info["State"]["Status"], info["Config"]["Image"], info["Config"]["Labels"]["kraken.contract"])
    data = await info.show()
    seen["inspect keys"] = (
        {"Id", "Created", "Name", "Image", "Config", "HostConfig", "Mounts", "State"} <= set(data),
        {"Status", "Running", "ExitCode", "StartedAt", "FinishedAt"} <= set(data["State"]),
        (data["State"]["StartedAt"], data["State"]["FinishedAt"]),
    )
    seen["invalid names"] = [
        await status(containers.create({"Image": ALIAS + ":t2", "Cmd": ["true"]}, name="-bad")),
        await status(containers.list(filters={"status": ["typo"]})),
    ]
    created_entry = (await containers.list(all=True, filters={"name": {NAME + "a": True}}))[0]
    seen["created summary"] = created_entry["State"], created_entry["Status"]
    seen["get by id"] = [(await containers.get(key))["Id"] == first.id for key in (first.id, first.id[:12])]
    await first.start()
    await first.start()
    running = (await containers.get(NAME + "a"))["State"]
    seen["started"] = running["Status"], running["StartedAt"] != ZERO_TIME, running["FinishedAt"]
    second = await containers.create(config, name=NAME + "ab")
    await second.start()
    seen["name filter is a substring, newest first"] = await names(containers, filters={"name": {NAME + "a": True}})
    seen["name filter anchored"] = await names(containers, filters={"name": [f"^/{NAME}a$"]})
    seen["status filter"] = await names(containers, filters={"name": [NAME], "status": ["running"]})
    entry = (await containers.list(filters={"name": [f"^/{NAME}a$"]}))[0]
    image_labels = (await docker.images.inspect(image_id))["Config"]["Labels"] or {}
    seen["summary"] = (entry["Names"], entry["Image"], entry["ImageID"] == image_id, entry["State"])
    seen["labels are the image labels and the config labels"] = (
        entry["Labels"]["kraken.contract"],
        image_labels.items() <= entry["Labels"].items(),
        image_labels.items() <= info["Config"]["Labels"].items(),
    )
    seen["running summary text"] = entry["Status"].startswith("Up")
    seen["size on request"] = ["SizeRootFs" in await first.show(size=1), "SizeRootFs" in await first.show()]
    seen["stats"] = [stat["name"] for stat in await first.stats(stream=False)]
    seen["delete running"] = await status(first.delete())
    return first, second


async def lifecycle_step(docker: Any, first: Any, second: Any, seen: Seen) -> None:
    containers = docker.containers
    await first.stop(t=1)
    await first.stop(t=1)
    seen["wait"] = "StatusCode" in await first.wait()
    stopped = (await first.show())["State"]
    seen["stopped"] = stopped["Status"], stopped["StartedAt"] != ZERO_TIME, stopped["FinishedAt"] != ZERO_TIME
    seen["status filters split stopped from running"] = [
        await names(containers, filters={"name": [NAME], "status": [state]}) for state in ("exited", "running")
    ]
    seen["stopped summary text"] = (await containers.list(filters={"name": [f"^/{NAME}a$"], "status": ["exited"]}))[0][
        "Status"
    ].startswith("Exited (")
    await first.rename(NAME + "c")
    seen["rename"] = await status(containers.get(NAME + "a")), (await containers.get(NAME + "c"))["Name"]
    seen["rename taken"] = await status(first.rename(NAME + "ab"))
    seen["rename invalid"] = await status(first.rename("-bad"))
    await second.delete(force=True)
    await first.delete()
    seen["delete"] = await status(containers.get(NAME + "c")), await status(first.delete())


async def logs_step(docker: Any, seed_exit: Callable[[str, List[str]], None], seen: Seen) -> None:
    # A process that ends by itself
    echo = await docker.containers.create(
        {"Image": ALIAS + ":t2", "Cmd": ["sh", "-c", "echo hello"]}, name=NAME + "log"
    )
    seed_exit(NAME + "log", ["hello\n"])
    await echo.start()
    seen["exit code"] = (await echo.wait())["StatusCode"]
    seen["log list"] = await echo.log(stdout=True, stderr=True)
    seen["log follow"] = [line async for line in echo.log(stdout=True, stderr=True, follow=True, stream=True)]
    try:
        echo.log()
    except TypeError as error:
        seen["log needs a stream"] = str(error)
    await echo.delete()
    seen["log of a removed container"] = await status(echo.log(stdout=True))


async def tarball_step(docker: Any, arch: str, seen: Seen) -> None:
    images, containers = docker.images, docker.containers
    tar = make_image_tar(TINY, {"kraken.contract": "tiny"}, arch)
    seen["import"] = [line async for line in images.import_image(tar, stream=True)]
    seen["import again"] = await images.import_image(tar)
    info = await images.inspect(TINY)
    listed_tiny = next(i for i in await images.list() if i["Id"] == info["Id"])
    seen["imported image"] = info["Id"].startswith("sha256:"), info["Config"]["Labels"], listed_tiny["Created"]
    created = [i["Created"] for i in await images.list()]
    seen["list newest first with import"] = created == sorted(created, reverse=True)
    seen["create without a command"] = await status(containers.create({"Image": TINY}, name=NAME + "tiny"))
    holder = await containers.create({"Image": TINY, "Cmd": ["true"]}, name=NAME + "tiny")
    seen["delete in use"] = await status(images.delete(TINY))
    forced = await images.delete(TINY, force=True)
    seen["delete forced"] = [list(item) for item in forced], forced[0]["Untagged"]
    seen["deleted image is gone"] = await status(images.inspect(TINY))
    await holder.delete()
    seen["bad tarballs"] = [[sorted(line) for line in await images.import_image(bad)] for bad in (b"not a tar", b"")]


async def pulls_step(docker: Any, pull_ref: str, seen: Seen) -> None:
    images = docker.images
    repo, _, tag = pull_ref.partition(":")
    seen["pull unknown tag"] = await status(images.pull(f"{repo}:kraken-none"))
    seen["pull unknown repository"] = await status(images.pull("kraken-contract-nonexistent/none:1"))
    seen["pull invalid reference"] = await status(images.pull("Kraken-Contract/Upper:1"))
    lines = [line async for line in images.pull(pull_ref, repo=repo, tag=tag, stream=True)]
    digest = lines[-2]["status"].removeprefix("Digest: ")
    last = lines[-1]["status"].replace(pull_ref, "REF")
    seen["pull"] = (lines[0]["status"].split(" from ")[0], digest.startswith("sha256:"), last)
    seen["pull digest is in the image"] = (await images.inspect(pull_ref))["RepoDigests"] == [f"{repo}@{digest}"]
    again = await images.pull(f"{pull_ref}@{digest}", repo=repo, tag=tag)
    seen["pull again, kraken style"] = again[-1]["status"].replace(pull_ref, "REF").replace(digest, "DIGEST")
    seen["pull wrong digest"] = await status(images.pull(f"{pull_ref}@sha256:{'0' * 64}", repo=repo, tag=tag))
    deleted = await images.delete(pull_ref, force=True)
    untagged = [item["Untagged"] for item in deleted if "Untagged" in item]
    seen["delete the last tag"] = untagged == [pull_ref, f"{repo}@{digest}"], "Deleted" in deleted[-1]
    seen["image is gone after its last tag"] = await status(images.inspect(pull_ref))
    try:
        images.pull("nohost", auth="dTpw")
    except ValueError as error:
        seen["pull auth needs a registry"] = str(error)


async def moved_tag_step(docker: Any, image_id: str, arch: str, seen: Seen) -> None:
    images, containers = docker.images, docker.containers
    await images.import_image(make_image_tar(TINY, None, arch))
    holder = await containers.create({"Image": ALIAS + ":t2", "Cmd": ["true"]}, name=NAME + "moved")
    await images.tag(TINY, ALIAS, tag="t2")
    entry = (await containers.list(all=True, filters={"name": [NAME + "moved"]}))[0]
    seen["summary names the image by Id when its tag moved"] = entry["Image"] == image_id
    await holder.delete()
    await images.tag(image_id, ALIAS, tag="gone")
    holder = await containers.create({"Image": ALIAS + ":gone", "Cmd": ["true"]}, name=NAME + "moved")
    await images.delete(ALIAS + ":gone")
    entry = (await containers.list(all=True, filters={"name": [NAME + "moved"]}))[0]
    seen["summary names the image by Id when its tag is gone"] = entry["Image"] == image_id
    await holder.delete()
    await images.delete(TINY, force=True)


async def scenario(
    docker: Any, image: str, arch: str, pull_ref: str, seed_exit: Callable[[str, List[str]], None]
) -> Seen:
    seen: Seen = {}
    image_id = await images_step(docker, image, seen)
    first, second = await containers_step(docker, image_id, seen)
    await lifecycle_step(docker, first, second, seen)
    await logs_step(docker, seed_exit, seen)
    await tarball_step(docker, arch, seen)
    await pulls_step(docker, pull_ref, seen)
    await moved_tag_step(docker, image_id, arch, seen)
    await docker.images.delete(ALIAS + ":t2", force=True)
    return seen


EXPECTED: Dict[str, Any] = {
    "get missing": 404,
    "create missing image": 404,
    "inspect missing": 404,
    "tag missing": 404,
    "delete missing": 404,
    "tag": [True, True],
    "invalid references": [400, 400],
    "same id": [True, True],
    "inspect by id": True,
    "list tags": ["kraken-contract/alias:t1", "kraken-contract/alias:t2"],
    "list newest first": True,
    "untag keeps the image": [[{"Untagged": "kraken-contract/alias:t1"}], 404],
    "still tagged": "ok",
    "create has no data": True,
    "name in use": 409,
    "stopped is not listed": [],
    "all lists stopped": ["/kraken-contract-a"],
    "inspect": ["created", "kraken-contract/alias:t2", "1"],
    "inspect keys": [True, True, ["0001-01-01T00:00:00Z", "0001-01-01T00:00:00Z"]],
    "invalid names": [400, 400],
    "created summary": ["created", "Created"],
    "get by id": [True, True],
    "started": ["running", True, "0001-01-01T00:00:00Z"],
    "name filter is a substring, newest first": ["/kraken-contract-ab", "/kraken-contract-a"],
    "name filter anchored": ["/kraken-contract-a"],
    "status filter": ["/kraken-contract-ab", "/kraken-contract-a"],
    "summary": [["/kraken-contract-a"], "kraken-contract/alias:t2", True, "running"],
    "labels are the image labels and the config labels": ["1", True, True],
    "running summary text": True,
    "size on request": [True, False],
    "stats": ["/kraken-contract-a"],
    "delete running": 409,
    "wait": True,
    "stopped": ["exited", True, True],
    "status filters split stopped from running": [["/kraken-contract-a"], ["/kraken-contract-ab"]],
    "stopped summary text": True,
    "rename": [404, "/kraken-contract-c"],
    "rename taken": 409,
    "rename invalid": 400,
    "delete": [404, 404],
    "exit code": 0,
    "log list": ["hello\n"],
    "log follow": ["hello\n"],
    "log needs a stream": "Need one of stdout or stderr",
    "log of a removed container": 404,
    "import": [{"stream": "Loaded image: kraken-contract/tiny:1\n"}],
    "import again": [{"stream": "Loaded image: kraken-contract/tiny:1\n"}],
    "imported image": [True, {"kraken.contract": "tiny"}, 0],
    "list newest first with import": True,
    "create without a command": 400,
    "delete in use": 409,
    "delete forced": [[["Untagged"], ["Deleted"]], "kraken-contract/tiny:1"],
    "deleted image is gone": 404,
    "bad tarballs": [[["error", "errorDetail"]], [["error", "errorDetail"]]],
    "pull unknown tag": 404,
    "pull unknown repository": 404,
    "pull invalid reference": 400,
    "pull": ["Pulling", True, "Status: Downloaded newer image for REF"],
    "pull digest is in the image": True,
    "pull again, kraken style": "Status: Image is up to date for REF@DIGEST",
    "pull wrong digest": 404,
    "delete the last tag": [True, True],
    "image is gone after its last tag": 404,
    "pull auth needs a registry": "Image should have registry host when auth information is provided",
    "summary names the image by Id when its tag moved": True,
    "summary names the image by Id when its tag is gone": True,
}


async def test_fake_follows_the_scenario(fake_docker: FakeDaemon) -> None:
    fake_docker.add_image("fakes/sleep:1", labels={"image.label": "1"})
    fake_docker.publish("fakes/pulled:1")
    docker = fake_docker.client()
    seen = await scenario(docker, "fakes/sleep:1", "amd64", "fakes/pulled:1", fake_docker.seed_exit)
    await docker.close()
    assert json.loads(json.dumps(seen)) == EXPECTED


async def running_box(docker: Any, name: str = "box", **config: Any) -> Any:
    image = docker.daemon.add_image(f"fakes/{name}:1")
    box = await docker.containers.create({"Image": image, **config}, name=name)
    await box.start()
    return box


async def test_kraken_reaches_the_fake_through_dockerctx(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    await running_box(docker, "ext")
    await docker.close()
    listed = await ContainerManager.get_running_containers()
    assert [(m.name, m.image, m.status) for m in listed] == [("/ext", fake_docker.images[0]["Id"], "Up 1 second")]
    with pytest.raises(ContainerNotFound):
        await ContainerManager.get_running_container_by_name("other")
    names_called = [name for name, _, _ in fake_docker.calls]
    assert names_called[:2] == ["containers.create", "container.start"]
    assert names_called[2:].count("containers.list") == 2


async def test_dockerctx_with_timeout_closes_its_session_and_the_client(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    await running_box(docker, "ext", Cmd=["sh"])
    await docker.close()
    fake_docker.boxes[0].log_lines = ["one\n", "two\n"]
    stream = ContainerManager.get_container_log_by_name("ext")
    assert await anext(stream) == "one\n"
    streaming = fake_docker.clients[-1]
    assert [client.closed for client in fake_docker.clients] == [True, False]
    assert not streaming.session.closed
    with pytest.raises(AssertionError, match="never closed"):
        fake_docker.assert_all_clients_closed()
    fake_docker.stop_box(fake_docker.boxes[0])
    assert [line async for line in stream] == ["two\n"]
    assert [client.closed for client in fake_docker.clients] == [True, True]
    assert streaming.session.closed
    fake_docker.assert_all_clients_closed()


async def test_a_call_after_close_fails_like_a_closed_aiohttp_session(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    await docker.close()
    with pytest.raises(RuntimeError, match="Session is closed"):
        await docker.images.list()


async def test_injected_errors_are_raised_on_every_call_and_recorded(fake_docker: FakeDaemon) -> None:
    fake_docker.add_image("fakes/a:1")
    fake_docker.errors["images.inspect"] = docker_error(500, "boom")
    docker = fake_docker.client()
    for _ in range(2):
        with pytest.raises(DockerError, match="boom"):
            await docker.images.inspect("fakes/a:1")
    assert fake_docker.calls == [("images.inspect", ("fakes/a:1",), {})] * 2
    await docker.close()


async def test_container_data_changes_only_when_show_is_called(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    box = await running_box(docker, "ext")
    held = await docker.containers.get("ext")
    await box.stop()
    before = held["State"]["Running"]
    shown = (await held.show())["State"]["Running"]
    after = held["State"]["Running"]
    assert (before, shown, after) == (True, False, False)
    await docker.close()


async def test_wait_and_follow_block_until_the_container_stops(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    box = await running_box(docker, "ext")
    fake_docker.boxes[0].log_lines = ["line\n"]
    waiting = asyncio.ensure_future(box.wait())
    following = asyncio.ensure_future(_collect_lines(box))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not waiting.done() and not following.done()
    await box.stop()
    assert await waiting == {"StatusCode": 0}
    assert await following == ["line\n"]
    other = await running_box(docker, "other")
    with pytest.raises(asyncio.TimeoutError):
        await other.wait(timeout=0.01)
    await docker.close()


async def _collect_lines(box: Any) -> List[str]:
    return [line async for line in box.log(stdout=True, follow=True, stream=True)]


async def test_stats_carry_the_seeded_payload_and_only_one_shot_calls_exist(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    box = await running_box(docker, "ext")
    fake_docker.boxes[0].stats = {"memory_stats": {"usage": 5, "limit": 10}}
    stats = await box.stats(stream=False)
    assert stats == [{"name": "/ext", "id": box.id, "memory_stats": {"usage": 5, "limit": 10}}]
    with pytest.raises(NotImplementedError):
        box.stats()
    with pytest.raises(NotImplementedError, match="label"):
        await docker.containers.list(filters={"label": ["a"]})
    with pytest.raises(TypeError):
        await docker.images.list(filters={})  # type: ignore[call-arg]
    await docker.close()


async def test_create_keeps_a_copy_of_the_config(fake_docker: FakeDaemon) -> None:
    config: Dict[str, Any] = {"Image": fake_docker.add_image("fakes/a"), "Labels": {"a": "1"}}
    docker = fake_docker.client()
    await docker.containers.create(config, name="ext")
    config["Labels"]["a"] = "2"
    assert (await docker.containers.get("ext"))["Config"]["Labels"] == {"a": "1"}
    await docker.close()


async def test_image_names_resolve_like_the_daemon_and_tags_move(fake_docker: FakeDaemon) -> None:
    first, second = fake_docker.add_image("fakes/a:1"), fake_docker.add_image("fakes/b")
    docker = fake_docker.client()
    assert (await docker.images.inspect("fakes/b:latest"))["Id"] == second
    assert (await docker.images.inspect("fakes/b"))["Id"] == second
    assert (await docker.images.inspect(second[7:]))["Id"] == second
    await docker.images.tag("fakes/a:1", "fakes/b", tag="latest")
    assert (await docker.images.inspect("fakes/b"))["Id"] == first
    assert [i["RepoTags"] for i in await docker.images.list()] == [[], ["fakes/a:1", "fakes/b:latest"]]
    await docker.close()


async def test_deleting_an_image_in_use_is_refused_for_a_running_container_even_with_force(
    fake_docker: FakeDaemon,
) -> None:
    # moby: "cannot be forced - image is being used by running container". Not part of the real-daemon scenario.
    docker = fake_docker.client()
    await running_box(docker, "ext")
    with pytest.raises(DockerError, match=f"delete {fake_docker.images[0]['Id'][7:19]} -") as error:
        await docker.images.delete("fakes/ext:1", force=True)
    assert error.value.status == 409
    await docker.close()


async def test_pull_registers_the_image_and_reports_progress_like_the_daemon(fake_docker: FakeDaemon) -> None:
    digest = "sha256:" + "a" * 64
    fake_docker.publish("fakes/p:1", labels={"k": "v"}, digest=digest)
    docker = fake_docker.client()
    lines = [line async for line in docker.images.pull("fakes/p:1", repo="fakes/p", tag="1", stream=True)]
    assert [line["status"] for line in lines] == [
        "Pulling from fakes/p",
        f"Digest: {digest}",
        "Status: Downloaded newer image for fakes/p:1",
    ]
    image = await docker.images.inspect("fakes/p:1")
    assert (image["RepoDigests"], image["Config"]["Labels"]) == ([f"fakes/p@{digest}"], {"k": "v"})
    assert (await docker.images.inspect(f"fakes/p@{digest}"))["Id"] == image["Id"]
    fake_docker.publish("localhost:5000/p:7")
    ported = await docker.images.pull("localhost:5000/p:7")
    assert (ported[0], ported[-1]["status"]) == (
        {"status": "Pulling from localhost:5000/p", "id": "7"},
        "Status: Downloaded newer image for localhost:5000/p:7",
    )
    assert (await docker.images.pull("localhost:5000/p:7"))[-1]["status"] == (
        "Status: Image is up to date for localhost:5000/p:7"
    )
    await docker.close()


async def test_pull_of_a_second_tag_of_a_local_image_adds_the_tag_and_says_up_to_date(fake_docker: FakeDaemon) -> None:
    digest = "sha256:" + "b" * 64
    fake_docker.publish("fakes/p:1", digest=digest)
    fake_docker.publish("fakes/p:2", digest=digest)
    docker = fake_docker.client()
    await docker.images.pull("fakes/p:1")
    lines = await docker.images.pull("fakes/p", tag="2")
    assert lines[-1]["status"] == "Status: Image is up to date for fakes/p:2"
    assert [i["RepoTags"] for i in await docker.images.list()] == [["fakes/p:1", "fakes/p:2"]]
    await docker.close()


async def test_pull_without_a_published_image_is_a_404_in_the_stream_not_at_the_call(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    lines = docker.images.pull("fakes/none:1", stream=True)
    with pytest.raises(DockerError) as error:
        await anext(lines)
    assert error.value.status == 404
    await docker.close()


async def test_a_tarball_without_tags_loads_by_id(fake_docker: FakeDaemon) -> None:
    rewritten = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(make_image_tar("x:1"))) as source, tarfile.open(
        fileobj=rewritten, mode="w"
    ) as target:
        for member in source.getmembers():
            data = source.extractfile(member).read()  # type: ignore[union-attr]
            if member.name == "manifest.json":
                data = json.dumps([{"Config": "config.json", "RepoTags": None, "Layers": ["layer.tar"]}]).encode()
                member.size = len(data)
            target.addfile(member, io.BytesIO(data))
    docker = fake_docker.client()
    lines = await docker.images.import_image(rewritten.getvalue())
    image_id = (await docker.images.list())[0]["Id"]
    assert lines == [{"stream": f"Loaded image ID: {image_id}\n"}]
    await docker.close()


async def test_every_call_is_recorded_with_its_arguments(fake_docker: FakeDaemon) -> None:
    fake_docker.add_image("fakes/a:1")
    fake_docker.publish("fakes/p:1")
    tar = make_image_tar("fakes/t:1")
    config = {"Image": "fakes/a:1"}
    docker = fake_docker.client()
    box = await docker.containers.create(config, name="nn")
    await docker.containers.list(filters={"name": ["nn"]})
    await docker.containers.get("nn", size=1)
    await box.show(size=1)
    await box.start()
    await box.stats(stream=False)
    await box.log(stdout=True)
    await box.stop(t=3)
    assert [line async for line in box.log(stdout=True, follow=True, stream=True)] == []
    await box.wait()
    await box.rename("mm")
    await box.delete(force=True)
    await docker.images.list()
    await docker.images.inspect("fakes/a:1")
    await docker.images.tag("fakes/a:1", "fakes/z", tag="2")
    await docker.images.delete("fakes/z:2", force=True)
    await docker.images.pull("fakes/p:1", tag="1", repo="fakes/p")
    await docker.images.import_image(tar)
    await docker.close()
    assert fake_docker.calls == [
        ("containers.create", (config,), {"name": "nn"}),
        ("containers.list", (), {"all": False, "filters": {"name": ["nn"]}}),
        ("containers.get", ("nn",), {"size": 1}),
        ("container.show", (), {"size": 1}),
        ("container.start", (), {}),
        ("container.stats", (), {}),
        ("container.show", (), {"size": None}),
        ("container.log", (), {}),
        ("container.stop", (), {"t": 3}),
        ("container.show", (), {"size": None}),
        ("container.log", (), {"follow": True}),
        ("container.wait", (), {"timeout": None}),
        ("container.rename", (), {"newname": "mm"}),
        ("container.delete", (), {"force": True}),
        ("images.list", (), {}),
        ("images.inspect", ("fakes/a:1",), {}),
        ("images.tag", ("fakes/a:1", "fakes/z"), {"tag": "2"}),
        ("images.delete", ("fakes/z:2",), {"force": True, "noprune": False}),
        ("images.pull", ("fakes/p:1",), {"auth": None, "tag": "1", "repo": "fakes/p"}),
        ("images.import_image", (tar,), {}),
    ]


async def test_container_state_follows_the_daemon_and_carries_what_a_test_seeds(fake_docker: FakeDaemon) -> None:
    docker = fake_docker.client()
    image = fake_docker.add_image("fakes/a:1")
    box = await docker.containers.create({"Image": image}, name="quiet")
    seeded = fake_docker.boxes[0]
    assert (await box.show(size=1))["SizeRootFs"] == 0
    seeded.size_root_fs, seeded.exit_code = 123, 137
    assert (await box.show(size=1))["SizeRootFs"] == 123
    assert "SizeRootFs" not in await box.show()
    assert await box.log(stdout=True) == []
    assert await box.wait() == {"StatusCode": 137}
    await box.start()
    await box.stop()
    state = (await box.show())["State"]
    assert (state["Status"], state["ExitCode"]) == ("exited", 137)
    assert [item["Status"] for item in await docker.containers.list(all=True)] == ["Exited (137) 1 second ago"]
    await docker.close()


async def test_results_are_copies_and_times_come_from_the_daemon_clock(fake_docker: FakeDaemon) -> None:
    fake_docker.now = "2026-02-03T04:05:06Z"
    docker = fake_docker.client()
    image_id = fake_docker.add_image("fakes/a:1", labels={"k": "v"})
    held_image = await docker.images.inspect("fakes/a:1")
    await docker.images.tag("fakes/a:1", "fakes/b", tag="2")
    held_list = await docker.images.list()
    held_image["Config"]["Labels"]["k"] = "changed"
    box = await docker.containers.create({"Image": image_id, "HostConfig": {"NetworkMode": "host"}}, name="ext")
    await box.start()
    shown = await box.show()
    shown["Config"]["Labels"]["k"] = "changed"
    shown["HostConfig"]["NetworkMode"] = "changed"
    await box.stop()
    fresh = await box.show()
    assert held_image["RepoTags"] == ["fakes/a:1"] and held_list[0]["RepoTags"] == ["fakes/a:1", "fakes/b:2"]
    assert fresh["Config"]["Labels"] == {"k": "v"} and fresh["HostConfig"] == {"NetworkMode": "host"}
    assert (fresh["Created"], fresh["State"]["StartedAt"], fresh["State"]["FinishedAt"]) == (
        "2026-02-03T04:05:06Z",
    ) * 3
    assert (await docker.images.inspect(image_id))["Config"]["Labels"] == {"k": "v"}
    await docker.close()


async def test_a_container_without_a_name_gets_its_short_id_and_a_forced_delete_frees_waiters(
    fake_docker: FakeDaemon,
) -> None:
    docker = fake_docker.client()
    box = await docker.containers.create({"Image": fake_docker.add_image("fakes/a:1")})
    await box.start()
    assert (await box.show())["Name"] == "/" + box.id[:12]
    waiting = asyncio.ensure_future(box.wait())
    await asyncio.sleep(0)
    await box.delete(force=True)
    assert await asyncio.wait_for(waiting, 1) == {"StatusCode": 0}
    assert await names(docker.containers, all=True) == []
    await docker.close()


async def test_add_image_moves_a_tag_and_keeps_a_registry_port_in_the_repository(fake_docker: FakeDaemon) -> None:
    first = fake_docker.add_image("fakes/a:1")
    second = fake_docker.add_image("fakes/a:1")
    ported = fake_docker.add_image("localhost:5000/b:1", digest="sha256:" + "c" * 64)
    docker = fake_docker.client()
    assert (await docker.images.inspect("fakes/a:1"))["Id"] == second
    assert (await docker.images.inspect(first))["RepoTags"] == []
    assert (await docker.images.inspect(ported))["RepoDigests"] == ["localhost:5000/b@sha256:" + "c" * 64]
    await docker.close()


async def test_image_delete_follows_the_tag_and_digest_rules_of_the_daemon(fake_docker: FakeDaemon) -> None:
    digest = "sha256:" + "d" * 64
    docker = fake_docker.client()
    same_repo = fake_docker.add_image("fakes/a:1", digest=digest)
    await docker.images.tag("fakes/a:1", "fakes/a", tag="2")
    # Another tag of the same repository keeps the digest reference
    assert await docker.images.delete("fakes/a:1") == [{"Untagged": "fakes/a:1"}]
    assert (await docker.images.inspect(same_repo))["RepoDigests"] == [f"fakes/a@{digest}"]
    # A tag of another repository does not
    await docker.images.tag("fakes/a:2", "fakes/b", tag="1")
    assert await docker.images.delete("fakes/a:2") == [{"Untagged": "fakes/a:2"}, {"Untagged": f"fakes/a@{digest}"}]
    assert (await docker.images.inspect(same_repo))["RepoTags"] == ["fakes/b:1"]
    # A bare image Id, even without the sha256 prefix, removes the image with all its tags
    await docker.images.tag("fakes/b:1", "fakes/c", tag="1")
    assert await docker.images.delete(same_repo[7:], force=True) == [
        {"Untagged": "fakes/b:1"},
        {"Untagged": "fakes/c:1"},
        {"Deleted": same_repo},
    ]
    assert fake_docker.images == []
    await docker.close()


async def test_pull_checks_auth_like_aiodocker_and_resolves_a_bare_name_in_the_registry(
    fake_docker: FakeDaemon,
) -> None:
    fake_docker.publish("fakes/p:latest")
    docker = fake_docker.client()
    assert (await docker.images.pull("fakes/p", auth="dTpw"))[-1]["status"].startswith("Status: Downloaded")
    assert await status(docker.images.pull("nohost")) == 404
    with pytest.raises(ValueError, match="registry host"):
        docker.images.pull("nohost", auth="dTpw")
    await docker.close()


@pytest.mark.docker
@pytest.mark.skipif(
    not (os.environ.get("KRAKEN_CONTRACT_IMAGE") and os.environ.get("KRAKEN_CONTRACT_PULL")),
    reason="needs a real daemon with registry access, see the module doc",
)
async def test_real_daemon_follows_the_scenario() -> None:
    async with aiodocker.Docker() as docker:  # type: ignore[no-untyped-call]
        arch = (await docker.version())["Arch"]
        image, pull_ref = os.environ["KRAKEN_CONTRACT_IMAGE"], os.environ["KRAKEN_CONTRACT_PULL"]
        for ref in (
            pull_ref,
            ALIAS + ":t1",
            ALIAS + ":t2",
            TINY,
        ):  # the cleanup below deletes these, so they must be ours
            assert (
                await status(docker.images.inspect(ref)) == 404
            ), f"{ref} exists on the daemon: use another pull image"
        assert await names(docker.containers, all=True, filters={"name": [NAME]}) == []
        try:
            seen = await scenario(docker, image, arch, pull_ref, lambda *_: None)
        finally:  # a failed run must not leave test containers or images on the daemon
            for box in await docker.containers.list(all=True, filters={"name": [NAME]}):  # type: ignore[no-untyped-call]
                await box.delete(force=True)
            for ref in ("kraken-contract/alias:t1", "kraken-contract/alias:t2", "kraken-contract/tiny:1", pull_ref):
                await status(docker.images.delete(ref, force=True))
    assert json.loads(json.dumps(seen)) == EXPECTED
