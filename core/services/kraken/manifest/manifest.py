import asyncio
import codecs
import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import aclosing
from dataclasses import dataclass
from datetime import timedelta
from functools import wraps
from pathlib import Path
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterator,
    BinaryIO,
    Callable,
    Dict,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    cast,
)

import aiohttp
import semver
from commonwealth.settings.manager import Manager
from fastapi.encoders import jsonable_encoder
from loguru import logger

from config import DEFAULT_MANIFESTS, SERVICE_NAME
from manifest.exceptions import (
    ManifestBackendOffline,
    ManifestDataFetchFailed,
    ManifestDataParseFailed,
    ManifestInvalidURL,
    ManifestNotFound,
    ManifestOperationNotAllowed,
)
from manifest.models import (
    ExtensionVersion,
    Manifest,
    ManifestSource,
    RepositoryEntry,
    UpdateManifestSource,
)
from settings import ManifestSettings, SettingsV2

MANIFEST_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)
MANIFEST_CACHE_TTL = 3600
# After a failed refresh the stale copy is served this long before the next try. The startup loop asks every 5 s and
# a try can take 30 s to time out, so one try a minute keeps the link free. A link that comes back shows new data fast.
MANIFEST_RETRY_DELAY = 60
DOWNLOAD_CHUNK = 64 * 1024
SCAN_CHUNK = 64 * 1024
JSON_WHITESPACE = " \t\n\r"


@dataclass(frozen=True)
class CatalogFile:
    """One generation of a catalog file: the offset and length of each element, and the identity of the file they
    belong to. A file that was replaced has another identity, so its old offsets are never used."""

    path: Path
    device: int
    inode: int
    size: int
    spans: List[Tuple[int, int]]


class Scan(NamedTuple):
    entries: List[RepositoryEntry]
    spans: List[Tuple[int, int]]
    digest: str


