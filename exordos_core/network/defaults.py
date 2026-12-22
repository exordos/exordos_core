# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0

"""Lazy project networking; project UUIDs need not have an IAM record."""

import hashlib
import uuid

from restalchemy.dm import filters
from restalchemy.storage import exceptions as storage_exc

from exordos_core.common import config
from exordos_core.common import exceptions
from exordos_core.compute.dm import models


def find_legacy_flat_subnet(project_id, session):
    if not config.CONF.network.legacy_flat_default:
        return None
    # Prefer current attachments. Only a project with an unambiguous flat
    # placement at upgrade can inherit a subnet after losing its last port.
    rows = session.execute(
        """WITH candidates AS (
               SELECT DISTINCT s.uuid
               FROM compute_ports p
               JOIN compute_subnets s ON s.uuid = p.subnet
               JOIN compute_networks n ON n.uuid = s.network
               WHERE p.project_id = %s AND s.placeable AND s.next_server IS NULL
                 AND n.driver_spec->>'driver' = 'flat_bridge'
           )
           SELECT uuid FROM candidates
           UNION ALL
           SELECT s.uuid FROM net_legacy_flat_defaults d
           JOIN compute_subnets s ON s.uuid = d.subnet
           JOIN compute_networks n ON n.uuid = s.network
           WHERE d.project_id = %s AND s.placeable AND s.next_server IS NULL
             AND n.driver_spec->>'driver' = 'flat_bridge'
             AND NOT EXISTS (SELECT 1 FROM candidates)""",
        (str(project_id), str(project_id)),
    ).fetchall()
    if not rows:
        return None
    if len(rows) > 1:
        raise storage_exc.ConflictRecords(
            model="Subnet",
            msg="multiple project flat subnets; specify network or subnet",
        )
    return models.Subnet.objects.get_one(
        filters={"uuid": filters.EQ(rows[0]["uuid"])}, session=session
    )


def ensure_default_subnet(project_id, session):
    project_id = uuid.UUID(str(project_id))
    # Serialize the empty-network case without requiring an IAM project row.
    lock_key = int.from_bytes(
        hashlib.sha256(project_id.bytes).digest()[:8], "big", signed=True
    )
    session.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
    network = models.Network.objects.get_one_or_none(
        filters={"project_id": filters.EQ(project_id), "is_default": filters.EQ(True)},
        session=session,
    )
    if network is None:
        network = models.Network(
            project_id=project_id,
            name="default",
            is_default=True,
            driver_spec={"driver": "ovs_evpn"},
        )
        network.insert(session=session)
    subnets = models.Subnet.objects.get_all(
        filters={"network": filters.EQ(network.uuid), "placeable": filters.EQ(True)},
        session=session,
    )
    if not subnets:
        subnet = models.Subnet.restore_from_simple_view(
            project_id=str(project_id),
            name="default",
            network=str(network.uuid),
            cidr="10.128.0.0/20",
        )
        subnet.insert(session=session)
        return subnet
    # Use the same ambiguity rule as explicit network placement.
    from exordos_core.network import contracts

    return contracts.resolve_subnet(project_id, network=network.uuid, session=session)


def resolve_default_floating_subnet(project_id, session=None):
    from exordos_core.user_api.network.dm import address as address_dm

    pools = [
        subnet
        for subnet in models.Subnet.objects.get_all(
            filters={"floating_pool": filters.EQ(True), "placeable": filters.EQ(False)},
            session=session,
        )
        if address_dm.may_allocate_in(project_id, subnet)
    ]
    defaults = [pool for pool in pools if pool.default_floating_pool]
    candidates = defaults or pools
    if not candidates:
        raise exceptions.ValidateException(err="no accessible floating pool")
    if len(candidates) != 1:
        raise storage_exc.ConflictRecords(
            model="Subnet",
            msg="ambiguous floating pool; specify network or subnet",
        )
    return candidates[0]
