#    Copyright 2026 Genesis Corporation.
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

import time
import typing as tp
import uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool as ua_pool
from gcl_sdk.agents.universal.drivers import storage_capacity
from restalchemy.dm import filters as dm_filters

from exordos_core.common import features
from exordos_core.compute.dm import models as compute_models
from exordos_core.storage import placement
from exordos_core.storage.dm import models as storage_models

# A pool paired with the StorageCluster it belongs to, or None for a
# hypervisor's own local pool.
PoolCandidate = tp.Tuple[
    ua_pool.AbstractStoragePool, tp.Optional[storage_models.StorageCluster]
]


def _active_clusters() -> tp.List[storage_models.StorageCluster]:
    return storage_models.StorageCluster.objects.get_all(
        filters={
            "status": dm_filters.EQ(ua_pool.MachinePoolStatus.ACTIVE.value),
            "agent": dm_filters.IsNot(None),
        },
    )


class CapacityReportPending(Exception):
    """An assigned RawStor pool is waiting for usable capacity data."""


def capacity_is_fresh(cluster):
    return 0 <= time.time() - cluster.capacity_info.get("reported_at", 0) <= 60


def collect_storage_pool_candidates(
    local_pools: tp.Iterable[ua_pool.AbstractStoragePool],
    staged=None,
    exclude_volume=None,
    admission_size=0,
    assigned_name=None,
    allow_remote=True,
    require_fresh=True,
    defer_pending_assignment=False,
) -> tp.List[PoolCandidate]:
    """Pair every candidate pool with the StorageCluster that owns it.

    A hypervisor's own local pools and every active StorageCluster's
    pools are equal candidates - neither is preferred over the other,
    per the operator's choice recorded in the storages feature plan.
    """
    enabled = features.rawstor_enabled()
    candidates: tp.List[PoolCandidate] = [
        (p, None) for p in local_pools if enabled or p.pool_type != "rawstor"
    ]
    if not enabled or not allow_remote:
        return candidates
    clusters = list(_active_clusters())
    if assigned_name and not any(
        str(p.uuid) == assigned_name for c in clusters for p in c.storage_pools
    ):
        try:
            pool_uuid = uuid.UUID(assigned_name)
        except ValueError:
            pool_uuid = None
        if pool_uuid is not None:
            matches = storage_models.StoragePool.objects.get_all(
                filters={"uuid": dm_filters.EQ(pool_uuid)}
            )
            if matches:
                owners = storage_models.StorageCluster.objects.get_all(
                    filters={"uuid": dm_filters.EQ(matches[0].cluster)}
                )
                if owners and all(c.uuid != owners[0].uuid for c in clusters):
                    clusters.append(owners[0])
    resources = []
    if clusters:
        for model in (ua_models.TargetResource, ua_models.Resource):
            # The object job outlives the attachment: its space is held until
            # the Core agent acknowledges the deletion.
            resources.extend(
                model.objects.get_all(
                    filters={"kind": dm_filters.In(("pool_volume", "storage_volume"))}
                )
            )
    local_pool_names = {}
    for cluster in clusters:
        if cluster.storage_pools:
            info = cluster.capacity_info
            if require_fresh and (
                cluster.status != "ACTIVE" or not capacity_is_fresh(cluster)
            ):
                # A cluster in ERROR may recover on the next agent report.
                # Failing admission here would delete or break the volume.
                if (
                    defer_pending_assignment
                    and cluster.status in ("ACTIVE", "IN_PROGRESS", "ERROR")
                    and any(
                        str(pool.uuid) == assigned_name
                        for pool in cluster.storage_pools
                    )
                ):
                    raise CapacityReportPending(assigned_name)
                continue
            volumes = compute_models.MachineVolume.objects.get_all(
                filters={
                    "storage_pool": dm_filters.In(
                        [str(p.uuid) for p in cluster.storage_pools]
                    )
                }
            )
            pool_ids = {str(p.uuid) for p in cluster.storage_pools}
            promised = {
                str(v.uuid): v.size << 30
                for v in volumes
                if placement.references_remote_pool(
                    {
                        "storage_pool": v.storage_pool,
                        "pool": v.pool,
                        "storage_backend": v.storage_backend,
                    },
                    pool_ids,
                    local_pool_names,
                )
            }
            # A deleted SQL volume may still have a desired or actual allocation.
            # Keep its reservation until reconciliation removes those resources.
            for resource in resources:
                if placement.references_remote_pool(
                    resource.value, pool_ids, local_pool_names
                ):
                    key = str(resource.uuid)
                    promised[key] = max(
                        promised.get(key, 0), resource.value["size"] << 30
                    )
            for key, size in (staged or {}).get(str(cluster.uuid), {}).items():
                promised[key] = max(promised.get(key, 0), size)
            observed = info.get("objects", {})
            pending = [
                max(
                    0,
                    size
                    - observed.get(uuid, 0)
                    - (admission_size if uuid == str(exclude_volume) else 0),
                )
                for uuid, size in promised.items()
            ]
            for pool in cluster.storage_pools:
                policy = {
                    "mirrors": pool.driver_spec.mirrors,
                    "failure_domain": pool.driver_spec.failure_domain,
                }
                available = (
                    storage_capacity.available_by_policy(
                        info.get("nodes", []), policy, pending
                    )
                    >> 30
                )
                pool.capacity_usable = available
                pool.capacity_provisioned = 0
                pool.available_actual = available
        candidates.extend((p, cluster) for p in cluster.storage_pools)
    return candidates


