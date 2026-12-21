# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

import contextlib
import functools

from restalchemy.dm import filters
from restalchemy.storage.sql import engines


@contextlib.contextmanager
def provider_lock(connection, blocking=True):
    """Serialize provider side effects without holding a database transaction."""
    engine = engines.engine_factory.get_engine()
    handle = engine.get_connection()
    original = handle.autocommit
    acquired = False
    try:
        handle.autocommit = True
        if blocking:
            handle.execute(
                "SELECT pg_advisory_lock(1129074518, hashtext(%s))", (str(connection),)
            )
            acquired = True
        else:
            acquired = handle.execute(
                "SELECT pg_try_advisory_lock(1129074518, hashtext(%s))",
                (str(connection),),
            ).fetchone()[0]
        yield acquired
    finally:
        if acquired:
            handle.execute(
                "SELECT pg_advisory_unlock(1129074518, hashtext(%s))",
                (str(connection),),
            )
        handle.autocommit = original
        engine.close_connection(handle)


def lock_network_provider(network, session, connection=None):
    """Serialize a catalog change with provider IPAM until commit."""
    from exordos_core.compute.dm import models

    if connection is None:
        if not isinstance(network, models.Network):
            network = models.Network.objects.get_one(
                filters={"uuid": filters.EQ(network)}, session=session
            )
        connection = network.driver_spec.get("connection")
    if connection:
        session.execute(
            "SELECT pg_advisory_xact_lock(1129074518, hashtext(%s))",
            (str(connection),),
        )


def network_delete_guard(method):
    """Keep deletion serialized with reconciliation until the DB commit."""

    @functools.wraps(method)
    def guarded(self, session=None, **kwargs):
        from exordos_core.compute.dm import models
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            logical = getattr(self, "network", None)
            if logical is not None:
                current.execute(
                    "SELECT pg_advisory_xact_lock(1381258580, hashtext(%s))",
                    (str(logical),),
                )
            network = self if isinstance(self, models.Network) else self.network
            lock_network_provider(network, current, getattr(self, "connection", None))
            return method(self, session=current, **kwargs)

    return guarded
