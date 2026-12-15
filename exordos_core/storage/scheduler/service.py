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

import logging
import random
import typing as tp

from gcl_looper.services import basic
from gcl_sdk.agents.universal import utils as ua_utils
from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.common import contexts
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import utils as sql_utils

from exordos_core.compute import constants as nc
from exordos_core.storage import managed
from exordos_core.storage.dm import models as storage_models

LOG = logging.getLogger(__name__)
STORAGE_CLUSTER_CAP = "storage_cluster"


class StorageClusterSchedulerService(basic.BasicService):
    """Schedule MDS clusters to core and OST nodes to their selected host agents."""

    def _get_cluster_builders(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.List[ua_models.UniversalAgent]:
        """Get all active storage cluster builders."""
        return ua_models.UniversalAgent.objects.get_all(
            filters={
                "status": dm_filters.EQ(nc.BuilderStatus.ACTIVE.value),
                "name": dm_filters.Like("storage_cluster_builder%"),
            },
            limit=limit,
        )

    def _get_unscheduled_clusters(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.List[storage_models.StorageCluster]:
        """Get all unscheduled storage clusters."""
        return storage_models.StorageCluster.objects.get_all(
            filters={"builder": dm_filters.Is(None)},
            limit=limit,
        )

    def _managed_clusters(self):
        clusters = storage_models.StorageCluster.objects.get_all(
            filters={"nodes": dm_filters.GT(0)}
        )
        if not clusters:
            return []
        # The builder needs the persisted instance to retire VMs after API deletion.
        snapshots = ua_models.TargetResource.objects.get_all(
            filters={
                "kind": dm_filters.EQ(storage_models.Cluster.get_resource_kind()),
                "uuid": dm_filters.In([cluster.uuid for cluster in clusters]),
            }
        )
        counts = {resource.uuid: resource.value.get("nodes") for resource in snapshots}
        return [
            cluster for cluster in clusters if counts.get(cluster.uuid) == cluster.nodes
        ]

    def _iteration(self):
        with contexts.Context().session_manager():
            for cluster in self._managed_clusters():
                try:
                    with sql_utils.savepoint(name="managed_ost"):
                        managed.reconcile(cluster)
                except Exception:
                    LOG.exception(
                        "Error provisioning OST VMs for cluster %s", cluster.uuid
                    )
            unscheduled = self._get_unscheduled_clusters()
            nodes = storage_models.StorageNode.objects.get_all(
                filters={
                    "builder": dm_filters.Is(None),
                    "agent": dm_filters.IsNot(None),
                }
            )
            if not unscheduled and not nodes:
                LOG.debug("Nothing to schedule, no unscheduled storage clusters")
                return

            builders = self._get_cluster_builders()
            if not builders:
                LOG.warning(
                    "No storage cluster builders found to schedule clusters %s",
                    [c.uuid for c in unscheduled],
                )
                return

            for node in nodes:
                node.builder = random.choice(builders).uuid
                node.update()

            if not unscheduled:
                return
            agents = ua_models.UniversalAgent.have_capabilities((STORAGE_CLUSTER_CAP,))
            # MDS runs on this core, where the advertised endpoint points.
            core_node = ua_utils.system_uuid()
            available_agents = [
                agent
                for agent in agents.get(STORAGE_CLUSTER_CAP, [])
                if agent.node == core_node
            ]
            if not available_agents:
                LOG.warning(
                    "No storage cluster agents found to schedule clusters %s",
                    [c.uuid for c in unscheduled],
                )
                return

            for cluster in unscheduled:
                builder = random.choice(builders)
                agent = random.choice(available_agents)

                try:
                    cluster.builder = builder.uuid
                    cluster.agent = agent.uuid
                    cluster.update()
                    LOG.info(
                        "The storage cluster %s scheduled to builder %s and agent %s",
                        cluster.uuid,
                        builder.uuid,
                        agent.uuid,
                    )
                except Exception:
                    LOG.exception("Error scheduling storage cluster %s", cluster.uuid)
