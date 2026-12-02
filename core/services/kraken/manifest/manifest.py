import asyncio
import hashlib
import json
import os
import time
import uuid
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from functools import wraps
from pathlib import Path
from typing import (
    Any,
    Callable,
    DefaultDict,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
    cast,
)

import aiohttp
import semver
from commonwealth.settings.exceptions import SettingsNotSaved
from commonwealth.settings.manager import Manager
from loguru import logger

from config import DEFAULT_MANIFESTS
from manifest.exceptions import (
    ExtensionSourceConflict,
    ManifestBackendOffline,
    ManifestDataFetchFailed,
    ManifestDataParseFailed,
    ManifestInvalidURL,
    ManifestNotFound,
    ManifestOperationNotAllowed,
)
from manifest.models import (
    ConsolidatedEntry,
    ExtensionCandidate,
    ExtensionVersion,
    Manifest,
    ManifestData,
    ManifestDownload,
    ManifestSource,
    RepositoryEntry,
    UpdateManifestSource,
)
from settings import ManifestSettings, settings_manager

MANIFEST_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)
MANIFEST_CACHE_TTL = 3600
# After a failed refresh the stale copy is served this long before the next try. The startup loop asks every 5 s and
# a try can take 30 s to time out, so one try a minute keeps the link free. A link that comes back shows new data fast.
MANIFEST_RETRY_DELAY = 60


@dataclass
class CatalogEntry:
    data: List[RepositoryEntry]
    etag: Optional[str]
    # time.monotonic() deadline. An entry past it is still served, while a refresh runs in the background.
    expires: float
    # time.time() of the last check that worked, to tell the user how old the copy is
    checked: float
    # Hash of the body, so an unchanged body is not written to the disk again
    digest: Optional[str]


def describe_error(error: Exception) -> str:
    # A bare TimeoutError has an empty message, and an empty error hides the warning of its source in the UI
    return str(error) or type(error).__name__


@dataclass
class Download:
    task: "asyncio.Task[List[RepositoryEntry]]"
    # The task answers with its copy when the download fails, so it cannot prove that the host answers
    stale: bool
    # Set when the body starts to arrive. Its total_bytes grows live and counts the decompressed bytes.
    stream: Optional[aiohttp.StreamReader] = None


