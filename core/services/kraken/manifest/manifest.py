import asyncio
import uuid
from copy import deepcopy
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, cast

import aiohttp
import semver
from aiocache import cached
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
    ManifestSource,
    RepositoryEntry,
    UpdateManifestSource,
)
from settings import ManifestSettings, settings_manager

MANIFEST_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)


def describe_error(error: Exception) -> str:
    # A bare TimeoutError has an empty message, and an empty error hides the warning of its source in the UI
    return str(error) or type(error).__name__


class ManifestManager:
    """
    Class responsible for fetching and managing extension manifests.
    """

    _instance: Optional["ManifestManager"] = None
    _manager: Manager = settings_manager
    _settings = _manager.settings
    _downloads: Dict[str, "asyncio.Task[List[RepositoryEntry]]"] = {}
    # Last load failure per source identifier, so listings without data can report it with no download
    _source_errors: Dict[str, str] = {}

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

        return cls._instance

    @cached(ttl=3600, namespace="manifest")
    async def _fetch_manifest_data(self, url: str) -> List[RepositoryEntry]:
        # aiocache's @cached has no lock, so concurrent cache misses share one download here.
        task = self._downloads.get(url)
        if task is None:
            task = asyncio.create_task(self._download_manifest_data(url))
            self._downloads[url] = task
            task.add_done_callback(lambda _: self._downloads.pop(url, None))
        return await asyncio.shield(task)

    async def _download_manifest_data(self, url: str) -> List[RepositoryEntry]:
        try:
            async with aiohttp.ClientSession(timeout=MANIFEST_DOWNLOAD_TIMEOUT) as session:
                headers = {"Accept": "application/json"}
                try:
                    async with session.get(url, headers=headers) as resp:
                        if resp.status != 200:
                            raise ManifestDataFetchFailed(
                                f"Failed to fetch manifest data from {url} with status {resp.status}"
                            )

                        await resp.read()  # a stalled body times out here, outside the parse try
                        try:
                            return ManifestData.parse_obj(await resp.json(content_type=None)).__root__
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

    async def _fetch_manifest(self, settings: ManifestSettings, fetch_data: bool = True) -> Manifest:
        manifest = Manifest(
            identifier=settings.identifier,
            name=settings.name,
            url=settings.url,
            priority=settings.priority,
            enabled=settings.enabled,
            factory=settings.factory,
            error=self._source_errors.get(settings.identifier),
        )

        if fetch_data:
            try:
                manifest.data = await self._fetch_manifest_data(settings.url)
            except Exception as error:
                self._source_errors[settings.identifier] = describe_error(error)
                raise
            self._source_errors.pop(settings.identifier, None)
            manifest.error = None

        return manifest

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

        new_manifest = await self._fetch_manifest(new_manifest_settings, validate_url)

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

    @not_on_default_manifest
    async def update_source(self, identifier: str, source: UpdateManifestSource, validate_url: bool) -> None:
        if validate_url:
            candidate = deepcopy(self._get_settings_by_identifier(identifier))
            candidate.url = source.url if source.url is not None else candidate.url
            # A new identifier keeps the error of a rejected edit away from the working source
            candidate.identifier = str(uuid.uuid4())
            try:
                await self._fetch_manifest(candidate)
            finally:
                self._source_errors.pop(candidate.identifier, None)

        # Find the row after the check: it can change or go away during it. Write only the fields the caller sent.
        # No await from here to the save.
        manifest = self._get_settings_by_identifier(identifier)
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