def select_storage_pool_with_clusters(
    local_pools: tp.Iterable[ua_pool.AbstractStoragePool],
    tier: str,
    ephemeral: bool,
    size: int,
    assigned_name: tp.Optional[str] = None,
    staged=None,
    exclude_volume=None,
    allow_remote=True,
    assigned_backend=None,
    target_size: tp.Optional[int] = None,
    defer_pending_assignment=False,
) -> tp.Optional[PoolCandidate]:
    """Like `ua_pool.select_storage_pool`, but drawing from local pools
    and active StorageClusters' pools together (see
    `collect_storage_pool_candidates`).
    """
    if assigned_backend == "rawstor":
        local_pools = []
    elif assigned_backend == "local":
        allow_remote = False
    candidates = collect_storage_pool_candidates(
        local_pools,
        staged,
        exclude_volume=exclude_volume,
        admission_size=size << 30,
        assigned_name=assigned_name,
        allow_remote=allow_remote,
        require_fresh=size > 0,
        defer_pending_assignment=defer_pending_assignment
        and assigned_backend == "rawstor",
    )

    if assigned_name is not None:
        local = [(p, c) for p, c in candidates if c is None and p.name == assigned_name]
        if local:
            return (
                local[0] if len(local) == 1 and local[0][0].has_capacity(size) else None
            )
        assigned = [
            (p, c)
            for p, c in candidates
            if (str(p.uuid) if c else p.name) == assigned_name
        ]
        if len(assigned) != 1:
            return None
        pool, cluster = assigned[0]
        if (
            cluster is not None
            and target_size is not None
            and exclude_volume is not None
        ):
            # MDS can finish growth before the hypervisor reports the new size.
            observed = cluster.capacity_info.get("objects", {}).get(
                str(exclude_volume), 0
            )
            size = min(size, max(0, target_size - (observed >> 30)))
        return assigned[0] if pool.has_capacity(size) else None

    # Local pools are addressed by name; cluster pools are addressed by UUID.
    # Identical names in distinct clusters therefore remain valid candidates.
    local_names = [pool.name for pool, owner in candidates if owner is None]
    eligible = [
        (pool, owner)
        for pool, owner in candidates
        if (owner is None or str(pool.uuid) not in local_names)
        and pool.ephemeral == ephemeral
        and pool.has_capacity(size)
        and (owner is not None or local_names.count(pool.name) == 1)
    ]
    exact = [(pool, owner) for pool, owner in eligible if pool.tier == tier]
    return max(exact or eligible, key=lambda entry: entry[0].available, default=None)


def find_storage_pool_by_name_with_clusters(
    local_pools: tp.Iterable[ua_pool.AbstractStoragePool],
    name: str,
    assigned_backend=None,
) -> tp.Optional[PoolCandidate]:
    """Find a pool already assigned to a volume by name.

    Raises `ValueError` if the name is ambiguous - accounting capacity
    against the wrong physical pool would be worse than failing loudly.
    """
    local = [
        (p, None)
        for p in local_pools
        if p.name == name and assigned_backend != "rawstor"
    ]
    if len(local) > 1:
        raise ValueError(f"Storage pool name {name!r} is not unique")
    if local:
        return local[0]
    if assigned_backend == "local" or not features.rawstor_enabled():
        return None
    try:
        pool_uuid = uuid.UUID(name)
    except ValueError:
        return None
    clusters = list(_active_clusters())
    matches = [(p, c) for c in clusters for p in c.storage_pools if str(p.uuid) == name]
    if matches:
        return matches[0] if len(matches) == 1 else None
    registrations = storage_models.StoragePool.objects.get_all(
        filters={"uuid": dm_filters.EQ(pool_uuid)}
    )
    if not registrations:
        return None
    owners = storage_models.StorageCluster.objects.get_all(
        filters={"uuid": dm_filters.EQ(registrations[0].cluster)}
    )
    if not owners:
        return None
    cluster = owners[0]
    matches = [p for p in cluster.storage_pools if str(p.uuid) == name]
    return (matches[0], cluster) if len(matches) == 1 else None
