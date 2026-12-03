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

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool as ua_pool
from gcl_sdk.agents.universal.drivers import rawstor_specs
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models as ra_models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.dm import types_dynamic

from exordos_core.common import audit
from exordos_core.compute.pool.dm import models as pool_models
from exordos_core.storage import constants as sc


class StorageCluster(
    ra_models.ModelWithUUID,
    ra_models.ModelWithNameDesc,
    ra_models.ModelWithTimestamp,
    audit.AuditLogSQLStorableMixin,
    ra_models.SimpleViewMixin,
):
    """A storage cluster - a dissagregated storage backend disks can be
    scheduled onto in addition to a hypervisor's own local pools.

    Deliberately not a subtype of MachinePool: the "coordinator resource"
    wiring it needs (InstanceMixin, get_resource_kind/get_filter_clause/
    get_resource_target_fields, generic UA builder dispatch) has no
    VM-specific code in it - the VM-specificity lives entirely in
    MachinePool's own fields (machine_type, cores_ratio/ram_ratio), none
    of which a storage cluster needs.
    """

    __tablename__ = "storage_clusters"

    driver_spec = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(ua_pool.RawstorStorageClusterDriverSpec),
        ),
        required=True,
    )
    nodes = properties.property(types.Integer(min_value=0), default=0, read_only=True)
    size = properties.property(
        types.Integer(min_value=1, max_value=1000000), default=10, read_only=True
    )
    cpu = properties.property(types.Integer(min_value=1), default=2, read_only=True)
    ram = properties.property(types.Integer(min_value=1), default=2048, read_only=True)
    capacity_info = properties.property(types.Dict(), default=dict)
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    builder = properties.property(types.AllowNone(types.UUID()), default=None)
    status = properties.property(
        types.Enum(
            [s.value for s in ua_pool.MachinePoolStatus]
            + [sc.CLUSTER_DELETING, "ERROR"]
        ),
        default=ua_pool.MachinePoolStatus.DISABLED.value,
    )
    storage_pools = properties.property(
        types.TypedList(
            types_dynamic.KindModelSelectorType(
                types_dynamic.KindModelType(ua_pool.ThinStoragePool),
            ),
        ),
        default=list,
    )


class AgentStorageCluster(
    ra_models.ModelWithUUID,
    ua_models.TargetResourceKindAwareMixin,
    pool_models.SchedulableToAgentFromAgentFieldMixin,
):
    """The aggregate agent contract, independent of the persisted cluster."""

    driver_spec = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(ua_pool.RawstorStorageClusterAgentSpec),
        ),
        required=True,
    )
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    status = properties.property(types.String(), default="IN_PROGRESS")
    capacity_info = properties.property(types.Dict(), default=dict)
    storage_pools = properties.property(
        types.TypedList(
            types_dynamic.KindModelSelectorType(
                types_dynamic.KindModelType(ua_pool.ThinStoragePool),
            )
        ),
        default=list,
    )

    @classmethod
    def get_resource_kind(cls):
        return "storage_cluster"

    def get_resource_target_fields(self):
        return frozenset(("uuid", "driver_spec"))


class StorageInstanceMixin(
    ua_models.InstanceWithDerivativesMixin, ua_models.ReadinessMixin
):
    @classmethod
    def get_filter_clause(cls, builder, **kwargs):
        return {"builder": dm_filters.EQ(str(builder))}

    def is_ready_to_actualize(self):
        # API edits and member touches may commit after the SDK selects this
        # instance. Only reconcile that revision while holding its row lock.
        return (
            type(self).objects.get_one_or_none(
                filters={"uuid": self.uuid, "updated_at": self.updated_at}, locked=True
            )
            is not None
        )


class Cluster(StorageCluster, StorageInstanceMixin):
    __derivative_model_map__ = {"storage_cluster": AgentStorageCluster}

    @classmethod
    def get_resource_kind(cls) -> str:
        return "storage_cluster_instance"

    def get_resource_ignore_fields(self):
        return set(super().get_resource_ignore_fields()) | {
            "nodes",
            "size",
            "cpu",
            "ram",
        }

    def get_resource_target_fields(self) -> tp.Collection[str]:
        """Return the collection of target fields.

        Refer to the Resource model for more details about target fields.
        """
        return frozenset(("uuid", "driver_spec"))


