#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License").

import uuid

from restalchemy.dm import filters as dm_filters

from exordos_core.compute.dm import models as compute_models


def references_remote_pool(value, pool_ids, local_pools):
    name = str(value.get("storage_pool"))
    if name not in pool_ids:
        return False
    if value.get("storage_location") or value.get("storage_backend") == "rawstor":
        return True
    if value.get("storage_backend") == "local":
        return False
    try:
        owner = uuid.UUID(str(value.get("pool")))
    except (ValueError, TypeError, AttributeError):
        # Missing placement cannot prove this is a local disk.
        return True
    if owner not in local_pools:
        pools = compute_models.MachinePool.objects.get_all(
            filters={"uuid": dm_filters.EQ(owner)}
        )
        local_pools[owner] = {p.name for pool in pools for p in pool.storage_pools}
    # Match the same local-name precedence used when assigning a volume.
    return name not in local_pools[owner]


def references_object(attachment, job, local_pools):
    """Whether a hypervisor attachment still uses the Core-managed object."""
    location = attachment.get("storage_location")
    if location:
        return location == job["storage_location"]
    if attachment.get("storage_backend") == "local":
        return False
    if not attachment.get("storage_pool"):
        # An incomplete report cannot prove the hypervisor has detached.
        return True
    return references_remote_pool(attachment, {job["storage_pool"]}, local_pools)


def pin_storage(volume, storage_pool, cluster):
    """Record on `volume` where and how a hypervisor attaches it.

    `cluster` is None for a hypervisor's own local pool.
    """
    volume.storage_backend = "rawstor" if cluster else "local"
    if not volume.storage_pool:
        volume.storage_pool = str(storage_pool.uuid) if cluster else storage_pool.name
    if cluster is None:
        volume.storage_location, volume.storage_policy = None, {}
        return
    volume.storage_location = cluster.driver_spec.endpoint
    volume.storage_policy = {
        "pool_uuid": str(storage_pool.uuid),
        "mirrors": storage_pool.driver_spec.mirrors,
        "failure_domain": storage_pool.driver_spec.failure_domain,
    }
