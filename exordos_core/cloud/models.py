# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

"""Resolve provider operations through their owning hypervisor."""

import collections
import functools
import threading

from restalchemy.dm import filters

from exordos_core.common import exceptions


def connection_guard(identity):
    def decorate(method):
        @functools.wraps(method)
        def guarded(self, session=None, **kwargs):
            from exordos_core.network import contracts

            reference = identity(self)
            if reference is None:
                return method(self, session=session, **kwargs)
            with contracts.atomic_session(self._get_engine(), session) as current:
                current.execute(
                    "SELECT pg_advisory_xact_lock(1129074517, hashtext(%s))",
                    (str(reference),),
                )
                return method(self, session=current, **kwargs)

        return guarded

    return decorate


def connection(uuid, project_id=None, session=None):
    from exordos_core.compute.dm import models

    query = {"uuid": filters.EQ(uuid)}
    if project_id is not None:
        query["project_id"] = filters.EQ(project_id)
    hypervisor = models.MachinePool.objects.get_one(filters=query, session=session)
    if not hypervisor.is_cloud:
        raise exceptions.ValidateException(err="A cloud hypervisor is required")
    return hypervisor


_clients = threading.local()


def provider(pool):
    """Reuse Keystone sessions in this worker, never across credential changes."""
    if pool.driver_spec.KIND != "openstack":
        return pool.load_driver()
    from exordos_core.cloud import polling

    if not hasattr(_clients, "drivers"):
        _clients.drivers = collections.OrderedDict()
    drivers = _clients.drivers
    spec = pool.driver_spec.dump_to_simple_view()
    # Compute defaults do not affect the Keystone session.
    stamp = polling.fingerprint((
        pool.project_id, pool.driver_state,
        {k: v for k, v in spec.items() if k not in ("key_name", "volume_type")},
    ))
    cached = drivers.pop(pool.uuid, None)
    if cached is None or cached[0] != stamp:
        cached = stamp, pool.load_driver()
    drivers[pool.uuid] = cached
    if len(drivers) > 128:
        drivers.popitem(last=False)
    return cached[1]
