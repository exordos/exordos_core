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

import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.clients.orch import base as orch_base
from gcl_sdk.agents.universal.drivers import pool
from gcl_sdk.agents.universal.drivers import rawstor_specs
from gcl_sdk.agents.universal.services import builder as sdk_builder
from gcl_sdk.agents.universal.services import common as sdk_svc_common
from gcl_sdk.paas.services import builder as sdk_paas_builder
from restalchemy.dm import filters

from exordos_core.storage import managed
from exordos_core.storage import tls
from exordos_core.storage.dm import models as storage_models


class StorageClusterBuilderService(
    sdk_paas_builder.PaaSBuilder, sdk_builder.CollectionUniversalBuilderService
):
    """Reconcile MDS clusters, OST nodes and objects on their assigned agents.

    OSTs register themselves with MDS; ready agent reports admit their capacity.
    Unassigned control-plane instances own the agent-facing derivatives.
    """

    def __init__(
        self,
        uuid: sys_uuid.UUID,
        orch_client: orch_base.AbstractOrchClient,
        iter_min_period: int = 1,
        iter_pause: float = 0.1,
    ) -> None:
        svc_spec = sdk_svc_common.UAServiceSpec(
            uuid=uuid,
            orch_client=orch_client,
            capabilities=("builder_storage_cluster",),
            name=f"storage_cluster_builder {str(uuid)[:8]}",
        )

        super().__init__(
            instance_models=(
                storage_models.Cluster,
                storage_models.Node,
                storage_models.Volume,
            ),
            service_spec=svc_spec,
            iter_min_period=iter_min_period,
            iter_pause=iter_pause,
        )

    def prepare_iteration(self) -> tp.Dict[str, tp.Any]:
        """Refresh certificates and select instances assigned to this builder."""
        with storage_models.StorageCluster._get_engine().session_manager():
            tls.refresh_targets(
                ("storage_cluster", "storage_node"),
                builder_uuid=self.ua_service_spec.uuid,
            )
            tls.prune_unused_certificates()
        return {"clause_filters": {"builder": self.ua_service_spec.uuid}}

    def pre_update_instance_resource(self, instance, resource):
        if isinstance(instance, storage_models.Volume):
            # The cluster may have moved to another Core agent.
            resource.agent = instance.agent

    def pre_delete_instance_resource(self, resource):
        # Called only after every OST of the cluster has been stopped.
        if self._instance_model is storage_models.Cluster:
            managed.delete_nodes(
                storage_models.Cluster.restore_from_simple_view(**resource.value)
            )

    def enable_schedule_paas_objects(self):
        # Derivatives use the SDK's SchedulableToAgentMixin helper directly.
        return False

    @staticmethod
    def _agent_driver_spec(cluster, nodes, policies):
        """Build the typed aggregate from already fetched domain objects."""
        spec = cluster.driver_spec.dump_to_simple_view()
        spec["tls"] = tls.bundle("mds", cluster.uuid, cluster.agent)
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
                    field: getattr(policy, field)
                    for field in ("name", "tier", "ephemeral")
                },
                **{
                    field: getattr(policy.driver_spec, field)
                    for field in ("mirrors", "failure_domain")
                },
            }
            for policy in policies
        }
        return pool.RawstorStorageClusterAgentSpec.restore_from_simple_view(**spec)

    def create_paas_objects(self, instance):
        """Assemble derivatives from SQL inputs without changing domain state."""
        if isinstance(instance, storage_models.Cluster):
            nodes = storage_models.StorageNode.objects.get_all(
                filters={"cluster": filters.EQ(instance.uuid)}
            )
            policies = storage_models.StoragePool.objects.get_all(
                filters={"cluster": filters.EQ(instance.uuid)}
            )
            return [
                storage_models.AgentStorageCluster(
                    uuid=instance.uuid,
                    agent=instance.agent,
                    driver_spec=self._agent_driver_spec(instance, nodes, policies),
                )
            ]
        cluster = storage_models.StorageCluster.objects.get_one(
            filters={"uuid": filters.EQ(instance.cluster)}
        )
        return [
            storage_models.AgentStorageNode(
                uuid=instance.uuid,
                cluster=instance.cluster,
                agent=instance.agent,
                driver_spec=rawstor_specs.RawstorNodeAgentSpec.restore_from_simple_view(
                    **instance.driver_spec.dump_to_simple_view(),
                    mds=cluster.driver_spec.endpoint,
                    tls=tls.bundle('ost', instance.uuid, instance.agent),
                ),
                status=instance.status,
            )
        ]

    def update_instance_derivatives(self, instance, resource, derivative_pairs):
        derivatives = super().update_instance_derivatives(
            instance, resource, derivative_pairs
        )
        if isinstance(instance, storage_models.Cluster):
            # A metadata-only edit will not trigger a new MDS report.
            (desired,) = derivatives
            actual = next((actual for _, actual in derivative_pairs), None)
            instance.status = self._reported_status(desired, actual)
            desired.status = instance.status
        return derivatives

    @staticmethod
    def _reported_status(desired, actual):
        if actual is None:
            return "IN_PROGRESS"
        _, desired_spec = desired.get_ua_all_and_target_values()
        _, reported_spec = actual.get_ua_all_and_target_values()
        return actual.status if desired_spec == reported_spec else "IN_PROGRESS"

    def actualize_paas_objects_source_data_plane(self, instance, paas_collection):
        derivatives = super().actualize_paas_objects_source_data_plane(
            instance, paas_collection
        )
        (desired,) = derivatives
        (pair,) = paas_collection.paas_objects
        if pair.actual is not None:
            if isinstance(instance, storage_models.Cluster):
                instance.storage_pools = pair.actual.storage_pools
                instance.capacity_info = pair.actual.capacity_info
            instance.status = self._reported_status(desired, pair.actual)
            desired.status = instance.status
        return derivatives