class ManifestManager:
    """
    Class responsible for fetching and managing extension manifests.
    """

    _instance: Optional["ManifestManager"] = None
    _manager: Manager = settings_manager
    _settings = _manager.settings
    _downloads: Dict[str, Download] = {}
    # Last load failure per source identifier, so listings without data can report it with no download
    _source_errors: Dict[str, str] = {}
    _memory: Dict[str, CatalogEntry] = {}
    _loads: Dict[str, "asyncio.Task[Optional[CatalogEntry]]"] = {}
    # Why the last background refresh of a URL failed, while we answer from an old copy
    _refresh_errors: Dict[str, str] = {}
    # Counts the removals of a URL, so a refresh that was running during one can tell
    _generations: Dict[str, int] = {}
    # One refresh per URL at a time, so the refresh that started last also stores last
    _refresh_locks: DefaultDict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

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
    def _next_priority(cls) -> int:
        return max((manifest.priority for manifest in cls._settings.manifests), default=-1) + 1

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
                        priority=cls._next_priority(),
                        factory=True,
                        name=name,
                        url=url,
                    )
                )
        try:
            cls._manager.save()
        except SettingsNotSaved as error:
            logger.warning(f"Running with the default manifests: {error}")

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
    def _read_disk_copy(cls, url: str) -> Optional[CatalogEntry]:
        path = cls._catalog_path(url)
        if not path.exists():
            return None
        try:
            text = path.read_text()
            stored = json.loads(text)
            data = ManifestData.parse_obj(stored["data"]).__root__
            return CatalogEntry(data, stored["etag"], 0.0, path.stat().st_mtime, cls._digest(text))
        except Exception as e:
            logger.warning(f"Ignoring unreadable catalog copy {path} of {url}, downloading it again: {e!r}")
            return None

    @staticmethod
    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    @classmethod
    def _write_disk_copy(cls, url: str, text: str) -> Optional[str]:
        """Returns why the copy could not be stored, or None"""
        path = cls._catalog_path(url)
        # A name of its own per write, so two writers never share a file. The startup sweep removes leftovers.
        temp = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        try:
            with temp.open("w") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)
        except Exception as e:
            logger.warning(f"Unable to store catalog copy {path} of {url}: {e!r}")
            try:
                temp.unlink(missing_ok=True)
            except OSError as unlink_error:  # a read-only disk refuses even this, and must not hide the error above
                logger.warning(f"Unable to remove temporary catalog file {temp}: {unlink_error!r}")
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
        cls, url: str, etag: Optional[str], payload: Any, stale: Optional[CatalogEntry]
    ) -> Tuple[Optional[str], Optional[str]]:
        """Serializes and hashes the body, then writes it, or only touches the copy when the hash is the same.
        Returns the hash (None when a disk step failed) and why it failed, or None"""
        text = json.dumps({"etag": etag, "data": payload})
        digest = cls._digest(text)
        if stale is not None and digest == stale.digest:
            error = cls._touch_disk_copy(url)
            return (None if error else digest), error
        error = cls._write_disk_copy(url, text)
        return (None if error else digest), error

    @classmethod
    def _remove_unused_catalog_files(cls) -> None:
        used = {cls._catalog_path(source.url).name for source in cls._settings.manifests}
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
        download = self._start_download(url, entry)
        if entry is not None:
            return entry.data
        return await asyncio.shield(download.task)

    def _start_download(self, url: str, copy: Optional[CatalogEntry], validate: bool = False) -> Download:
        """Returns the download of the URL that runs now, or starts one"""
        download = self._downloads.get(url)
        if download is None:
            task = asyncio.create_task(self._refresh_manifest_data(url, copy, validate))
            download = self._downloads[url] = Download(task, stale=copy is not None and not validate)
            task.add_done_callback(lambda _: self._downloads.pop(url, None))
        return download

    def downloads(self) -> List[ManifestDownload]:
        # A refresh in the background of a copy blocks nobody, so a client that waits for a catalog must not wait for it
        return [
            ManifestDownload(url=url, received_bytes=download.stream.total_bytes if download.stream else 0)
            for url, download in self._downloads.items()
            if not download.stale
        ]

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
            data, etag, payload = downloaded
            digest, disk_error = await asyncio.to_thread(self._save_disk_copy, url, etag, payload, stale)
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

    async def _download_manifest_data(
        self, url: str, etag: Optional[str]
    ) -> Optional[Tuple[List[RepositoryEntry], Optional[str], Any]]:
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

                        if download := self._downloads.get(url):
                            download.stream = resp.content
                        await resp.read()  # a stalled body times out here, outside the parse try
                        try:
                            payload = await resp.json(content_type=None)
                            return ManifestData.parse_obj(payload).__root__, resp.headers.get("ETag"), payload
                        except Exception as e:
                            raise ManifestDataParseFailed(f"Failed to parse manifest data from {url}") from e
                except aiohttp.InvalidURL as e:
                    raise ManifestInvalidURL(f"Invalid URL {url}") from e
        except asyncio.TimeoutError as e:
            raise ManifestBackendOffline(
                f"Unable to fetch manifest from {url}, no data for {MANIFEST_DOWNLOAD_TIMEOUT.sock_read} s "
                f"(connect limit {MANIFEST_DOWNLOAD_TIMEOUT.sock_connect} s)"
            ) from e
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as e:
            raise ManifestBackendOffline("Unable to fetch manifest, backend is offline") from e

    async def _fetch_manifest(
        self, settings: ManifestSettings, fetch_data: bool = True, validate: bool = False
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
                    # A refresh that falls back to its copy proves nothing, so wait for it and then check again.
                    # Any other download of the URL answers for the host, so the check joins it.
                    while (running := self._downloads.get(settings.url)) and running.stale:
                        await asyncio.wait([running.task])
                    download = self._start_download(settings.url, self._memory.get(settings.url, copy), validate=True)
                    manifest.data = await asyncio.shield(download.task)
                else:
                    manifest.data = await self._fetch_manifest_data(settings.url)
            except Exception as error:
                self._source_errors[settings.identifier] = describe_error(error)
                raise
            self._source_errors.pop(settings.identifier, None)
            manifest.error = self._refresh_errors.get(settings.url)

        return manifest

    async def _refresh_source(self, source: ManifestSettings) -> None:
        async with self._refresh_locks[source.url]:
            running = self._downloads.get(source.url)
            if running is not None:
                # It began before the refresh, so its store has to land before ours
                await asyncio.wait({running.task})
            await self._fetch_manifest(source, validate=True)

    async def refresh(self) -> None:
        """Check every enabled source again, ignoring the age of its copy. A source that fails keeps its copy."""
        sources = [source for source in self._get_settings() if source.enabled]
        results = await asyncio.gather(*[self._refresh_source(source) for source in sources], return_exceptions=True)
        first_failure: Optional[BaseException] = None
        for source, result in zip(sources, results):
            if isinstance(result, BaseException):
                logger.warning(f"Unable to refresh manifest source {source.identifier} ({source.url}): {result}")
                first_failure = first_failure or result
        if first_failure:
            raise first_failure

    async def fetch(self, fetch_data: bool, enabled: bool = False) -> List[Manifest]:
        settings: List[ManifestSettings] = self._get_settings()

        if enabled:
            settings = [source for source in settings if source.enabled]

        results = await asyncio.gather(
            *[self._fetch_manifest(source, fetch_data) for source in settings],
            return_exceptions=True,
        )

        failures = [result for result in results if isinstance(result, Exception)]
        if failures and len(failures) == len(results):
            raise failures[0]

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

    async def fetch_by_identifier(self, identifier: str, fetch_data: bool) -> Manifest:
        settings = self._get_settings_by_identifier(identifier)

        return await self._fetch_manifest(settings, fetch_data)

    @staticmethod
    def _candidate(manifest: Manifest, entry: RepositoryEntry) -> ExtensionCandidate:
        return ExtensionCandidate(
            manifest=manifest.identifier,
            manifest_name=manifest.name,
            docker=entry.docker,
            name=entry.name,
            tags=list(entry.versions),
        )

    async def fetch_consolidated(self) -> List[ConsolidatedEntry]:
        manifests = await self.fetch(fetch_data=True, enabled=True)

        consolidated: Dict[str, ConsolidatedEntry] = {}
        for manifest in manifests:
            for entry in manifest.data or []:
                kept = consolidated.get(entry.identifier)
                if kept is None:
                    consolidated[entry.identifier] = ConsolidatedEntry(
                        **dict(entry), manifest=manifest.identifier, manifest_name=manifest.name
                    )
                elif entry.docker not in [kept.docker, *(c.docker for c in kept.conflicts)]:
                    kept.conflicts.append(self._candidate(manifest, entry))

        return list(consolidated.values())

    async def fetch_candidates(self, identifier: str) -> List[Tuple[Manifest, RepositoryEntry]]:
        """Every enabled source entry with this identifier, in priority order."""
        manifests = await self.fetch(fetch_data=True, enabled=True)
        return [(m, entry) for m in manifests for entry in m.data or [] if entry.identifier == identifier]

    async def select_extension(
        self,
        identifier: str,
        installed_docker: Optional[str] = None,
        manifest_id: Optional[str] = None,
        tag: Optional[str] = None,
    ) -> Optional[RepositoryEntry]:
        """
        Pick the entry to install or update from. An explicit source wins. Otherwise the priority decides, unless
        sources list different repos: then the installed repo is kept, and with no candidate on it the caller must choose.
        A tag only narrows the result after that choice, so a tag that only another repo has never switches the repo.
        """
        if manifest_id is not None:
            return await self.fetch_extension(identifier, manifest_id)

        candidates = await self.fetch_candidates(identifier)
        if installed_docker is not None and len({entry.docker for _, entry in candidates}) >= 2:
            installed = [(m, entry) for m, entry in candidates if entry.docker == installed_docker]
            if not installed:
                raise ExtensionSourceConflict(
                    identifier, installed_docker, [self._candidate(m, entry).dict() for m, entry in candidates]
                )
            candidates = installed
        if tag is not None:
            candidates = [(m, entry) for m, entry in candidates if self.version_from_entry(entry, tag)]
        return candidates[0][1] if candidates else None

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

    def _raise_if_source_exists(self, source: ManifestSource) -> None:
        if any(manifest.name == source.name and manifest.url == source.url for manifest in self._get_settings()):
            raise ManifestOperationNotAllowed(
                f"Manifest source with name [{source.name}] and url [{source.url}] already exists"
            )

    async def add_source(self, source: ManifestSource, validate_url: bool) -> Manifest:
        self._raise_if_source_exists(source)

        new_manifest_settings = ManifestSettings(
            identifier=str(uuid.uuid4()),
            priority=0,
            factory=False,
            enabled=source.enabled,
            url=source.url,
            name=source.name,
        )

        new_manifest = await self._fetch_manifest(new_manifest_settings, validate_url, validate=True)

        # Other adds can finish during the validation download, so decide these after it
        self._raise_if_source_exists(source)
        new_manifest.priority = new_manifest_settings.priority = self._next_priority()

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
        if validate_url:
            candidate = deepcopy(self._get_settings_by_identifier(identifier))
            candidate.url = source.url if source.url is not None else candidate.url
            # A new identifier keeps the error of a rejected edit away from the working source
            candidate.identifier = str(uuid.uuid4())
            try:
                await self._fetch_manifest(candidate, validate=True)
            finally:
                self._source_errors.pop(candidate.identifier, None)

        # Find the row after the check: it can change or go away during it. Write only the fields the caller sent.
        # No await from here to the save.
        manifest = self._get_settings_by_identifier(identifier)
        old_url = manifest.url
        name = manifest.name if source.name is None else source.name
        url = manifest.url if source.url is None else source.url
        # Only a changed pair is checked: the row never matches itself then, and a row that already copies another
        # one can still be enabled or disabled.
        if (name, url) != (manifest.name, manifest.url):
            self._raise_if_source_exists(ManifestSource(name=name, url=url, enabled=manifest.enabled))
        manifest.name = name
        manifest.url = url
        if source.enabled is not None:
            manifest.enabled = source.enabled
        self._source_errors.pop(identifier, None)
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
        manifest: Sequence[RepositoryEntry]
        if manifest_id is None:
            # Only fetch enabled sources already sorted by priority
            manifest = await self.fetch_consolidated()
        else:
            manifest = (await self.fetch_by_identifier(manifest_id, fetch_data=True)).data or []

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

    @staticmethod
    def version_from_entry(ext: RepositoryEntry, tag: str) -> Optional[ExtensionVersion]:
        return (
            ext.versions.get(tag)
            or ext.versions.get(f"v{tag}")
            or (ext.versions.get(tag[1:]) if tag.startswith("v") else None)
        )

    async def fetch_extension_version(self, extension_id: str, tag: str) -> Optional[ExtensionVersion]:
        ext = await self.fetch_extension(extension_id)
        return self.version_from_entry(ext, tag) if ext else None