class ClusterChildMixin:
    """Signal aggregate changes through the parent instance, never its target."""

    admission_fields: tuple[str, ...]

    def touch_parent(self, session=None, *, affects_admission=True):
        parent = StorageCluster.objects.get_one_or_none(
            filters={"uuid": self.cluster}, session=session, locked=True
        )
        if parent is not None:
            if (
                affects_admission
                and parent.status == ua_pool.MachinePoolStatus.ACTIVE.value
            ):
                parent.status = ua_pool.MachinePoolStatus.IN_PROGRESS.value
            parent.update(session=session, force=True)

    def insert(self, session=None):
        with self._get_engine().session_manager(session=session) as session:
            super().insert(session=session)
            self.touch_parent(session=session)

    def update(self, session=None, force=False):
        if self.is_dirty() or force:
            with self._get_engine().session_manager(session=session) as session:
                affects_admission = any(
                    self.properties[field].is_dirty() for field in self.admission_fields
                )
                super().update(session=session, force=force)
                self.touch_parent(session=session, affects_admission=affects_admission)

    def delete(self, session=None):
        with self._get_engine().session_manager(session=session) as session:
            result = super().delete(session=session)
            self.touch_parent(session=session)
            return result


class StorageNode(
    ClusterChildMixin,
    ra_models.ModelWithUUID,
    ra_models.ModelWithNameDesc,
    ra_models.ModelWithTimestamp,
    audit.AuditLogSQLStorableMixin,
    ra_models.SimpleViewMixin,
):
    """An OST endpoint belonging to exactly one storage cluster."""

    admission_fields = ("agent", "status", "driver_spec")
    __tablename__ = "storage_nodes"
    cluster = properties.property(types.UUID(), required=True)
    driver_spec = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(rawstor_specs.RawstorNodeDriverSpec),
        ),
        required=True,
    )
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    builder = properties.property(types.AllowNone(types.UUID()), default=None)
    status = properties.property(
        types.Enum(["NEW", "IN_PROGRESS", "ACTIVE", "ERROR"]), default="NEW"
    )


class AgentStorageNode(
    ra_models.ModelWithUUID,
    ua_models.TargetResourceKindAwareMixin,
    pool_models.SchedulableToAgentFromAgentFieldMixin,
):
    """The OST payload: public node settings plus the owning MDS endpoint."""

    cluster = properties.property(types.UUID(), required=True)
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    driver_spec = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(rawstor_specs.RawstorNodeAgentSpec),
        ),
        required=True,
    )
    status = properties.property(
        types.Enum(["NEW", "IN_PROGRESS", "ACTIVE", "ERROR"]), default="NEW"
    )

    @classmethod
    def get_resource_kind(cls):
        return "storage_node"

    def get_resource_target_fields(self):
        return frozenset(("uuid", "cluster", "agent", "driver_spec"))


class Node(StorageNode, StorageInstanceMixin):
    __derivative_model_map__ = {"storage_node": AgentStorageNode}

    @classmethod
    def get_resource_kind(cls):
        return "storage_node_instance"

    def get_resource_target_fields(self):
        return frozenset(("uuid", "cluster", "agent", "driver_spec"))


class StoragePool(
    ClusterChildMixin,
    ra_models.ModelWithUUID,
    ra_models.ModelWithNameDesc,
    ra_models.ModelWithTimestamp,
    audit.AuditLogSQLStorableMixin,
    ra_models.SimpleViewMixin,
):
    """A disk creation policy sharing the cluster's physical OST capacity."""

    admission_fields = ("name", "tier", "ephemeral", "driver_spec")
    __tablename__ = "storage_pools"
    cluster = properties.property(types.UUID(), required=True)
    tier = properties.property(types.Enum(["COLD", "WARM", "HOT"]), default="WARM")
    ephemeral = properties.property(types.Boolean(), default=True)
    driver_spec = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(rawstor_specs.RawstorPoolDriverSpec),
        ),
        required=True,
    )
