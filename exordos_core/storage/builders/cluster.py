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
from gcl_sdk.agents.universal.services import builder as sdk_builder
from gcl_sdk.agents.universal.services import common as sdk_svc_common
from restalchemy.dm import filters
from restalchemy.storage.sql import utils as sql_utils

from exordos_core.storage import constants as sc
from exordos_core.storage import state
from exordos_core.storage import volumes
from exordos_core.storage.dm import models as storage_models


class StorageClusterBuilderService(sdk_builder.CollectionUniversalBuilderService):
    """Reconcile MDS clusters and OST nodes on their assigned agents.

    OSTs register themselves with MDS; ready agent reports admit their capacity.
    Storage operations share the same
    transaction lock as disk admission.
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
            instance_models=(storage_models.Cluster, storage_models.Node),
            service_spec=svc_spec,
            iter_min_period=iter_min_period,
            iter_pause=iter_pause,
        )

    def prepare_iteration(self) -> tp.Dict[str, tp.Any]:
        """Perform actions before iteration and return the iteration context.

        The result is a dictionary that is passed to the iteration context.
        """
        with storage_models.StorageCluster._get_engine().session_manager() as session:
            state.lock(session)
            volumes.sync_targets(self.ua_service_spec.uuid)
        return {"clause_filters": {"builder": self.ua_service_spec.uuid}}

    def actualize_outdated_instance(
        self,
        current_instance: storage_models.Cluster | storage_models.Node,
        actual_instance: storage_models.AgentStorageCluster | storage_models.Node,
    ) -> None:
        """Sync cluster capacity or admit an OST with matching ready configuration."""
        if isinstance(current_instance, storage_models.Node):
            matches = all(
                getattr(current_instance, field) == getattr(actual_instance, field)
                for field in current_instance.get_resource_target_fields()
            )
            current_instance.status = (
                actual_instance.status if matches else "IN_PROGRESS"
            )
            current_instance.update()
            cluster = storage_models.StorageCluster.objects.get_one(
                filters={"uuid": current_instance.cluster}
            )
            state.sync_cluster(cluster)
            return
        current_instance.storage_pools = actual_instance.storage_pools
        current_instance.capacity_info = actual_instance.capacity_info
        if current_instance.status != sc.CLUSTER_DELETING:
            matches = (
                self._agent_clusters[
                    current_instance.uuid
                ].driver_spec.dump_to_simple_view()
                == actual_instance.driver_spec.dump_to_simple_view()
            )
            current_instance.status = (
                actual_instance.status if matches else "IN_PROGRESS"
            )

    @sql_utils.savepoint()
    def _actualize_new_instance(self, instance):
        if not isinstance(instance, storage_models.Cluster):
            return super()._actualize_new_instance(instance)
        self.pre_create_instance_resource(instance)
        resource = self._agent_clusters[instance.uuid].to_ua_resource()
        resource.insert()
        self._schedule_to_ua_agent(instance, resource)
        self.post_create_instance_resource(instance, resource, ())
        instance.save()
        resource.tracked_at = instance.updated_at
        resource.status = instance.status
        resource.update()

    @sql_utils.savepoint()
    def _actualize_updated_instance(
        self, instance, resource, derivatives=(), tracked_resources=()
    ):
        if not isinstance(instance, storage_models.Cluster):
            return super()._actualize_updated_instance(
                instance, resource, derivatives, tracked_resources
            )
        self.pre_update_instance_resource(instance, resource)
        resource.update_value(self._agent_clusters[instance.uuid].to_ua_resource())
        self.post_update_instance_resource(instance, resource, ())
        instance.save()
        resource.tracked_at = instance.updated_at
        resource.status = instance.status
        resource.update()

    @sql_utils.savepoint()
    def _actualize_outdated_instance(
        self, instance, target_resource, actual_resource, active_status="ACTIVE"
    ):
        if not isinstance(instance, storage_models.Cluster):
            return super()._actualize_outdated_instance(
                instance, target_resource, actual_resource, active_status
            )
        actual = storage_models.AgentStorageCluster.from_ua_resource(actual_resource)
        self.actualize_outdated_instance(instance, actual)
        self._actualize_resource_hash_status(
            target_resource, actual_resource, active_status
        )
        instance.save()
        target_resource.tracked_at = instance.updated_at
        target_resource.status = actual_resource.status
        target_resource.update()

    def prepare_agent_clusters(self, clusters):
        return state.load_agent_clusters(clusters)

    def _model_iteration(self):
        # Collection builders open a separate transaction for each model.
        with storage_models.StorageCluster._get_engine().session_manager() as session:
            state.lock(session)
            if self._instance_model is storage_models.Cluster:
                clusters = storage_models.Cluster.objects.get_all(
                    filters={"builder": filters.EQ(self.ua_service_spec.uuid)}
                )
                self._agent_clusters = self.prepare_agent_clusters(clusters)
            super()._model_iteration()
