#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License").

"""Publish object lifecycle jobs to Core, retaining data until detach completes."""

from gcl_sdk.agents.universal.dm import models as ua
from restalchemy.dm import filters

from exordos_core.compute.dm import models as compute
from exordos_core.storage.dm import models
from exordos_core.storage.placement import references_remote_pool


def sync_targets(builder):
    clusters = {
        c.uuid: c
        for c in models.StorageCluster.objects.get_all(
            filters={"builder": filters.EQ(builder)}
        )
    }
    if not clusters:
        return
    pools = {
        str(p.uuid): p
        for p in models.StoragePool.objects.get_all(
            filters={"cluster": filters.In(list(clusters))}
        )
    }
    targets = {
        t.uuid: t
        for t in ua.TargetResource.objects.get_all(
            filters={"kind": filters.EQ("storage_volume")}
        )
        if t.value.get("cluster") in {str(c) for c in clusters}
    }
    desired = set()
    if pools:
        for volume in compute.MachineVolume.objects.get_all(
            filters={
                "storage_backend": filters.EQ("rawstor"),
                "storage_pool": filters.In(list(pools)),
            }
        ):
            policy = pools[volume.storage_pool]
            cluster = clusters[policy.cluster]
            if cluster.agent is None:
                # Keep an existing object while its Core agent is being scheduled.
                desired.add(volume.uuid)
                continue
            value = {
                "uuid": str(volume.uuid),
                "cluster": str(cluster.uuid),
                "project_id": str(volume.project_id),
                "size": volume.size,
                "storage_pool": str(policy.uuid),
                "storage_location": cluster.driver_spec.endpoint,
                "storage_policy": {
                    "mirrors": policy.driver_spec.mirrors,
                    "failure_domain": policy.driver_spec.failure_domain,
                },
            }
            target = ua.TargetResource(
                uuid=volume.uuid,
                kind="storage_volume",
                value=value,
                agent=cluster.agent,
                res_uuid=ua.Resource.gen_res_uuid(volume.uuid, "storage_volume"),
            )
            target.calculate_hash()
            desired.add(volume.uuid)
            current = targets.get(volume.uuid)
            if current is None:
                target.insert()
            elif current.hash != target.hash or current.agent != target.agent:
                current.update_value(target)
                current.agent = target.agent
                current.update()
    # Both desired and actual attachments can still reference the old object
    # after its SQL assignment disappears or moves to another backend.
    obsolete = {
        identifier: target
        for identifier, target in targets.items()
        if identifier not in desired
    }
    if not obsolete:
        return

    local_pools = {}
    attached = set()
    for model in (ua.TargetResource, ua.Resource):
        for resource in model.objects.get_all(
            filters={"kind": filters.EQ("pool_volume")}
        ):
            target = obsolete.get(resource.uuid)
            if target is not None and _references_object(
                resource.value, target.value, local_pools
            ):
                attached.add(resource.uuid)

    for identifier, target in obsolete.items():
        if identifier not in attached:
            target.delete()


def _references_object(attachment, job, local_pools):
    location = attachment.get("storage_location")
    if location:
        return location == job["storage_location"]
    if attachment.get("storage_backend") == "local":
        return False
    if not attachment.get("storage_pool"):
        # An incomplete report cannot prove the hypervisor has detached.
        return True
    return references_remote_pool(attachment, {job["storage_pool"]}, local_pools)
