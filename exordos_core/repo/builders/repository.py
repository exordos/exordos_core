#    Copyright 2025 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import datetime
import logging
import typing as tp

from gcl_looper.services.oslo import base as oslo_base
from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.services import builder as sdk_builder
from packaging import version as packaging_version
from restalchemy.dm import filters as ra_filters

from exordos_core.repo.dm import models

LOG = logging.getLogger(__name__)

# Process repository refresh check every N iterations
REFRESH_CHECK_ITERATION_INTERVAL = 10


class Repository(models.Repository, ua_models.InstanceMixin):
    @classmethod
    def get_resource_kind(cls) -> str:
        return "repo_proxy_repository"

    def get_resource_ignore_fields(self) -> tp.Collection[str]:
        return {*super().get_resource_ignore_fields(), "refresh_requested"}


class RepoProxyBuilderService(
    sdk_builder.UniversalBuilderService,
    oslo_base.OsloConfigurableService,
):
    def __init__(
        self,
        iter_min_period: int = 3,
        iter_pause: float = 0.1,
    ) -> None:
        super().__init__(
            Repository,
            iter_min_period=iter_min_period,
            iter_pause=iter_pause,
        )

    def _check_refresh(self) -> None:
        """Check all repositories for refresh and force update if needed."""
        # Get current time
        now = datetime.datetime.now(datetime.timezone.utc)

        # Fetch all repositories
        repositories = models.Repository.objects.get_all()

        # Check each repository for refresh
        for repo in repositories:
            if repo.refresh_requested or (
                repo.refresh_rate and repo.next_refresh and repo.next_refresh <= now
            ):
                LOG.info(
                    "Repository %s needs refresh, forcing update",
                    repo.name,
                )
                repo.update(force=True)

    def post_create_instance_resource(
        self,
        instance: Repository,
        resource: ua_models.TargetResource,
        derivatives: tp.Collection[ua_models.TargetResource] = tuple(),
    ) -> None:
        """The hook is performed after saving instance resource.

        The hook is called only for new instances.
        """
        super().post_create_instance_resource(instance, resource, derivatives)

        # Save the elements to the database
        element_count = 0
        for element in instance.iter_elements_in_inventory():
            # In COPY mode, actualize element to download full data
            if instance.sync_mode == models.SyncMode.COPY:
                instance.actualize_element(element)
            else:
                element.save()
            self._set_latest_for_new_element(instance, element)
            element_count += 1

        LOG.info(
            "Saved %d elements to the database for repository %s",
            element_count,
            instance.repo_uri,
        )

        instance.status = models.RepositoryStatus.ACTIVE.value

        # Set next_refresh timestamp if refresh_rate is configured
        if instance.refresh_rate:
            now = datetime.datetime.now(datetime.timezone.utc)
            instance.next_refresh = now + datetime.timedelta(
                seconds=instance.refresh_rate
            )
            instance.update()

    def _refresh_repository(self, instance: models.Repository) -> None:
        """Actualize elements in the repository."""
        # Get existing elements for this repository. Only the UUIDs are kept:
        # the full records carry the manifest, specification and inventory
        # dicts, and are needed only for the few elements to be deleted below.
        existing_uuids = {
            (elem.name, elem.version): elem.uuid
            for elem in models.RepoElement.objects.get_all(
                filters={"repository": instance.uuid},
            )
        }

        # Create a set of current inventory elements
        inventory_elements = {
            (e.name, e.version): e for e in instance.iter_elements_in_inventory()
        }
        inventory_keys = frozenset(inventory_elements)
        new_elements_count = 0
        for key in inventory_keys - existing_uuids.keys():
            # Drop the element from the mapping once handled: in COPY mode it
            # holds the full downloaded manifest, specification and inventory.
            element = inventory_elements.pop(key)

            # In COPY mode, actualize element to download full data
            if instance.sync_mode == models.SyncMode.COPY:
                instance.actualize_element(element)
            else:
                element.save()
            self._set_latest_for_new_element(instance, element)
            new_elements_count += 1

        if new_elements_count:
            LOG.info(
                "Added %d new elements to repository %s during refresh",
                new_elements_count,
                instance.repo_uri,
            )

        # Remove old elements that are no longer in inventory,
        # but keep installed ones
        deleted_elements_count = 0
        stale_uuids = [
            existing_uuids[key] for key in existing_uuids.keys() - inventory_keys
        ]
        stale_elements = (
            models.RepoElement.objects.get_all(
                filters={"uuid": ra_filters.In(stale_uuids)},
            )
            if stale_uuids
            else []
        )
        for element in stale_elements:
            # Skip deletion if element is installed
            if (
                element.installation_state
                == models.RepoElementInstallationState.INSTALLED
            ):
                LOG.debug(
                    "Skipping deletion of installed element %s:%s from repository %s",
                    element.name,
                    element.version,
                    instance.repo_uri,
                )
                self._retire_element(instance, element)
                continue

            was_latest_stable = element.stable and element.latest
            element.delete()
            if was_latest_stable:
                self._set_latest_for_outdated_element(instance, element.name)
            deleted_elements_count += 1

        if deleted_elements_count:
            LOG.info(
                "Removed %d old elements from repository %s during refresh",
                deleted_elements_count,
                instance.repo_uri,
            )

        # Update next_refresh timestamp
        if instance.refresh_rate:
            now = datetime.datetime.now(datetime.timezone.utc)
            instance.next_refresh = now + datetime.timedelta(
                seconds=instance.refresh_rate
            )
            instance.update()

    def _set_latest_for_new_element(
        self, instance: models.Repository, element: models.RepoElement
    ) -> None:
        """Set `latest` when a new stable element is the greatest version."""
        if not element.stable:
            return

        elements = models.RepoElement.objects.get_all(
            filters={"repository": instance.uuid, "name": element.name},
        )
        latest_element = max(
            (candidate for candidate in elements if candidate.stable),
            key=lambda candidate: packaging_version.parse(candidate.version),
        )
        if latest_element.uuid != element.uuid:
            return

        for candidate in elements:
            if candidate.uuid != element.uuid and candidate.latest:
                candidate.latest = False
                candidate.update()

        if not element.latest:
            element.latest = True
            element.update()

    def _retire_element(
        self, instance: models.Repository, element: models.RepoElement
    ) -> None:
        """Take an element the source no longer offers out of the catalogue.

        The row itself is kept, because the element is installed and still
        needed for its lifecycle, but the store must stop serving a version
        the repository does not provide any more.
        """
        if not (element.stable or element.latest):
            return

        was_latest_stable = element.stable and element.latest
        element.stable = False
        element.latest = False
        element.update()

        if was_latest_stable:
            self._set_latest_for_outdated_element(instance, element.name)

    def _set_latest_for_outdated_element(
        self, instance: models.Repository, name: str
    ) -> None:
        """Promote the greatest remaining stable version after deleting latest."""
        elements = models.RepoElement.objects.get_all(
            filters={"repository": instance.uuid, "name": name},
        )
        stable_elements = [element for element in elements if element.stable]
        if not stable_elements:
            return

        latest_element = max(
            stable_elements,
            key=lambda element: packaging_version.parse(element.version),
        )
        if not latest_element.latest:
            latest_element.latest = True
            latest_element.update()

    def post_update_instance_resource(
        self,
        instance: models.Repository,
        resource: ua_models.TargetResource,
        derivatives: tp.Collection[ua_models.TargetResource] = tuple(),
    ) -> None:
        """Handle an explicit refresh or an elapsed periodic deadline."""
        super().post_update_instance_resource(instance, resource, derivatives)

        now = datetime.datetime.now(datetime.timezone.utc)
        if instance.refresh_requested or (
            instance.refresh_rate
            and instance.next_refresh
            and instance.next_refresh <= now
        ):
            LOG.info(
                "Refreshing repository %s",
                instance.name,
            )
            try:
                self._refresh_repository(instance)
            except Exception:
                # A failed refresh must not become a retry storm.
                LOG.exception(
                    "Repository %s refresh failed; periodic refresh interval: %ss",
                    instance.name,
                    instance.refresh_rate,
                )
                if instance.status != models.RepositoryStatus.DISABLED.value:
                    instance.status = models.RepositoryStatus.ERROR.value
                if instance.refresh_rate:
                    instance.next_refresh = datetime.datetime.now(
                        datetime.timezone.utc
                    ) + datetime.timedelta(seconds=instance.refresh_rate)
            else:
                # A successful refresh clears a previous failure. Only
                # clear ERROR so a user-set DISABLED is left untouched.
                if instance.status == models.RepositoryStatus.ERROR.value:
                    instance.status = models.RepositoryStatus.ACTIVE.value
            finally:
                instance.refresh_requested = False

    def can_actualize_outdated_instance_resource(
        self, instance: ua_models.InstanceMixin
    ) -> bool:
        """The hook to check if the instance can be actualized.

        If the hook returns `False`, the code related to the instance:
        - `actualize_outdated_instance`
        - `actualize_outdated_instance_derivatives`
        will be skipped for the current iteration. The
        `can_actualize_outdated_instance_resource` will be called again on
        the next iteration until it returns `True`.
        """
        if isinstance(instance, ua_models.ReadinessMixin):
            return instance.is_ready_to_actualize()

        return True

    def prepare_iteration(self) -> dict[str, tp.Any]:
        """Check repositories for refresh and force update if needed."""
        # Only process refresh logic every Nth iteration
        if self._iteration_number % REFRESH_CHECK_ITERATION_INTERVAL != 0:
            return {}

        self._check_refresh()
        return {}
