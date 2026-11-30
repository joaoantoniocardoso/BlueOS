import asyncio
import time
import traceback
from typing import Any, Dict, FrozenSet, List, Optional, Set

import aiohttp
from commonwealth.settings.exceptions import SettingsNotSaved
from loguru import logger

from config import DEFAULT_EXTENSIONS
from extension.exceptions import IncompatibleExtension
from extension.extension import Extension
from extension.models import ExtensionSource
from harbor import ContainerManager, DockerCtx
from jobs import JobsManager
from jobs.exceptions import JobNotFound
from jobs.models import Job, JobMethod, JobStatus
from manifest import ManifestManager
from manifest.exceptions import ManifestBackendOffline
from manifest.models import RepositoryEntry
from recovery import (
    fallback_identifier,
    keep_one_enabled_per_identifier,
    recovered_extension_from_inspect,
)
from settings import ExtensionSettings

STABLE_RUN_SECONDS = 60


class Kraken:
    legacy_adopted = False
    # Legacy container names that could not be renamed yet. They are retried and protected from the cleaner.
    unadopted: FrozenSet[str] = frozenset()

    def __init__(self) -> None:
        self.is_running = True
        self.manifest = ManifestManager.instance()

    def _extension_start_try_valid(self, extension: ExtensionSettings) -> bool:
        unique_entry = f"{extension.identifier}{extension.tag}"

        attempts, last_attempt = Extension.start_attempts.get(unique_entry, (0, 0))
        maximum_delay = 600
        minimum_delay = 10
        required_delay = min(minimum_delay * (attempts != 0) + 2**attempts, maximum_delay)

        now = int(time.monotonic())

        # If we found the identifier in the locked entries we skip the extension since its being pulled
        return (
            extension.enabled
            and unique_entry not in Extension.locked_entries
            and extension.container_name() not in Extension.locked_entries
        ) and (unique_entry not in Extension.start_attempts or (now - last_attempt > required_delay))

    async def adopt_legacy_containers(self) -> None:
        """Containers made before names became unique are renamed in place, so they are neither duplicated nor killed.

        Every extension is tried. A failed rename is logged, remembered in `unadopted` and retried on the next call.
        """
        extensions: List[ExtensionSettings] = Extension._fetch_settings()
        failed: Set[str] = set()
        async with DockerCtx() as client:
            for extension in extensions:
                if extension.container_name() in Extension.locked_entries:
                    continue
                try:
                    await ContainerManager.adopt_legacy_container(
                        client, extension.legacy_container_name(), extension.container_name(), extension.fullname()
                    )
                except Exception as e:
                    logger.error(f"Unable to adopt legacy container of {extension.container_name()}: {e}")
                    failed.add(extension.legacy_container_name())
        self.unadopted = frozenset(failed)

    async def init_dead_extensions(self) -> None:
        # This can fail if docker daemon is not running
        try:
            container_names = await ContainerManager.get_running_container_names()
        except Exception as e:
            logger.error(f"Unable to list docker containers: {e}")
            return

        extensions: List[ExtensionSettings] = Extension._fetch_settings()

        running_names = set(container_names)
        now = int(time.monotonic())
        for extension in extensions:
            # A start counts as good only after the container stays up, or a crash loop never backs off
            key = f"{extension.identifier}{extension.tag}"
            if extension.container_name() in running_names and key in Extension.start_attempts:
                if now - Extension.start_attempts[key][1] > STABLE_RUN_SECONDS:
                    Extension.reset_start_attempt(key)

            if not self._extension_start_try_valid(extension):
                continue

            extension_name = extension.container_name()
            if extension_name not in container_names:
                digest = None
                try:
                    version = await self.manifest.fetch_extension_version(extension.identifier, extension.tag)
                    if version:
                        digest = Extension.get_compatible_digest(version, extension.identifier, False)
                    else:
                        logger.warning(
                            f"Dead extension {extension.identifier}:{extension.tag} is external and likely requires authentication"
                        )
                except IncompatibleExtension as e:
                    logger.warning(
                        f"Dead extension {extension.identifier}:{extension.tag} is not compatible anymore: {e}"
                    )
                except ManifestBackendOffline:
                    logger.warning(
                        f"Could not fetch manifest since the backend is offline, will try to start {extension.identifier}:{extension.tag} anyway"
                    )
                except Exception:
                    logger.warning(
                        f"Unable to fetch manifest, will try to start {extension.identifier}:{extension.tag} anyway. Error: {traceback.format_exc()}"
                    )

                try:
                    await (Extension(ExtensionSource.from_settings(extension), digest)).start()
                except Exception:
                    logger.warning(
                        f"Dead extension {extension.identifier}:{extension.tag} could not be started: {traceback.format_exc()}"
                    )

    async def _fetch_catalog(self) -> Dict[str, RepositoryEntry]:
        try:
            entries = await asyncio.wait_for(self.manifest.fetch_consolidated(), timeout=5)
        except Exception as error:
            logger.warning(f"Catalog unavailable: {error}")
            return {}
        return {entry.docker: entry for entry in entries}

    @staticmethod
    def _save_or_report() -> Optional[str]:
        """Returns why the settings were not saved. The list stays in memory, so Kraken runs on it until a restart."""
        try:
            Extension._manager.save()
        except SettingsNotSaved as error:
            logger.error(f"The recovered extensions are kept in memory only, they were not saved: {error}")
            return str(error)
        return None

    async def recover_lost_extensions(self) -> Optional[str]:
        """Returns why the recovered list was not saved, if it was not. Raising would stop the service at start."""
        if Extension._fetch_settings():
            return None

        try:
            inspects = await ContainerManager.inspect_extension_containers()
        except Exception as error:
            logger.error(f"Unable to inspect extension containers for settings recovery: {error}")
            return None
        if not inspects:
            return None

        catalog = await self._fetch_catalog()
        pairs = []
        for inspect in inspects:
            data = recovered_extension_from_inspect(inspect, catalog)
            if data:
                pairs.append((data, inspect))
        recovered = keep_one_enabled_per_identifier(pairs)

        if not recovered:
            logger.warning(
                "Kraken settings have no extensions but extension containers exist and could not be recovered"
            )
            return None

        logger.warning(
            "Kraken settings were empty while extension containers still exist; recovering "
            + ", ".join(f"{ext.identifier}:{ext.tag}" for ext in recovered)
        )
        Extension._settings.extensions = recovered
        not_saved = self._save_or_report()

        # A second tag that was still running would otherwise keep running next to the enabled one
        for ext in [ext for ext in recovered if not ext.enabled]:
            try:
                await Extension(ExtensionSource.from_settings(ext)).disable()
            except Exception as error:
                logger.warning(f"Unable to stop recovered extension {ext.identifier}:{ext.tag}: {error}")
        return not_saved

    async def reconcile_recovered_identifiers(self) -> Optional[str]:
        """Recovery can only guess identifiers while the catalog is unreachable, so fix them once it is."""
        guessed = [
            ext
            for ext in Extension._fetch_settings()
            if ext.identifier == fallback_identifier(ext.docker) and ext.name == ext.docker.rsplit("/", 1)[-1]
        ]
        if not guessed:
            return None

        catalog = await self._fetch_catalog()
        changed = False
        for ext in guessed:
            entry = catalog.get(ext.docker)
            if not entry or (entry.identifier, entry.name) == (ext.identifier, ext.name):
                continue
            if any(
                other is not ext and other.identifier == entry.identifier and other.tag == ext.tag
                for other in Extension._fetch_settings()
            ):
                continue
            logger.info(f"Rebinding recovered extension {ext.identifier}:{ext.tag} to {entry.identifier}")
            ext.identifier = entry.identifier
            ext.name = entry.name
            changed = True
        return self._save_or_report() if changed else None

    async def fetch_default_extension_data(self, url: str) -> Any:
        async with aiohttp.ClientSession() as session:
            headers = {"Accept": "application/json"}
            async with session.get(url, headers=headers) as resp:
                resp.raise_for_status()
                return await resp.json()

    def is_install_default_ext_job_created(self, identifier: str) -> bool:
        try:
            job = JobsManager.get_by_identifier(identifier)
        except JobNotFound:
            return False
        return job.status != JobStatus.FAILED

    async def setup_default_extensions(self) -> None:
        extensions: List[ExtensionSettings] = Extension._fetch_settings()
        for ext in [
            ext
            for ext in DEFAULT_EXTENSIONS
            if not any(ext["identifier"] == extension.identifier for extension in extensions)
        ]:
            job_id = f'__default_install_{ext["identifier"]}'
            if not self.is_install_default_ext_job_created(job_id):
                data = await self.fetch_default_extension_data(ext["url"])
                job = Job(
                    id=job_id,
                    route="v2.0/extension",
                    method=JobMethod.POST,
                    body=data,
                    retries=1,
                )
                JobsManager.add(job)
                logger.info(f"Created job to install default extension {ext['identifier']}")

    async def kill_invalid_extensions(self) -> None:
        extensions: List[ExtensionSettings] = Extension._fetch_settings()

        for extension in extensions:
            if not extension.is_valid():
                try:
                    await (Extension(ExtensionSource.from_settings(extension))).uninstall()
                except Exception as e:
                    logger.warning(
                        f"Invalid extension {extension.identifier}:{extension.tag} could not be uninstalled: {e}"
                    )

    async def cleanup_temporary_extensions(self) -> None:
        """
        Clean up expired temporary extensions (those with empty identifiers and stale keep-alives).
        This helps prevent accumulation of abandoned temporary extensions from failed uploads.
        """
        await Extension.cleanup_temporary_extensions()

    async def kill_dangling_containers(self) -> None:
        # A legacy-named container looks dangling until adoption has worked
        if not self.legacy_adopted:
            return
        # This can fail if docker daemon is not running
        try:
            container_names = await ContainerManager.get_running_container_names(include_stopped=True)
        except Exception as e:
            logger.error(f"Unable to list docker containers: {e}")
            return

        extensions: List[ExtensionSettings] = Extension._fetch_settings()
        if not extensions:
            if any(name.startswith("extension-") for name in container_names):
                logger.warning("Skipping dangling extension cleanup because settings have no extensions")
            return

        for container_name in container_names:
            # In case some extension is being removed the container name will be in locked entries
            if (
                container_name not in Extension.locked_entries
                and container_name not in self.unadopted
                and container_name.startswith("extension-")
                and container_name not in [ext.container_name() for ext in extensions]
            ):
                try:
                    # Keep the image, so a container that was not recovered can still be reinstalled
                    await Extension.remove(container_name, False)
                except Exception as e:
                    logger.warning(f"Dangling container {container_name} could not be removed: {e}")

    async def start_starter_task(self) -> None:
        while self.is_running:
            if not self.legacy_adopted or self.unadopted:
                try:
                    await self.adopt_legacy_containers()
                    self.legacy_adopted = True
                except Exception as e:
                    logger.warning(f"Legacy container adoption failed, will retry: {e}")
                    await asyncio.sleep(5)
                    continue
            await self.init_dead_extensions()

            await asyncio.sleep(5)

    async def start_cleaner_task(self) -> None:
        while self.is_running:
            await self.recover_lost_extensions()
            await self.reconcile_recovered_identifiers()
            try:
                await self.setup_default_extensions()
            except Exception:
                logger.error(f"Default extensions setup failed, will try again: {traceback.format_exc()}")
            await self.kill_invalid_extensions()
            await self.kill_dangling_containers()
            await self.cleanup_temporary_extensions()

            await asyncio.sleep(60)

    async def stop(self) -> None:
        self.is_running = False
