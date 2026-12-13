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


def all_agents_registered(nodes: tp.Collection[sys_uuid.UUID]) -> bool:
    return registered_agents(nodes) == set(nodes)


class AbstractTarget(types_dynamic.AbstractKindModel, models.SimpleViewMixin):
    def target_nodes(self) -> tp.List[sys_uuid.UUID]:
        """Returns list of target nodes where config should be deployed."""
        return []

    def registered_target_nodes(
        self, project_id: sys_uuid.UUID
    ) -> list[sys_uuid.UUID] | None:
        """Return the target nodes once all their agents are registered.

        Return None while the target is unavailable or an agent is missing.
        An empty list means the target is ready and has no members.
        """
        nodes = self.target_nodes()
        return nodes if all_agents_registered(nodes) else None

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

    def registered_target_nodes(
        self, project_id: sys_uuid.UUID
    ) -> list[sys_uuid.UUID] | None:
        """Return the full NodeSet membership once its resource and agents exist.

        Return None until the NodeSet can be reconciled. Return an empty list
        for an empty NodeSet whose expected member count is zero.
        """
        node_set_resource = ua_models.TargetResource.objects.get_one_or_none(
            filters={"uuid": self.node_set, "kind": "node_set"}
        )
        if node_set_resource is None:
            return None

        # TODO: Authorize NodeSet bindings at API and driver entry points,
        # including explicit cross-project access, then remove project_id here.
        node_set = nm.NodeSet.objects.get_one_or_none(
            filters={"uuid": self.node_set, "project_id": project_id}
        )
        if node_set is None or not node_set.has_expected_member_count():
            return None

        nodes = node_set.member_uuids()
        return nodes if all_agents_registered(nodes) else None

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


class NodeSetTrackingMixin:
    target: AbstractTarget

    __tracked_instances_model_map__ = {"node_set": nm.NodeSet}

    def get_tracked_resources(self) -> tp.Collection[ua_models.RI]:
        target = self.target
        if isinstance(target, NodeSetTarget):
            return (ua_models.RI(kind="node_set", uuid=target.node_set),)
        return ()