class ElementReader:
    """Reads elements of catalog files. It keeps the file of the element it read last open, so the elements of one
    run come from one generation of that file, and a replaced file is indexed once. Call close() when done."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # a read in a thread and a close from the loop never overlap
        self._path: Optional[Path] = None
        self._source: Optional[BinaryIO] = None
        self._stat: Optional[os.stat_result] = None
        self._reindexed: Optional[Dict[str, Tuple[int, int]]] = None

    def _close_source(self) -> None:
        if self._source is not None:
            self._source.close()
        self._path, self._source, self._stat, self._reindexed = None, None, None, None

    def close(self) -> None:
        with self._lock:
            self._close_source()

    def _span(self, source: BinaryIO, stat: os.stat_result, item: RepositoryEntry) -> Tuple[int, int]:
        assert item._origin is not None  # the caller checked it
        file, index = item._origin
        if (stat.st_dev, stat.st_ino, stat.st_size) == (file.device, file.inode, file.size):
            return cast(Tuple[int, int], file.spans[index])
        # The file was replaced after it was indexed, so its offsets are not ours. Index the file that this handle
        # holds, which cannot change under us, and take the elements from it.
        if self._reindexed is None:
            source.seek(0)  # earlier elements moved the position
            current = ManifestManager._scan(source)  # pylint: disable=protected-access
            self._reindexed = {
                other.identifier: span for other, span in reversed(list(zip(current.entries, current.spans)))
            }
        span = self._reindexed.get(item.identifier)
        if span is None:
            raise ManifestDataFetchFailed(f"Extension {item.identifier} is not in the catalog copy anymore")
        return span

    def read(self, item: RepositoryEntry) -> RepositoryEntry:
        """Returns the entry with its readmes, read from its file"""
        if item._origin is None:
            raise ManifestDataFetchFailed(f"The catalog copy that holds extension {item.identifier} is not on the disk")
        path = item._origin[0].path
        with self._lock:
            try:
                if self._path != path or self._source is None or self._stat is None:
                    self._close_source()
                    opened = path.open("rb")
                    self._path, self._source, self._stat = path, opened, os.fstat(opened.fileno())
                assert self._source is not None and self._stat is not None
                span = self._span(self._source, self._stat, item)
                self._source.seek(span[0])
                raw = self._source.read(span[1])
            except OSError as e:
                raise ManifestDataFetchFailed(f"Unable to read catalog copy {path}: {e!r}") from e
            except ValueError as e:
                raise ManifestDataParseFailed(f"Unable to parse catalog copy {path}: {e!r}") from e
        return ManifestManager._parse_element(item, raw, path)  # pylint: disable=protected-access


class Download(NamedTuple):
    temp: Path
    etag: Optional[str]
    scan: Scan


@dataclass
class CatalogEntry:
    data: List[RepositoryEntry]
    etag: Optional[str]
    # time.monotonic() deadline. An entry past it is still served, while a refresh runs in the background.
    expires: float
    # time.time() of the last check that worked, to tell the user how old the copy is
    checked: float
    # Hash of the file, so an unchanged body is not written to the disk again
    digest: Optional[str]


def describe_error(error: Exception) -> str:
    # A bare TimeoutError has an empty message, and an empty error hides the warning of its source in the UI
    return str(error) or type(error).__name__


class ManifestManager:
    """
    Class responsible for fetching and managing extension manifests.
    """

    _instance: Optional["ManifestManager"] = None
    _manager: Manager = Manager(SERVICE_NAME, SettingsV2)
    _settings = _manager.settings
    _downloads: Dict[str, "asyncio.Task[List[RepositoryEntry]]"] = {}
    # Last load failure per source identifier, so listings without data can report it with no download
    _source_errors: Dict[str, str] = {}
    _memory: Dict[str, CatalogEntry] = {}
    _loads: Dict[str, "asyncio.Task[Optional[CatalogEntry]]"] = {}
    # Why the last background refresh of a URL failed, while we answer from an old copy
    _refresh_errors: Dict[str, str] = {}
    # Counts the removals of a URL, so a refresh that was running during one can tell
    _generations: Dict[str, int] = {}

    def __init__(self) -> None:
        raise RuntimeError("This class should not be instantiated, use ManifestManager.instance() instead")

    @classmethod
    def _get_settings(cls) -> List[ManifestSettings]:
        return cast(List[ManifestSettings], sorted(cls._settings.manifests, key=lambda x: x.priority))

    @classmethod
    def _get_settings_by_identifier(cls, identifier: str) -> ManifestSettings:
        manifest = next(filter(lambda x: x.identifier == identifier, cls._settings.manifests), None)
        if not manifest:
            raise ManifestNotFound(f"Manifest with identifier {identifier} not found")
        return cast(ManifestSettings, manifest)

    @classmethod
    def _set_default_manifests(cls) -> None:
        for source in DEFAULT_MANIFESTS:
            identifier = source["identifier"]
            name = source["name"]
            url = source["url"]

            # If already exists only update the name and url otherwise add it
            try:
                manifest = cls._get_settings_by_identifier(identifier)
                manifest.url = url
                manifest.name = name
            except ManifestNotFound:
                cls._settings.manifests.append(
                    ManifestSettings(
                        identifier=identifier,
                        enabled=True,
                        priority=len(cls._settings.manifests),
                        factory=True,
                        name=name,
                        url=url,
                    )
                )
        cls._manager.save()

    @classmethod
    def instance(cls) -> "ManifestManager":
        if cls._instance is None:
            cls._instance = cls.__new__(cls)
            cls._set_default_manifests()
            cls._remove_unused_catalog_files()

        return cls._instance

    @classmethod
    def _catalog_path(cls, url: str) -> Path:
        return Path(cls._manager.config_folder) / f"catalog-{hashlib.sha256(url.encode()).hexdigest()[:16]}.json"

    @classmethod
    def _etag_path(cls, url: str) -> Path:
        return cls._catalog_path(url).with_suffix(".etag")

    @staticmethod
    def _scan(source: BinaryIO) -> Scan:
        """Reads a catalog, a JSON list, one element at a time. Keeps each element without its readmes, with the
        offset and length of its bytes in the file, so a readme can be read later without loading the rest."""
        decoder = json.JSONDecoder()
        utf8 = codecs.getincrementaldecoder("utf-8")()
        digest = hashlib.sha256()
        text = ""
        base = 0  # offset in the file of the first byte of `text`
        at_end = False

        def fill() -> None:
            nonlocal text, at_end
            raw = source.read(max(SCAN_CHUNK, len(text)))  # an element longer than a chunk makes the next read longer
            digest.update(raw)
            at_end = not raw
            text += utf8.decode(raw, final=at_end)

        def skip_whitespace(index: int) -> int:
            while True:
                while index < len(text) and text[index] in JSON_WHITESPACE:
                    index += 1
                if index < len(text) or at_end:
                    return index
                fill()

        index = skip_whitespace(0)
        if text[index : index + 1] != "[":
            raise ValueError("A catalog must be a JSON list")
        index += 1
        entries: List[RepositoryEntry] = []
        spans: List[Tuple[int, int]] = []
        while True:
            index = skip_whitespace(index)
            if text[index : index + 1] == "]":
                break
            if entries:
                if text[index : index + 1] != ",":
                    raise ValueError(f"Expected a comma after element {len(entries)}")
                index = skip_whitespace(index + 1)
            while True:
                try:
                    element, end = decoder.raw_decode(text, index)
                    break
                except json.JSONDecodeError:
                    if at_end:
                        raise
                    fill()
            spans.append((base + len(text[:index].encode()), len(text[index:end].encode())))
            entries.append(RepositoryEntry.parse_obj(element).without_readme())
            base += len(text[:end].encode())
            text, index = text[end:], 0
        if skip_whitespace(index + 1) < len(text):  # also reads the rest of the file, for the hash
            raise ValueError("Unexpected data after the catalog list")
        return Scan(entries, spans, digest.hexdigest())

    @staticmethod
    def _attach_origin(path: Path, stat: os.stat_result, scan: Scan) -> None:
        file = CatalogFile(path, stat.st_dev, stat.st_ino, stat.st_size, scan.spans)
        for index, item in enumerate(scan.entries):
            item._origin = (file, index)  # pylint: disable=protected-access

    @classmethod
    def _read_etag(cls, url: str, digest: str) -> Optional[str]:
        """The etag is only good for the body it was stored with"""
        path = cls._etag_path(url)
        try:
            stored = json.loads(path.read_text())
            return cast(Optional[str], stored["etag"]) if stored["digest"] == digest else None
        except FileNotFoundError:
            return None
        except Exception as e:
            logger.warning(f"Ignoring unreadable etag file {path}, the catalog will be downloaded again: {e!r}")
            return None

    @classmethod
    def _read_disk_copy(cls, url: str) -> Optional[CatalogEntry]:
        path = cls._catalog_path(url)
        if not path.exists():
            return None
        try:
            with path.open("rb") as source:
                stat = os.fstat(source.fileno())
                scan = cls._scan(source)
            cls._attach_origin(path, stat, scan)
            return CatalogEntry(scan.entries, cls._read_etag(url, scan.digest), 0.0, stat.st_mtime, scan.digest)
        except Exception as e:
            logger.warning(f"Ignoring unreadable catalog copy {path} of {url}, downloading it again: {e!r}")
            return None

    @classmethod
    def _temp_path(cls, url: str) -> Path:
        # A name of its own per write, so two writers never share a file. The startup sweep removes leftovers.
        return cls._catalog_path(url).with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")

    @staticmethod
    async def _on_disk(func: Callable[..., Any], *args: Any) -> Any:
        """Runs a disk step off the loop. A disk error is a failed fetch, not an unknown error of the host"""
        try:
            return await asyncio.to_thread(func, *args)
        except OSError as e:
            raise ManifestDataFetchFailed(f"Unable to store the catalog download on the disk: {e!r}") from e

    @staticmethod
    def _open_temp(temp: Path) -> BinaryIO:
        return temp.open("wb")

    @staticmethod
    def _remove_temp(temp: Path) -> None:
        try:
            temp.unlink(missing_ok=True)
        except OSError as e:  # a read-only disk refuses even this, and must not hide the error that came first
            logger.warning(f"Unable to remove temporary catalog file {temp}: {e!r}")

    @classmethod
    def _write_etag(cls, url: str, etag: Optional[str], digest: str) -> None:
        path = cls._etag_path(url)
        temp = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        try:
            with temp.open("w") as f:
                json.dump({"etag": etag, "digest": digest}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)
        except BaseException:
            cls._remove_temp(temp)
            raise

    @classmethod
    def _write_disk_copy(cls, url: str, temp: Path, etag: Optional[str], scan: Scan) -> Optional[str]:
        """Moves the downloaded file in place of the copy and stores its etag.
        Returns why the copy could not be stored, or None"""
        path = cls._catalog_path(url)
        try:
            descriptor = os.open(temp, os.O_RDONLY)
            try:
                os.fsync(descriptor)
                stat = os.fstat(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temp, path)
            cls._attach_origin(path, stat, scan)
            cls._write_etag(url, etag, scan.digest)
        except Exception as e:
            logger.warning(f"Unable to store catalog copy {path} of {url}: {e!r}")
            cls._remove_temp(temp)
            return f"The catalog copy could not be saved to disk, so a restart needs the network: {e}"
        return None

    @classmethod
    def _touch_disk_copy(cls, url: str) -> Optional[str]:
        """Marks the copy as checked now, so its age after a restart counts from the last good check.
        Returns why it could not, or None"""
        path = cls._catalog_path(url)
        try:
            os.utime(path)
        except OSError as e:
            logger.warning(f"Unable to mark catalog copy {path} as checked, its age text will be older: {e!r}")
            return f"The catalog copy could not be marked as checked, so its age after a restart will be older: {e}"
        return None

    @classmethod
    def _save_disk_copy(
        cls, url: str, downloaded: Download, stale: Optional[CatalogEntry]
    ) -> Tuple[List[RepositoryEntry], Optional[str], Optional[str]]:
        """Moves the downloaded file in place, or only touches the copy when the hash is the same.
        Returns the entries to keep, the hash (None when a disk step failed) and why it failed, or None"""
        temp, etag, scan = downloaded
        if stale is not None and scan.digest == stale.digest:
            cls._remove_temp(temp)
            error = cls._touch_disk_copy(url)
            if error is None and etag != stale.etag:
                try:
                    cls._write_etag(url, etag, scan.digest)
                except Exception as e:
                    logger.warning(f"Unable to store the etag of the catalog copy of {url}: {e!r}")
                    error = f"The catalog copy could not be saved to disk, so a restart needs the network: {e}"
            return stale.data, (None if error else scan.digest), error
        error = cls._write_disk_copy(url, temp, etag, scan)
        return scan.entries, (None if error else scan.digest), error

    @staticmethod
    def _read_full_entries(items: List[RepositoryEntry]) -> List[RepositoryEntry]:
        reader = ElementReader()
        try:
            return [reader.read(item) for item in items]
        finally:
            reader.close()

    @staticmethod
    def _parse_element(item: RepositoryEntry, raw: bytes, path: Path) -> RepositoryEntry:
        try:
            full = RepositoryEntry.parse_obj(json.loads(raw.decode("utf-8")))
        except ValueError as e:
            raise ManifestDataParseFailed(f"Unable to parse extension {item.identifier} in {path}: {e!r}") from e
        if full.identifier != item.identifier:
            raise ManifestDataParseFailed(f"Catalog copy {path} changed while it was read")
        return full

    async def _with_readmes(self, entries: List[RepositoryEntry]) -> List[RepositoryEntry]:
        return await asyncio.to_thread(self._read_full_entries, entries)

    @staticmethod
    def _check_readable(items: List[RepositoryEntry]) -> None:
        opened: Set[Path] = set()
        for item in items:
            if item._origin is None:
                raise ManifestDataFetchFailed(
                    f"The catalog copy that holds extension {item.identifier} is not on the disk"
                )
            path = item._origin[0].path
            if path not in opened:
                try:
                    with path.open("rb"):
                        opened.add(path)
                except OSError as e:
                    raise ManifestDataFetchFailed(f"Unable to read catalog copy {path}: {e!r}") from e

    async def check_readable(self, entries: List[RepositoryEntry]) -> None:
        """Raises when the file of an entry is missing. Call it before a stream starts: after the first chunk the
        status is sent, so only here a missing file still gives an error status."""
        await asyncio.to_thread(self._check_readable, entries)

    @staticmethod
    def _json_text(value: Any) -> str:
        """The text FastAPI makes for the body of a route that returns `value`"""
        content = jsonable_encoder(value)
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":"))
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate from a \ud800 escape: the escape is valid JSON, the bytes are not
            text = json.dumps(content, ensure_ascii=True, allow_nan=False, indent=None, separators=(",", ":"))
        return text

    @classmethod
    def _read_json_text(cls, reader: ElementReader, item: RepositoryEntry) -> str:
        return cls._json_text(reader.read(item))

    async def _stream_entries(self, entries: List[RepositoryEntry]) -> AsyncGenerator[str, None]:
        """An error after the first chunk cannot change the status: the stream stops with no closing bracket and the
        client sees a broken response."""
        reader = ElementReader()
        try:
            yield "["
            for position, item in enumerate(entries):
                text = await asyncio.to_thread(self._read_json_text, reader, item)
                yield f",{text}" if position else text
            yield "]"
        except Exception as e:
            logger.error(f"A catalog listing stopped in the middle of its response: {e!r}")
            raise
        finally:
            reader.close()

    async def _stream_manifest(self, manifest: Manifest) -> AsyncGenerator[str, None]:
        if manifest.data is None:
            yield self._json_text(manifest)
            return
        head, tail = self._json_text(manifest.copy(update={"data": None})).split('"data":null', 1)
        yield f'{head}"data":'
        async with aclosing(self._stream_entries(manifest.data)) as chunks:
            async for chunk in chunks:
                yield chunk
        yield tail

    async def _stream_manifests(self, manifests: List[Manifest]) -> AsyncGenerator[str, None]:
        yield "["
        for position, manifest in enumerate(manifests):
            if position:
                yield ","
            async with aclosing(self._stream_manifest(manifest)) as chunks:
                async for chunk in chunks:
                    yield chunk
        yield "]"

    async def stream_entries(self, entries: List[RepositoryEntry]) -> AsyncIterator[str]:
        """The JSON list of entries whose readmes are read from the files, one element at a time, so the response is
        never in memory as a whole. The files are checked first: after the first chunk the status is sent."""
        await self.check_readable(entries)
        return self._stream_entries(entries)

    async def stream_manifest(self, manifest: Manifest) -> AsyncIterator[str]:
        """The JSON of a manifest whose data entries hold no readmes, with the readmes read from the files"""
        await self.check_readable(manifest.data or [])
        return self._stream_manifest(manifest)

    async def stream_manifests(self, manifests: List[Manifest]) -> AsyncIterator[str]:
        await self.check_readable([entry for manifest in manifests for entry in manifest.data or []])
        return self._stream_manifests(manifests)

    @classmethod
    def _remove_unused_catalog_files(cls) -> None:
        used = {
            path.name
            for source in cls._settings.manifests
            for path in (cls._catalog_path(source.url), cls._etag_path(source.url))
        }
        for path in Path(cls._manager.config_folder).glob("catalog-*"):
            if path.name in used:
                continue
            reason = "leftover temporary file" if path.suffix == ".tmp" else "no source uses its URL"
            logger.info(f"Removing catalog file {path}: {reason}")
            try:
                path.unlink()
            except OSError as e:
                logger.warning(f"Unable to remove catalog file {path}: {e!r}")

    @classmethod
    def _forget_unused_catalog(cls, url: str) -> None:
        if any(source.url == url for source in cls._settings.manifests):
            return
        cls._generations[url] = cls._generations.get(url, 0) + 1
        cls._memory.pop(url, None)
        cls._refresh_errors.pop(url, None)
        cls._catalog_path(url).unlink(missing_ok=True)
        cls._etag_path(url).unlink(missing_ok=True)

    def _is_wanted(self, url: str, generation: int, adding: bool = False) -> bool:
        """A catalog may be stored only while a source uses its URL (a source that is being added is not in the
        settings yet) and the URL was not forgotten since `generation`. Call it with no await before the store."""
        return self._generations.get(url, 0) == generation and (
            adding or any(source.url == url for source in self._settings.manifests)
        )

    async def _load_disk_copy(self, url: str) -> Optional[CatalogEntry]:
        generation = self._generations.get(url, 0)
        entry = await asyncio.to_thread(self._read_disk_copy, url)
        if entry is not None and self._is_wanted(url, generation):
            self._memory[url] = entry
        return entry

    async def _fetch_manifest_data(self, url: str) -> List[RepositoryEntry]:
        entry = self._memory.get(url)
        if entry is None:
            # Callers that arrive together share one read, because each read parses the whole catalog.
            load = self._loads.get(url)
            if load is None:
                load = asyncio.create_task(self._load_disk_copy(url))
                self._loads[url] = load
                load.add_done_callback(lambda _: self._loads.pop(url, None))
            entry = await asyncio.shield(load)
        if entry is not None and entry.expires > time.monotonic():
            return entry.data

        # Concurrent callers share one download task per URL. The refresh of a copy we already hold runs in the
        # background, so only the callers without any copy wait for the network.
        task = self._downloads.get(url)
        if task is None:
            task = asyncio.create_task(self._refresh_manifest_data(url, entry))
            self._downloads[url] = task
            task.add_done_callback(lambda _: self._downloads.pop(url, None))
        if entry is not None:
            return entry.data
        return await asyncio.shield(task)

    async def _refresh_manifest_data(
        self, url: str, stale: Optional[CatalogEntry], validate: bool = False
    ) -> List[RepositoryEntry]:
        generation = self._generations.get(url, 0)
        try:
            downloaded = await self._download_manifest_data(url, stale.etag if stale else None)
        except Exception as e:
            if stale is None or validate:
                raise
            logger.warning(f"Unable to refresh catalog {url}, keeping the copy we have: {e}")
            stale.expires = time.monotonic() + MANIFEST_RETRY_DELAY
            if self._is_wanted(url, generation):
                age = timedelta(seconds=max(0, int(time.time() - stale.checked)))
                self._refresh_errors[url] = f"Refresh failed, showing the copy from the last good check {age} ago: {e}"
            return stale.data

        # All disk work comes first. After the last await, the check and the stores below run with no await between.
        if downloaded is None:
            assert stale is not None
            data, etag, digest = stale.data, stale.etag, stale.digest
            disk_error = await asyncio.to_thread(self._touch_disk_copy, url)
            if disk_error:
                etag, digest = None, None  # the copy is not on the disk, so the next refresh downloads and writes it
        else:
            etag = downloaded.etag
            data, digest, disk_error = await asyncio.to_thread(self._save_disk_copy, url, downloaded, stale)
            if digest is None:
                etag = None  # the write failed, so the next refresh downloads again and retries it
        if not self._is_wanted(url, generation, validate):
            # The source was removed or changed while we worked. If no source uses the URL now, the copy goes.
            self._forget_unused_catalog(url)
            return data
        if disk_error:
            self._refresh_errors[url] = disk_error
        else:
            self._refresh_errors.pop(url, None)
        self._memory[url] = CatalogEntry(data, etag, time.monotonic() + MANIFEST_CACHE_TTL, time.time(), digest)
        return data

    async def _download_manifest_data(self, url: str, etag: Optional[str]) -> Optional[Download]:
        """Streams the body into a temporary file and reads its elements. Returns the file, the etag and the
        entries, or None when the host says the copy is current. The caller owns the file."""
        try:
            async with aiohttp.ClientSession(timeout=MANIFEST_DOWNLOAD_TIMEOUT) as session:
                headers = {"Accept": "application/json"}
                if etag:
                    headers["If-None-Match"] = etag
                try:
                    async with session.get(url, headers=headers) as resp:
                        if resp.status == 304 and etag:
                            return None
                        if resp.status != 200:
                            raise ManifestDataFetchFailed(
                                f"Failed to fetch manifest data from {url} with status {resp.status}"
                            )

                        temp = self._temp_path(url)
                        try:
                            # a stalled body times out here, outside the parse try
                            target = await self._on_disk(self._open_temp, temp)
                            try:
                                async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK):
                                    await self._on_disk(target.write, chunk)
                            finally:
                                await self._on_disk(target.close)
                            try:
                                scan = await asyncio.to_thread(self._scan_file, temp)
                            except Exception as e:
                                raise ManifestDataParseFailed(f"Failed to parse manifest data from {url}") from e
                        except BaseException:
                            self._remove_temp(temp)
                            raise
                        return Download(temp, resp.headers.get("ETag"), scan)
                except aiohttp.InvalidURL as e:
                    raise ManifestInvalidURL(f"Invalid URL {url}") from e
        except asyncio.TimeoutError as e:
            raise ManifestBackendOffline(
                f"Unable to fetch manifest from {url}, no data for {MANIFEST_DOWNLOAD_TIMEOUT.sock_read} s "
                f"(connect limit {MANIFEST_DOWNLOAD_TIMEOUT.sock_connect} s)"
            ) from e
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as e:
            raise ManifestBackendOffline("Unable to fetch manifest, backend is offline") from e

    @classmethod
    def _scan_file(cls, path: Path) -> Scan:
        with path.open("rb") as source:
            return cls._scan(source)

    async def _fetch_manifest(
        self, settings: ManifestSettings, fetch_data: bool = True, validate: bool = False, readme: bool = True
    ) -> Manifest:
        manifest = Manifest(
            identifier=settings.identifier,
            name=settings.name,
            url=settings.url,
            priority=settings.priority,
            enabled=settings.enabled,
            factory=settings.factory,
            error=self._source_errors.get(settings.identifier) or self._refresh_errors.get(settings.url),
        )

        if fetch_data:
            try:
                if validate:
                    # With a copy, the check is a conditional request: a 304 proves the host answers at no cost.
                    copy = self._memory.get(settings.url) or await self._load_disk_copy(settings.url)
                    manifest.data = await self._refresh_manifest_data(settings.url, copy, validate=True)
                else:
                    manifest.data = await self._fetch_manifest_data(settings.url)
                if readme:
                    manifest.data = await self._with_readmes(manifest.data)
            except Exception as error:
                self._source_errors[settings.identifier] = describe_error(error)
                raise
            self._source_errors.pop(settings.identifier, None)
            manifest.error = self._refresh_errors.get(settings.url)

        return manifest

    async def fetch(self, fetch_data: bool, enabled: bool = False, readme: bool = True) -> List[Manifest]:
        settings: List[ManifestSettings] = self._get_settings()

        if enabled:
            settings = [source for source in settings if source.enabled]

        results = await asyncio.gather(
            *[self._fetch_manifest(source, fetch_data, readme=readme) for source in settings],
            return_exceptions=True,
        )

        manifests: List[Manifest] = []
        for source, result in zip(settings, results):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                logger.warning(f"Skipping unreachable manifest source {source.identifier} ({source.url}): {result}")
                manifests.append(await self._fetch_manifest(source, fetch_data=False))
            else:
                manifests.append(cast(Manifest, result))
        return manifests

    async def fetch_by_identifier(self, identifier: str, fetch_data: bool, readme: bool = True) -> Manifest:
        settings = self._get_settings_by_identifier(identifier)

        return await self._fetch_manifest(settings, fetch_data, readme=readme)

    async def fetch_consolidated(self, readme: bool = True) -> List[RepositoryEntry]:
        # The catalog in memory has no readmes: a listing that returns them reads them from the file at the end.
        manifests = await self.fetch(fetch_data=True, enabled=True, readme=False)

        consolidated = []
        seen_identifiers: Set[str] = set()
        for manifest in manifests:
            if manifest.data is not None:
                new_entries = [entry for entry in manifest.data if entry.identifier not in seen_identifiers]
                consolidated.extend(new_entries)
                seen_identifiers.update(entry.identifier for entry in new_entries)

        return await self._with_readmes(consolidated) if readme else consolidated

    def _raise_in_default_source(self, identifier: str) -> None:
        default_identifiers = [source["identifier"] for source in DEFAULT_MANIFESTS]

        if identifier in default_identifiers:
            raise ManifestOperationNotAllowed(f"Operation is not allowed in default manifest [{identifier}]")

    @staticmethod
    def not_on_default_manifest(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        async def wrapper(self: "ManifestManager", identifier: str, *args: Tuple[Any], **kwargs: dict[str, Any]) -> Any:
            self._raise_in_default_source(identifier)
            return await func(self, identifier, *args, **kwargs)

        return wrapper

    async def add_source(self, source: ManifestSource, validate_url: bool, readme: bool = True) -> Manifest:
        manifests = self._get_settings()

        if any(manifest.name == source.name and manifest.url == source.url for manifest in manifests):
            raise ManifestOperationNotAllowed(
                f"Manifest source with name [{source.name}] and url [{source.url}] already exists"
            )

        new_manifest_settings = ManifestSettings(
            identifier=str(uuid.uuid4()),
            priority=len(manifests),
            factory=False,
            enabled=source.enabled,
            url=source.url,
            name=source.name,
        )

        new_manifest = await self._fetch_manifest(new_manifest_settings, validate_url, validate=True, readme=readme)
        if not readme and new_manifest.data:
            await self.check_readable(new_manifest.data)  # the caller streams the readmes: a stream cannot fail late

        self._settings.manifests.append(new_manifest_settings)
        self._manager.save()

        return new_manifest

    @not_on_default_manifest
    async def remove_source(self, identifier: str) -> None:
        manifest = self._get_settings_by_identifier(identifier)
        self._source_errors.pop(identifier, None)
        self._settings.manifests.remove(manifest)
        self._manager.save()
        self._forget_unused_catalog(manifest.url)

    @not_on_default_manifest
    async def update_source(self, identifier: str, source: UpdateManifestSource, validate_url: bool) -> None:
        manifest = self._get_settings_by_identifier(identifier)
        self._source_errors.pop(identifier, None)
        old_url = manifest.url

        manifest.name = source.name if source.name is not None else manifest.name
        manifest.url = source.url if source.url is not None else manifest.url
        manifest.enabled = source.enabled if source.enabled is not None else manifest.enabled

        if validate_url:
            await self._fetch_manifest(manifest, validate=True, readme=False)

        self._manager.save()
        if manifest.url != old_url:
            self._forget_unused_catalog(old_url)

    def _set_enabled(self, identifier: str, enabled: bool) -> None:
        manifest = self._get_settings_by_identifier(identifier)
        manifest.enabled = enabled
        self._manager.save()

    async def enable_source(self, identifier: str) -> None:
        self._set_enabled(identifier, True)

    async def disable_source(self, identifier: str) -> None:
        self._set_enabled(identifier, False)

    async def order_source(self, identifier: str, order: int) -> None:
        manifest = self._get_settings_by_identifier(identifier)
        manifest.priority = order

        manifests = self._get_settings()
        if manifest in manifests:
            manifests.remove(manifest)

        manifests.insert(min(order, len(manifests)), manifest)

        for i, m in enumerate(manifests):
            m.priority = i

        self._settings.manifests = manifests
        self._manager.save()

    async def order_sources(self, identifiers: List[str]) -> None:
        manifests = self._get_settings()
        manifest_record = {manifest.identifier: manifest for manifest in manifests}

        ordered_manifests = []
        for order, identifier in enumerate(identifiers):
            if identifier in manifest_record:
                manifest = manifest_record[identifier]
                manifest.priority = order
                ordered_manifests.append(manifest)
            else:
                raise ManifestNotFound(f"Manifest with identifier {identifier} not found")

        for manifest in manifests:
            if manifest.identifier not in identifiers:
                manifest.priority = len(ordered_manifests)
                ordered_manifests.append(manifest)

        self._settings.manifests = ordered_manifests
        self._manager.save()

    async def fetch_extension(self, extension_id: str, manifest_id: Optional[str] = None) -> Optional[RepositoryEntry]:
        manifest = []
        if manifest_id is None:
            # Only fetch enabled sources already sorted by priority
            manifest = await self.fetch_consolidated(readme=False)
        else:
            manifest = (await self.fetch_by_identifier(manifest_id, fetch_data=True, readme=False)).data or []

        return next((ext for ext in manifest if ext.identifier == extension_id), None)

    @staticmethod
    def versions_from_entry(ext: RepositoryEntry, stable: bool) -> List[str]:
        if not ext.versions:
            return []

        def valid_semver(string: str) -> Optional[semver.VersionInfo]:
            # We want to allow versions to be prefixed with a 'v'.
            if string.startswith("v"):
                string = string[1:]
            try:
                return semver.VersionInfo.parse(string)
            except ValueError:
                return None

        tagged = []
        for tag in ext.versions:
            version = valid_semver(tag)
            if version is not None:
                tagged.append((version, tag))
        tagged.sort(key=lambda item: item[0], reverse=True)
        if stable:
            tagged = [(version, tag) for version, tag in tagged if not version.prerelease]
        return [tag for _, tag in tagged]

    async def fetch_latest_extension_version(
        self, extension_id: str, stable: bool, manifest_id: Optional[str] = None
    ) -> Optional[ExtensionVersion]:
        ext = await self.fetch_extension(extension_id, manifest_id)
        if not ext or not ext.versions:
            return None

        versions = self.versions_from_entry(ext, stable)

        return ext.versions.get(versions[0]) if versions else None

    async def fetch_extension_version(
        self, extension_id: str, tag: str, readme: bool = False
    ) -> Optional[ExtensionVersion]:
        ext = await self.fetch_extension(extension_id)
        if not ext:
            return None
        if readme:
            ext = (await self._with_readmes([ext]))[0]

        return (
            ext.versions.get(tag)
            or ext.versions.get(f"v{tag}")
            or (ext.versions.get(tag[1:]) if tag.startswith("v") else None)
        )
