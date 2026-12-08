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

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.paas.services import builder

from exordos_core.common.dm import targets
from exordos_core.config import constants as cc
from exordos_core.config.dm import models

LOG = logging.getLogger(__name__)


class ConfigServiceBuilder(builder.PaaSBuilder):
    should_update_on_tracked_change = staticmethod(
        targets.should_update_on_node_set_change
    )

    def __init__(
        self,
        instance_model: tp.Type[models.Config] = models.Config,
        **kwargs,
    ):
        super().__init__(instance_model, **kwargs)

    def can_create_instance_resource(self, instance: models.Config) -> bool:
        if not super().can_create_instance_resource(instance):
            return False
        if not instance.target.are_owners_alive():
            LOG.error("Config %s has no owners, delete it.", instance.uuid)
            instance.delete()
            return False
        return instance.target.is_tracked_ready() and bool(
            targets.registered_agents(instance.target_nodes())
        )

    def create_paas_objects(
        self, instance: models.Config
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        return self.actualize_paas_objects(
            instance, builder.PaaSCollection(paas_objects=tuple())
        )

    def actualize_paas_objects(
        self,
        instance: models.Config,
        paas_collection: builder.PaaSCollection,
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        nodes = instance.target_nodes()
        ready_agents = targets.registered_agents(nodes)
        ready_nodes = sorted(node for node in nodes if node in ready_agents)
        renders = [instance.build_render(node) for node in ready_nodes]

        actuals = {
            pair.target.uuid: pair.actual for pair in paas_collection.paas_objects
        }
        if (
            nodes
            and len(ready_nodes) == len(nodes)
            and all(
                (actual := actuals.get(render.uuid)) is not None
                and actual.status == cc.ConfigStatus.ACTIVE
                and actual.get_ua_all_and_target_values()[1]
                == render.get_ua_all_and_target_values()[1]
                for render in renders
            )
        ):
            instance.status = cc.ConfigStatus.ACTIVE.value
        else:
            instance.status = cc.ConfigStatus.IN_PROGRESS.value

        return renders
