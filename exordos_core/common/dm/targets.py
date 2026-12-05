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

import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.dm import types_dynamic

from exordos_core.compute.dm import models as nm


def registered_agents(node_uuids: tp.Collection[sys_uuid.UUID]) -> set[sys_uuid.UUID]:
    if not node_uuids:
        return set()
    return {
        agent.uuid
        for agent in ua_models.UniversalAgent.objects.get_all(
            filters={"uuid": dm_filters.In(node_uuids)}
        )
        if agent.uuid == agent.node
    }


class AbstractTarget(types_dynamic.AbstractKindModel, models.SimpleViewMixin):
    def target_nodes(self) -> tp.List[sys_uuid.UUID]:
        """Returns list of target nodes where config should be deployed."""
        return []

    def owners(self) -> tp.List[sys_uuid.UUID]:
        """Return list of owners objects where config bind to.

        For instance, the simplest case if an ordinary node config.
        In that case, the owner and target is the node itself.
        A more complex case is when a config is bound to a node set.
        In this case the owner is the set and the targets are all nodes
        in this set.
        """
        return []

    def are_owners_alive(self) -> bool:
        raise NotImplementedError()

    def tracked_resources(self) -> tp.Collection[ua_models.RI]:
        return ()

    def is_tracked_ready(self) -> bool:
        return True


class NodeTarget(AbstractTarget):
    KIND = "node"

    node = properties.property(types.UUID(), required=True)

    @classmethod
    def from_node(cls, node: sys_uuid.UUID) -> "NodeTarget":
        return cls(node=node)

    def target_nodes(self) -> tp.List[sys_uuid.UUID]:
        return [self.node]

    def owners(self) -> tp.List[sys_uuid.UUID]:
        """It's the simplest case with an ordinary node config.

        In that case, the owner and target is the node itself.
        If owners are deleted, the config will be deleted as well.
        """
        return [self.node]

    def _fetch_nodes(self) -> tp.List[nm.Node]:
        return nm.Node.objects.get_all(filters={"uuid": str(self.node)})

    def are_owners_alive(self) -> bool:
        return bool(self._fetch_nodes())


class NodeSetTarget(AbstractTarget):
    KIND = "node_set"

    node_set = properties.property(types.UUID(), required=True)

    @classmethod
    def from_node_set(cls, node_set: sys_uuid.UUID) -> "NodeSetTarget":
        return cls(node_set=node_set)

    def target_nodes(self) -> tp.List[sys_uuid.UUID]:
        return [node.uuid for node in self._fetch_nodes()]

    def owners(self) -> tp.List[sys_uuid.UUID]:
        """It's the simplest case with an ordinary node config.

        In that case, the owner and target is the node itself.
        If owners are deleted, the config will be deleted as well.
        """
        return [self.node_set]

    def _fetch_nodes(self) -> tp.List[nm.Node]:
        return nm.Node.objects.get_all(
            filters={"node_set": dm_filters.EQ(str(self.node_set))}
        )

    def are_owners_alive(self) -> bool:
        return (
            nm.NodeSet.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(self.node_set)}
            )
            is not None
        )

    def tracked_resources(self) -> tp.Collection[ua_models.RI]:
        return (ua_models.RI(kind="node_set", uuid=self.node_set),)

    def is_tracked_ready(self) -> bool:
        return (
            ua_models.TargetResource.objects.get_one_or_none(
                filters={
                    "uuid": dm_filters.EQ(self.node_set),
                    "kind": dm_filters.EQ("node_set"),
                }
            )
            is not None
        )


def should_update_on_node_set_change(
    instance: ua_models.InstanceMixin,
    tracked_instances: tp.Collection[ua_models.InstanceMixin],
) -> bool:
    target = getattr(instance, "target", None)
    project_id = getattr(instance, "project_id", None)
    return isinstance(target, NodeSetTarget) and any(
        isinstance(node_set, nm.NodeSet)
        and node_set.uuid == target.node_set
        and node_set.project_id == project_id
        for node_set in tracked_instances
    )
