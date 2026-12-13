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
from exordos_core.config import constants as cc
from exordos_core.config.dm import models

LOG = logging.getLogger(__name__)


class ConfigServiceBuilder(builder.PaaSBuilder):
    def __init__(
        self,
        instance_model: tp.Type[models.Config] = models.Config,
        **kwargs,
    ):
        super().__init__(instance_model, **kwargs)

    def can_create_instance_resource(self, instance: models.Config) -> bool:
        if not instance.target.are_owners_alive():
            LOG.error("Config %s has no owners, delete it.", instance.uuid)
            instance.delete()
            return False
        return super().can_create_instance_resource(instance) and bool(
            instance.target.registered_target_nodes(instance.project_id)
        )

    def can_update_instance_resource(
        self, instance: models.Config, resource: ua_models.TargetResource
    ) -> bool:
        return super().can_update_instance_resource(instance, resource) and (
            instance.target.registered_target_nodes(instance.project_id) is not None
        )

    def can_actualize_outdated_instance_resource(self, instance: models.Config) -> bool:
        return super().can_actualize_outdated_instance_resource(instance) and (
            instance.target.registered_target_nodes(instance.project_id) is not None
        )

    def can_actualize_instance_with_outdated_tracked(
        self,
        instance: models.Config,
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
        instance: models.Config,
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
        self, instance: models.Config
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        nodes = instance.target.registered_target_nodes(instance.project_id)
        if not nodes:
            raise RuntimeError("Target stopped being ready before derivative creation")
        return self._build_for_nodes(instance, builder.PaaSCollection(()), nodes)

    def actualize_paas_objects(
        self,
        instance: models.Config,
        paas_collection: builder.PaaSCollection,
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        nodes = instance.target.registered_target_nodes(instance.project_id)
        if nodes is None:
            raise RuntimeError("Target stopped being ready before derivative update")
        return self._build_for_nodes(instance, paas_collection, nodes)

    def _build_for_nodes(
        self,
        instance: models.Config,
        paas_collection: builder.PaaSCollection,
        nodes: list[sys_uuid.UUID],
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        renders = [instance.build_render(node) for node in nodes]

        actuals = {
            pair.target.uuid: pair.actual for pair in paas_collection.paas_objects
        }
        if renders and all(
            render.is_applied_by(actuals.get(render.uuid)) for render in renders
        ):
            instance.status = cc.ConfigStatus.ACTIVE.value
        else:
            instance.status = cc.ConfigStatus.IN_PROGRESS.value

        return renders
