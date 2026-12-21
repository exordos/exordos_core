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

import datetime
import typing as tp

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool as ua_pool
from gcl_sdk.agents.universal.drivers import rawstor_specs
from restalchemy.common import exceptions as ra_exc
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models as ra_models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.dm import types_dynamic
from restalchemy.storage.sql import orm

from exordos_core.common import audit
from exordos_core.compute.pool.dm import models as pool_models
from exordos_core.storage import placement


class ManagedOSTShrinkError(ra_exc.ValidationErrorException):
    message = "Decreasing %(field)s on a storage cluster is unsupported"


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
    nodes = properties.property(types.Integer(min_value=0), default=0)
    size = properties.property(
        types.Integer(min_value=1, max_value=1000000), default=10
    )
    cpu = properties.property(types.Integer(min_value=1, max_value=4096), default=2)
    ram = properties.property(types.Integer(min_value=1), default=2048)
    capacity_info = properties.property(types.Dict(), default=dict)
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    builder = properties.property(types.AllowNone(types.UUID()), default=None)
    status = properties.property(
        types.Enum([s.value for s in ua_pool.MachinePoolStatus] + ["ERROR"]),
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

    def update(self, session=None, force=False):
        moved = any(self.properties[n].is_dirty() for n in ("builder", "agent"))
        with self._get_engine().session_manager(session=session) as session:
            growing = [
                key for key in ("nodes", "size") if self.properties[key].is_dirty()
            ]
            if growing:
                # Compare against the latest committed values even for concurrent edits.
                current = StorageCluster.objects.get_one(
                    filters={"uuid": self.uuid}, session=session, locked=True
                )
                for key in growing:
                    if getattr(self, key) < getattr(current, key):
                        raise ManagedOSTShrinkError(field=key)
            super().update(session=session, force=force)
            if moved:
                Volume.follow_cluster(self, session=session)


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
        # The whole driver_spec is hashed. This is safe because the agent
        # does not fill in nested values: RawstorStorageClusterDriver.restore()
        # only rewrites endpoint as mds://<netloc>/, which the API stores
        # verbatim (see _canonical_mds_endpoint), and nodes/pools come back
        # unchanged from the agent's meta file (RawstorPoolPolicy has no
        # defaults). Declare a value_shape here if that ever changes.
        return frozenset(("uuid", "driver_spec"))


class StorageInstanceMixin(
    ua_models.InstanceWithDerivativesMixin, ua_models.ReadinessMixin
):
    @classmethod
    def get_filter_clause(cls, builder, **kwargs):
        return {"builder": dm_filters.EQ(str(builder))}

    def is_ready_to_actualize(self):
        # API edits and member touches may commit after the SDK selects this
        # instance. Skip the revision if it is no longer the stored one.
        return (
            type(self).objects.get_one_or_none(
                filters={"uuid": self.uuid, "updated_at": self.updated_at}
            )
            is not None
        )


class Cluster(StorageCluster, StorageInstanceMixin):
    __derivative_model_map__ = {"storage_cluster": AgentStorageCluster}

    @classmethod
    def get_resource_kind(cls) -> str:
        return "storage_cluster_instance"

    def get_resource_ignore_fields(self):
        # nodes is a target field below: managed OST VMs are retired from the
        # stored snapshot once the cluster row is gone.
        return set(super().get_resource_ignore_fields()) | {"size", "cpu", "ram"}

    def get_resource_target_fields(self) -> tp.Collection[str]:
        """Return the collection of target fields.

        Refer to the Resource model for more details about target fields.
        """
        return frozenset(("uuid", "driver_spec", "nodes"))

    def is_ready_to_delete(self):
        # The cluster row is already gone. Keep MDS running until the agents
        # have stopped and acknowledged every OST of this cluster.
        for resource_model in (ua_models.TargetResource, ua_models.Resource):
            if any(
                str(r.value.get("cluster")) == str(self.uuid)
                for r in resource_model.objects.get_all(
                    filters={"kind": dm_filters.EQ("storage_node")}
                )
            ):
                return False
        return True


class ClusterChildMixin:
    """Signal aggregate changes through the parent instance, never its target."""

    admission_fields: tuple[str, ...]

    def touch_parent(self, session=None, *, affects_admission=True):
        parent = StorageCluster.objects.get_one_or_none(
            filters={"uuid": self.cluster}, session=session
        )
        if parent is not None:
            if (
                affects_admission
                and parent.status == ua_pool.MachinePoolStatus.ACTIVE.value
            ):
                parent.status = ua_pool.MachinePoolStatus.IN_PROGRESS.value
            # A new updated_at makes the builder reconcile the cluster again.
            # Only the changed columns are written, so concurrent edits of
            # other cluster fields are kept.
            parent.properties["updated_at"].set_value_force(
                datetime.datetime.now(datetime.timezone.utc)
            )
            parent.update(session=session)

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


class Volume(
    ra_models.ModelWithUUID,
    ra_models.ModelWithTimestamp,
    ua_models.InstanceMixin,
    ua_models.ReadinessMixin,
    ua_models.SchedulableToAgentMixin,
    orm.SQLStorableMixin,
    ra_models.SimpleViewMixin,
):
    """A RawStor object the cluster agent keeps for a hypervisor disk.

    The storage_volumes row exists exactly while the disk is placed on a
    RawStor pool (sync_disk, called after every write of the disk row), its
    builder and agent follow the cluster (follow_cluster), and updated_at
    moves only when a published value changes.
    """

    __tablename__ = "storage_volumes"
    cluster = properties.property(types.UUID(), required=True)
    builder = properties.property(types.AllowNone(types.UUID()), default=None)
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    project_id = properties.property(types.UUID(), required=True)
    size = properties.property(types.Integer(min_value=1), required=True)
    storage_pool = properties.property(types.String(), required=True)
    storage_location = properties.property(types.String(), required=True)
    storage_policy = properties.property(types.Dict(), required=True)
    status = properties.property(types.String(), default="NEW")

    @classmethod
    def get_resource_kind(cls) -> str:
        return "storage_volume"

    @classmethod
    def get_filter_clause(cls, builder, **kwargs):
        return {"builder": dm_filters.EQ(str(builder))}

    def get_resource_ignore_fields(self) -> tp.Collection[str]:
        return {"builder", "agent", "status", "created_at", "updated_at"}

    def schedule_to_ua_agent(self, **kwargs):
        return self.agent

    @classmethod
    def sync_disk(cls, disk, session=None, admitted=False):
        """Mirror the RawStor placement of `disk`; drop the row otherwise.

        A new size of an existing disk is published only with admitted=True:
        the pool builder passes it once the pool has room for the growth.
        """
        row = cls.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(disk.uuid)}, session=session
        )
        cluster = None
        if disk.storage_backend == "rawstor" and disk.storage_location:
            pool = StoragePool.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(disk.storage_pool)}, session=session
            )
            if pool is not None:
                cluster = StorageCluster.objects.get_one(
                    filters={"uuid": dm_filters.EQ(pool.cluster)}, session=session
                )
        if cluster is None:
            if row is not None:
                row.delete(session=session)
            return
        values = {
            "cluster": cluster.uuid,
            "builder": cluster.builder,
            "agent": cluster.agent,
            "project_id": disk.project_id,
            "size": disk.size if row is None or admitted else row.size,
            "storage_pool": disk.storage_pool,
            "storage_location": disk.storage_location,
            # pool_uuid is only for the hypervisor attachment.
            "storage_policy": {
                k: v for k, v in disk.storage_policy.items() if k != "pool_uuid"
            },
        }
        if row is None:
            cls(uuid=disk.uuid, **values).insert(session=session)
            return
        changed = {k: v for k, v in values.items() if getattr(row, k) != v}
        for name, value in changed.items():
            setattr(row, name, value)
        if changed:
            row.update(session=session)

    @classmethod
    def follow_cluster(cls, cluster, session=None):
        """Carry the builder and agent of `cluster` to its volumes."""
        for row in cls.objects.get_all(
            filters={"cluster": dm_filters.EQ(cluster.uuid)}, session=session
        ):
            if (row.builder, row.agent) != (cluster.builder, cluster.agent):
                row.builder, row.agent = cluster.builder, cluster.agent
                row.update(session=session)

    def is_ready_to_actualize(self):
        if self.agent is None:
            # The cluster has no Core agent yet; keep waiting for it.
            return False
        # The job is keyed by the disk UUID only. If the disk moved to another
        # cluster, retire the old object before publishing the new one.
        kind = self.get_resource_kind()
        for model in (ua_models.TargetResource, ua_models.Resource):
            old = model.objects.get_one_or_none(
                filters={"kind": dm_filters.EQ(kind), "uuid": dm_filters.EQ(self.uuid)}
            )
            if old is None or str(old.value.get("cluster")) == str(self.cluster):
                continue
            if model is ua_models.TargetResource and not self._is_attached(old.value):
                old.delete()
            return False
        # API edits may commit after the SDK selects this instance. Skip the
        # revision if it is no longer the stored one.
        return (
            type(self).objects.get_one_or_none(
                filters={"uuid": self.uuid, "updated_at": self.updated_at}
            )
            is not None
        )

    def is_ready_to_delete(self):
        # The disk row is already gone; keep the object until no hypervisor
        # attachment references it.
        return not self._is_attached(self.dump_to_simple_view())

    def _is_attached(self, job):
        local_pools = {}
        return any(
            placement.references_object(resource.value, job, local_pools)
            for model in (ua_models.TargetResource, ua_models.Resource)
            for resource in model.objects.get_all(
                filters={
                    "kind": dm_filters.EQ("pool_volume"),
                    "uuid": dm_filters.EQ(self.uuid),
                }
            )
        )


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
