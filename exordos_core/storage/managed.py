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

"""Managed OST virtual machines, created and retired by core reconciliation."""

import collections
import logging
import re
import uuid

from gcl_sdk.agents.universal.dm import models as ua
from gcl_sdk.agents.universal.drivers import rawstor_specs
from gcl_sdk.infra.dm import models as infra
from restalchemy.dm import filters

from exordos_core.common import constants as cc
from exordos_core.compute import constants as nc
from exordos_core.compute.builders import node as node_builder
from exordos_core.compute.dm import models as compute
from exordos_core.storage.dm import models
from exordos_core.vs.dm import models as vs

LOG = logging.getLogger(__name__)
IMAGE_VARIABLE = uuid.UUID("9b7c0dfa-1562-4e87-88d5-e3af8cb10725")


def vm_uuid(cluster, index):
    return uuid.uuid5(cluster.uuid, f"ost-vm-{index}")


def disk_spec(image, size):
    return infra.DisksSpec(
        disks=[
            {
                "size": 10,
                "image": image,
                "label": "root",
                "tier": "WARM",
                "ephemeral": True,
            },
            {"size": size, "label": "data", "tier": "WARM", "ephemeral": True},
        ]
    )


def _existing_nodes(node_ids):
    if not node_ids:
        return []
    return compute.Node.objects.get_all(filters={"uuid": filters.In(node_ids)})


def _resize_nodes(nodes, cluster):
    pending = [
        node.uuid
        for node in nodes.values()
        if (node.cores, node.ram) != (cluster.cpu, cluster.ram)
        or node.disk_spec.disks[1]["size"] < cluster.size
    ]
    if not pending:
        return
    # Compute propagates changes to machines and volumes by diffing its first
    # snapshot. Wait for that snapshot so an early resize cannot be lost.
    snapshots = ua.TargetResource.objects.get_all(
        filters={
            "kind": filters.EQ(node_builder.Node.get_resource_kind()),
            "uuid": filters.In(pending),
        }
    )
    for snapshot in snapshots:
        node = nodes[snapshot.uuid]
        node.cores = cluster.cpu
        node.ram = cluster.ram
        root, data = node.disk_spec.disks
        if data["size"] < cluster.size:
            node.disk_spec = infra.DisksSpec(
                disks=[root, {**data, "size": cluster.size}]
            )
        node.status = nc.NodeStatus.IN_PROGRESS.value
        node.update()


def reconcile(cluster):
    if not cluster.nodes:
        return
    node_ids = [vm_uuid(cluster, index) for index in range(cluster.nodes)]
    nodes = {node.uuid: node for node in _existing_nodes(node_ids)}
    _resize_nodes(nodes, cluster)
    image = None
    if len(nodes) < cluster.nodes:
        variable = vs.Variable.objects.get_one_or_none(
            filters={"uuid": filters.EQ(IMAGE_VARIABLE)}
        )
        image = variable.value if variable else None
        if not image:
            LOG.warning("OST image has not been published for cluster %s", cluster.uuid)
    registered = {
        ost.uuid
        for ost in models.StorageNode.objects.get_all(
            filters={"cluster": filters.EQ(cluster.uuid)}
        )
    }
    agents = collections.defaultdict(list)
    if nodes:
        for agent in ua.UniversalAgent.objects.get_all(
            filters={"node": filters.In(list(nodes))}
        ):
            if agent.status == "ACTIVE" and "storage_node" in agent.list_capabilities:
                agents[agent.node].append(agent.uuid)

    prefix = re.sub(r"[^A-Za-z0-9_.-]", "-", cluster.name)[:200]
    for index, node_id in enumerate(node_ids):
        node = nodes.get(node_id)
        if node is None:
            if not image:
                continue
            node = compute.Node(
                uuid=node_id,
                # These VMs are owned by Storage and absent from the EM manifest.
                project_id=cc.EM_HIDDEN_PROJECT_ID,
                name=f"{prefix}-ost-{index + 1}",
                hostname=f"rawstor-ost-{node_id.hex[:12]}",
                cores=cluster.cpu,
                ram=cluster.ram,
                disk_spec=disk_spec(image, cluster.size),
            )
            node.insert()
            continue
        ost_id = uuid.uuid5(cluster.uuid, f"ost-{index}")
        address = node.default_network.get("ipv4")
        if ost_id in registered or not address or len(agents[node_id]) != 1:
            continue
        host = f"[{address}]" if ":" in address else address
        models.StorageNode(
            uuid=ost_id,
            cluster=cluster.uuid,
            agent=agents[node_id][0],
            name=node.name,
            driver_spec=rawstor_specs.RawstorNodeDriverSpec(
                endpoint=f"ost://{host}:7777",
                bind_address=f"{host}:7777",
                location=f"lvm://rawstor-{ost_id}",
                failure_domain_path=str(node_id),
            ),
        ).insert()


def delete_nodes(cluster):
    # Called only once all OST target and actual resources have disappeared.
    node_ids = [vm_uuid(cluster, index) for index in range(cluster.nodes)]
    for node in _existing_nodes(node_ids):
        node.delete()
