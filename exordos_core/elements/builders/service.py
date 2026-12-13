#    Copyright 2025 Genesis Corporation.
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
import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.paas.services import builder

from exordos_core.common.dm import targets
from exordos_core.compute.dm import models as compute_models
from exordos_core.elements import constants as cc
from exordos_core.elements.dm import res_models

LOG = logging.getLogger(__name__)


class CommonBuilder(builder.PaaSBuilder):
    @classmethod
    def service_uuid_by_node_path(
        cls, node_uuid: sys_uuid.UUID, path: str
    ) -> sys_uuid.UUID:
        return sys_uuid.uuid5(node_uuid, path)


class ServiceNodeBuilder(CommonBuilder):
    def __init__(
        self,
        instance_model: tp.Type[res_models.Service] = res_models.Service,
    ):
        super().__init__(instance_model)

    def can_create_instance_resource(self, instance: res_models.Service) -> bool:
        return super().can_create_instance_resource(instance) and bool(
            instance.target.registered_target_nodes(instance.project_id)
        )

    def can_update_instance_resource(
        self, instance: res_models.Service, resource: ua_models.TargetResource
    ) -> bool:
        return super().can_update_instance_resource(instance, resource) and (
            instance.target.registered_target_nodes(instance.project_id) is not None
        )

    def can_actualize_outdated_instance_resource(
        self, instance: res_models.Service
    ) -> bool:
        return super().can_actualize_outdated_instance_resource(instance) and (
            instance.target.registered_target_nodes(instance.project_id) is not None
        )

    def can_actualize_instance_with_outdated_tracked(
        self,
        instance: res_models.Service,
        tracked_instances: tp.Collection[compute_models.NodeSet],
    ) -> bool:
        node_set = next(iter(tracked_instances), None)
        if node_set is None:
            return False

        resource_id = ua_models.RI(
            kind=node_set.get_resource_kind(), uuid=node_set.uuid
        )
        return (
            resource_id in instance.get_tracked_resources()
            and node_set.has_expected_member_count()
            and targets.all_agents_registered(node_set.member_uuids())
        )

    def actualize_instance_derivatives_with_outdated_tracked(
        self,
        instance: res_models.Service,
        tracked_instances: tp.Collection[compute_models.NodeSet],
        derivative_pairs: tp.Collection[
            tuple[
                ua_models.TargetResourceKindAwareMixin,
                ua_models.TargetResourceKindAwareMixin | None,
            ]
        ],
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        node_set = next(iter(tracked_instances))
        paas_collection = builder.PaaSCollection(
            paas_objects=tuple(
                builder.PaaSResourcePair(*pair) for pair in derivative_pairs
            )
        )
        return self._build_for_nodes(instance, paas_collection, node_set.member_uuids())

    def create_paas_objects(
        self, instance: res_models.Service
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        """Create a list of PaaS objects.

        The method returns a list of PaaS objects that are required
        for the instance.
        """

        nodes = instance.target.registered_target_nodes(instance.project_id)
        if not nodes:
            raise RuntimeError("Target stopped being ready before derivative creation")
        return self._build_for_nodes(instance, builder.PaaSCollection(()), nodes)

    def actualize_paas_objects(
        self,
        instance: res_models.Service,
        paas_collection: builder.PaaSCollection,
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        nodes = instance.target.registered_target_nodes(instance.project_id)
        if nodes is None:
            raise RuntimeError("Target stopped being ready before derivative update")
        return self._build_for_nodes(instance, paas_collection, nodes)

    def _build_for_nodes(
        self,
        instance: res_models.Service,
        paas_collection: builder.PaaSCollection,
        nodes: list[sys_uuid.UUID],
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:

        actuals = {
            pair.target.uuid: pair.actual for pair in paas_collection.paas_objects
        }
        if nodes and instance.service_type.kind.startswith("monopoly"):
            # Keep the current node even if the service path changes.
            existing = (
                node
                for target in paas_collection.targets()
                for node in nodes
                if self.service_uuid_by_node_path(node, target.path) == target.uuid
            )
            nodes = [next(existing, nodes[0])]

        actual_resources = [
            res_models.ServiceNode(
                uuid=CommonBuilder.service_uuid_by_node_path(
                    node_uuid,
                    instance.path,
                ),
                agent_uuid=node_uuid,
                name=instance.name,
                path=instance.path,
                target_status=instance.target_status,
                user=instance.user,
                group=instance.group,
                service_type=instance.service_type,
                before=[i.get_dp_obj() for i in instance.before],
                after=[i.get_dp_obj() for i in instance.after],
            )
            for node_uuid in nodes
        ]

        if actual_resources and all(
            resource.is_applied_by(actuals.get(resource.uuid))
            for resource in actual_resources
        ):
            instance.status = cc.ServiceStatus.ACTIVE.value
        else:
            instance.status = cc.ServiceStatus.IN_PROGRESS.value

        return actual_resources
