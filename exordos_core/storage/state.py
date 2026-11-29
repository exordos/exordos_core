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

"""Storage policy and capacity inventory snapshots sent to the core agent."""

from collections import defaultdict

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool
from restalchemy.dm import filters

from exordos_core.storage import constants as sc
from exordos_core.storage.dm import models

# Serializes API topology edits and scheduler admission across processes.
STORAGE_LOCK = 21007776


def lock(session):
    session.execute("SELECT pg_advisory_xact_lock(%s)", (STORAGE_LOCK,))


def agent_driver_spec(cluster, nodes, policies):
    """Build the typed aggregate from already fetched domain objects."""
    spec = cluster.driver_spec.dump_to_simple_view()
    spec["nodes"] = {
        str(node.uuid): {
            "endpoint": node.driver_spec.endpoint,
            "failure_domain_path": node.driver_spec.failure_domain_path,
        }
        for node in nodes
        if node.agent is None or node.status == "ACTIVE"
    }
    spec["pools"] = {
        str(policy.uuid): {
            **{
                field: getattr(policy, field) for field in ("name", "tier", "ephemeral")
            },
            **{
                field: getattr(policy.driver_spec, field)
                for field in ("mirrors", "failure_domain")
            },
        }
        for policy in policies
    }
    return pool.RawstorStorageClusterAgentSpec.restore_from_simple_view(**spec)


def load_agent_clusters(clusters):
    """Fetch members once and explicitly assemble each cluster's agent payload."""
    clusters = list(clusters)
    if not clusters:
        return {}
    identifiers = [cluster.uuid for cluster in clusters]
    nodes = defaultdict(list)
    policies = defaultdict(list)
    for node in models.StorageNode.objects.get_all(
        filters={"cluster": filters.In(identifiers)}
    ):
        nodes[node.cluster].append(node)
    for policy in models.StoragePool.objects.get_all(
        filters={"cluster": filters.In(identifiers)}
    ):
        policies[policy.cluster].append(policy)
    return {
        cluster.uuid: models.AgentStorageCluster(
            uuid=cluster.uuid,
            driver_spec=agent_driver_spec(
                cluster, nodes[cluster.uuid], policies[cluster.uuid]
            ),
            status=(
                pool.MachinePoolStatus.IN_PROGRESS.value
                if cluster.status == sc.CLUSTER_DELETING
                else cluster.status
            ),
        )
        for cluster in clusters
    }


def load_agent_cluster(cluster):
    return load_agent_clusters([cluster])[cluster.uuid]


def sync_cluster(cluster, agent_cluster=None):
    # Publish capacity inventory changes before reports consume updated_at.
    # The public cluster configuration still contains no agent-only snapshot.
    targets = ua_models.TargetResource.objects.get_all(
        filters={
            "uuid": filters.EQ(cluster.uuid),
            "kind": filters.EQ("storage_cluster"),
        }
    )
    if agent_cluster is None:
        agent_cluster = load_agent_cluster(cluster)
    snapshot = agent_cluster.driver_spec.dump_to_simple_view()
    if not targets or targets[0].value.get("driver_spec") != snapshot:
        if targets:
            targets[0].update_value(agent_cluster.to_ua_resource())
            targets[0].update()
        if cluster.status != sc.CLUSTER_DELETING:
            cluster.status = pool.MachinePoolStatus.IN_PROGRESS.value
        cluster.update()


def finish_cluster_deletion(cluster):
    """Keep MDS until the OST targets and actual resources have disappeared."""
    if models.StorageNode.objects.get_all(
        filters={"cluster": filters.EQ(cluster.uuid)}
    ):
        return False
    for resource_model in (ua_models.TargetResource, ua_models.Resource):
        if any(
            str(r.value.get("cluster")) == str(cluster.uuid)
            for r in resource_model.objects.get_all(
                filters={"kind": filters.EQ("storage_node")}
            )
        ):
            return False
    for policy in models.StoragePool.objects.get_all(
        filters={"cluster": filters.EQ(cluster.uuid)}
    ):
        policy.delete()
    cluster.delete()
    return True
