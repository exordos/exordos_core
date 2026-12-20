# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

import collections
import functools
import logging

from gcl_sdk.agents.universal.drivers import cloud
from gcl_sdk.agents.universal.drivers import pool
from gcl_sdk.agents.universal.services import agent as ua_agent

from exordos_core.cloud import models
from exordos_core.cloud import polling

LOG = logging.getLogger(__name__)


class ControllerMetaPool(pool.MetaPool):
    def load_driver(self):
        if self.driver_spec.KIND != "cloud":
            return super().load_driver()
        config = models.connection(self.driver_spec.connection)
        key = ("cloud", self.uuid)
        stamp = (
            config.driver_spec.dump_to_simple_view(),
            self.driver_spec.dump_to_simple_view(),
        )
        cached = self.__driver_map__.get(key)
        if cached is None or cached[0] != stamp:
            if config.driver_spec.KIND == "core":
                from gcl_sdk.agents.universal.drivers import core_pool

                driver_class = core_pool.CorePoolDriver
            else:
                driver_class = cloud.CloudPoolDriver
            cached = (
                stamp,
                driver_class(self, provider=models.provider(config)),
            )
            self.__driver_map__[key] = cached
        return cached[1]


def _pool_id(resource):
    if resource.kind == "pool":
        return str(resource.uuid)
    return resource.value.get("pool")


def _track_failure(operation):
    # The universal agent catches mutation errors before returning to the service.
    @functools.wraps(operation)
    def tracked(self, resource):
        try:
            return operation(self, resource)
        except Exception as error:
            if self._errors is not None:
                self._errors[_pool_id(resource)] = error
            raise

    return tracked


class ControllerPoolAgentDriver(cloud.ControllerPoolAgentDriver):
    __model_map__ = dict(
        cloud.ControllerPoolAgentDriver.__model_map__, pool=ControllerMetaPool
    )

    _idle = None
    _errors = None

    create = _track_failure(cloud.ControllerPoolAgentDriver.create)
    update = _track_failure(cloud.ControllerPoolAgentDriver.update)
    delete = _track_failure(cloud.ControllerPoolAgentDriver.delete)

    def dependent_capabilities(self):
        # Never reconcile volumes, ports or VMs after an incomplete pool list.
        return True

    def start_capability(self, capability):
        super().start_capability(capability)
        if capability != "pool" or self._idle is None:
            return
        # Resolve failures before the agent computes the target/actual diff.
        # Pools have no dependencies and supply the inventory for all children.
        for obj in self._load_from_meta("pool"):
            key = str(obj.uuid)
            try:
                obj.restore_from_dp()
            except Exception as error:
                LOG.exception("Cannot read inventory for pool %s", key)
                self._errors[key] = error
                self._idle.add(key)
                continue
            self._coordinator_storage["pool"][obj.uuid] = obj

    def list(self, capability):
        if capability == "pool" and self._idle is not None:
            return [
                obj.to_ua_resource("pool")
                for obj in self._coordinator_storage["pool"].values()
            ]
        return super().list(capability)

    def _load_from_meta(self, capability):
        objects = super()._load_from_meta(capability)
        if not self._idle:
            return objects
        return [
            obj
            for obj in objects
            if str(obj.uuid if capability == "pool" else obj.pool) not in self._idle
        ]


def _by_pool(resources):
    result = collections.defaultdict(dict)
    for resource in resources:
        result[_pool_id(resource)][resource.kind, resource.uuid] = resource
    return result


def _settled(targets, facts):
    return targets.keys() == facts.keys() and all(
        r.status == "ACTIVE"
        and r.value.get("status", "ACTIVE") == "ACTIVE"
        and r.value.get("attached", True)
        and r.hash
        and r.hash == targets[key].hash
        for key, r in facts.items()
    )


class ControllerPoolAgentService(ua_agent.UniversalAgentService):
    """Reuse acknowledged facts only while the whole cloud pool is unchanged."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._polls = polling.PollSchedule()

    def _actualize_capability(self, driver, capability, resources):
        if not driver._idle:
            return super()._actualize_capability(driver, capability, resources)
        # During backoff targets and facts can differ. Exclude both sides
        # from the diff so no create/update/delete runs against stale facts.
        active = [r for r in resources if _pool_id(r) not in driver._idle]
        collected = super()._actualize_capability(driver, capability, active)
        collected.extend(
            r
            for key in driver._idle
            for r in self._pool_facts[key].values()
            if r.kind == capability
        )
        return collected

    def _cap_driver_iteration(self, driver, payload, collected_payload):
        pools = {
            str(r.uuid)
            for r in payload.caps_resources("pool")
            if r.value.get("driver_spec", {}).get("kind") == "cloud"
        }
        stamps = polling.connection_stamps(pools)
        self._polls.retain(stamps)
        if not stamps:
            return super()._cap_driver_iteration(driver, payload, collected_payload)
        targets = _by_pool(payload.caps_resources())
        facts = _by_pool(payload.facts_resources())
        idle, checking = set(), {}
        for key, connection in stamps.items():
            stamp = (
                connection,
                frozenset(
                    (ref, r.hash, r.full_hash) for ref, r in targets[key].items()
                ),
                frozenset(
                    (ref, r.hash, r.full_hash, r.status)
                    for ref, r in facts[key].items()
                ),
            )
            if self._polls.due(key, stamp):
                checking[key] = stamp
            else:
                idle.add(key)
        errors = {}
        self._pool_facts = facts
        driver._errors = errors
        driver._idle = idle
        try:
            done = super()._cap_driver_iteration(driver, payload, collected_payload)
        finally:
            self._pool_facts = None
            driver._idle = None
            driver._errors = None
        for key in errors.keys() & checking.keys():
            self._polls.failed(key, checking.pop(key), errors[key])
        if done == set(driver.get_capabilities()):
            observed = _by_pool(collected_payload.facts_resources())
            for key, stamp in checking.items():
                self._polls.succeeded(key)
                # Wait for the orchestrator to acknowledge the latest observation.
                # A failed facts write must never make stale capacity authoritative.
                if (
                    _settled(targets[key], facts[key])
                    and _settled(targets[key], observed[key])
                    and all(
                        r.full_hash == facts[key][ref].full_hash
                        for ref, r in observed[key].items()
                    )
                ):
                    self._polls.settled(key, stamp)
        return done
