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
    should_update_on_tracked_change = staticmethod(
        targets.should_update_on_node_set_change
    )

    def __init__(
        self,
        instance_model: tp.Type[res_models.Service] = res_models.Service,
    ):
        super().__init__(instance_model)

    def can_create_instance_resource(self, instance: res_models.Service) -> bool:
        return (
            super().can_create_instance_resource(instance)
            and instance.target.is_tracked_ready()
        )

    def create_paas_objects(
        self, instance: res_models.Service
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        """Create a list of PaaS objects.

        The method returns a list of PaaS objects that are required
        for the instance.
        """

        return self.actualize_paas_objects(
            instance, builder.PaaSCollection(paas_objects=tuple())
        )

    def actualize_paas_objects(
        self,
        instance: res_models.Service,
        paas_collection: builder.PaaSCollection,
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        """Basic update, all derivatives are non-unique"""

        nodes = instance.target.target_nodes()
        actuals = {
            pair.target.uuid: pair.actual for pair in paas_collection.paas_objects
        }
        existing_agents = {
            node
            for pair in paas_collection.paas_objects
            for node in nodes
            if self.service_uuid_by_node_path(node, pair.target.path)
            == pair.target.uuid
        }
        ready_agents = targets.registered_agents(nodes)
        if instance.service_type.kind.startswith("monopoly"):
            nodes = sorted(
                nodes,
                key=lambda node: (
                    node not in existing_agents,
                    node not in ready_agents,
                    node,
                ),
            )[:1]

        ready_nodes = [node for node in nodes if node in ready_agents]
        actual_resources = [
            res_models.ServiceNode(
                uuid=CommonBuilder.service_uuid_by_node_path(
                    node_uuid,
                    instance.path,
                ),
                agent_uuid=node_uuid,
                name=instance.name,
                path=instance.path,
                user=instance.user,
                group=instance.group,
                service_type=instance.service_type,
                before=[i.get_dp_obj() for i in instance.before],
                after=[i.get_dp_obj() for i in instance.after],
            )
            for node_uuid in ready_nodes
        ]

        if (
            nodes
            and len(ready_nodes) == len(nodes)
            and all(
                actuals.get(resource.uuid) and actuals[resource.uuid].status == "ACTIVE"
                for resource in actual_resources
            )
        ):
            instance.status = cc.ServiceStatus.ACTIVE.value
        else:
            instance.status = cc.ServiceStatus.IN_PROGRESS.value

        return actual_resources
