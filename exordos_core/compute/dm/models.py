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

from collections import abc
import logging
import random
import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool as ua_pool
from gcl_sdk.infra import constants as ic
from gcl_sdk.infra.dm import models as infra_models
import netaddr
from restalchemy.common import exceptions as ra_e
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import relationships
from restalchemy.dm import types
from restalchemy.dm import types_dynamic
from restalchemy.dm import types_network as types_net
from restalchemy.storage import exceptions as ra_storage_exc
from restalchemy.storage.sql import orm

from exordos_core.cloud import locking
from exordos_core.cloud import models as cloud_models
from exordos_core.cloud import specs
from exordos_core.common import audit as audit_models
from exordos_core.common import constants as cc
from exordos_core.common import exceptions as ex_exceptions
from exordos_core.common import system
from exordos_core.common import utils
from exordos_core.common.dm import models as cm
from exordos_core.common.dm import networking as networking_types
from exordos_core.compute import constants as nc
from exordos_core.network import subnet as subnet_utils
from exordos_core.quota.dm import models as quota_models

LOG = logging.getLogger(__name__)


if tp.TYPE_CHECKING:
    from exordos_core.network.driver import base as network_base


# The power states the control plane may request. The other ones are
# reported by the data plane only.
TARGET_POWER_STATES = (
    ic.PowerState.ON.value,
    ic.PowerState.OFF.value,
    ic.PowerState.REBOOT.value,
)


class IPRange(types.BaseType):
    SEPARATOR = "-"

    def __init__(self, **kwargs):
        super(IPRange, self).__init__(openapi_type="string", **kwargs)

    def validate(self, value):
        return isinstance(value, netaddr.IPRange)

    def to_simple_type(self, value):
        return str(value)

    def from_simple_type(self, value):
        return netaddr.IPRange(*value.split(self.SEPARATOR))

    def from_unicode(self, value):
        return self.from_simple_type(value)


class MachinePool(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    audit_models.AuditLogSQLStorableMixin,
    orm.SQLStorableWithJSONFieldsMixin,
    models.SimpleViewMixin,
):
    __tablename__ = "machine_pools"
    __audit_excluded_fields__ = (
        audit_models.AuditLogSQLStorableMixin.__audit_excluded_fields__ | {"auth"}
    )
    __jsonfields__ = ["driver_state", "network_defaults"]

    project_id = properties.property(types.UUID(), default=lambda: sys_uuid.UUID(int=0))
    driver_state = properties.property(types.Dict(), default=dict)
    network_defaults = properties.property(types.Dict(), default=dict)

    driver_spec = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(ua_pool.LibvirtPoolDriverSpec),
            types_dynamic.KindModelType(ua_pool.ExordosLocalHyperDriverSpec),
            types_dynamic.KindModelType(ua_pool.DummyPoolDriverSpec),
            types_dynamic.KindModelType(specs.OpenStackHypervisorSpec),
            types_dynamic.KindModelType(specs.CoreHypervisorSpec),
        ),
        required=True,
    )
    site = properties.property(
        types.AllowNone(types.String(min_length=1, max_length=255)), default=None
    )
    agent = properties.property(types.AllowNone(types.UUID()), default=None)
    builder = properties.property(types.AllowNone(types.UUID()), default=None)
    # Node uuid of the hypervisor host whose universal agent wires the
    # pool's guests into the SDN dataplane (the fabric lives on the
    # hypervisor). None — guests wire themselves.
    hypervisor_node = properties.property(types.AllowNone(types.UUID()), default=None)
    machine_type = properties.property(
        types.Enum([t.value for t in ua_pool.NodeType]),
        default=ua_pool.NodeType.VM.value,
    )
    status = properties.property(
        types.Enum([s.value for s in ua_pool.MachinePoolStatus]),
        default=ua_pool.MachinePoolStatus.DISABLED.value,
    )

    avail_cores = properties.property(types.Integer(), default=0)
    avail_ram = properties.property(types.Integer(), default=0)
    all_cores = properties.property(types.Integer(), default=0)
    all_ram = properties.property(types.Integer(), default=0)
    cores_ratio = properties.property(types.Float(min_value=0.0), default=1.0)
    ram_ratio = properties.property(types.Float(min_value=0.0), default=1.0)

    storage_pools = properties.property(
        types.TypedList(
            types_dynamic.KindModelSelectorType(
                types_dynamic.KindModelType(ua_pool.ThinStoragePool),
            ),
        ),
        default=list,
    )

    def _authenticate(self):
        return self.driver_spec.authenticate(self.uuid)

    @property
    def is_cloud(self):
        return isinstance(self.driver_spec, specs.AbstractConnectionSpec)

    def load_driver(self):
        return self.driver_spec.load_driver(self.uuid)

    @cloud_models.connection_guard(lambda self: self.uuid)
    def insert(self, session=None):
        from exordos_core.network import routed

        routed.validate_gateway_options(
            self.network_defaults, self.driver_spec.KIND if self.is_cloud else False
        )
        if self.is_cloud:
            self.driver_spec.validate_config(self.uuid)
            self.driver_state = self._authenticate()
        return super().insert(session=session)

    @cloud_models.connection_guard(lambda self: self.uuid)
    def update(self, session=None, force=False):
        from exordos_core.network import routed

        routed.validate_gateway_options(
            self.network_defaults, self.driver_spec.KIND if self.is_cloud else False
        )
        stored = self.objects.get_one(
            filters={"uuid": dm_filters.EQ(self.uuid)}, session=session
        )
        if (stored.is_cloud or self.is_cloud) and (
            stored.driver_spec.KIND != self.driver_spec.KIND
            or self.project_id != stored.project_id
            or stored.driver_spec.scope() != self.driver_spec.scope()
        ):
            raise ra_storage_exc.ConflictRecords(
                model="MachinePool", msg="cloud scope is immutable"
            )
        if self.is_cloud:
            self.driver_spec.validate_config(self.uuid)
            if (
                self.driver_spec.dump_to_simple_view()
                != stored.driver_spec.dump_to_simple_view()
                and self._authenticate() != stored.driver_state
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="MachinePool",
                    msg="credential belongs to a different provider scope",
                )
            self.driver_state = stored.driver_state
        return super().update(session=session, force=force)

    @cloud_models.connection_guard(lambda self: self.uuid)
    def update_credentials(self, *, auth_type, auth, session=None):
        stored = self.objects.get_one(
            filters={"uuid": dm_filters.EQ(self.uuid)}, session=session
        )
        if stored.driver_spec.KIND != "openstack":
            raise ex_exceptions.ValidateException(
                err="Credential replacement requires an OpenStack hypervisor"
            )
        values = dict(
            stored.driver_spec.dump_to_simple_view(), auth_type=auth_type, auth=auth
        )
        stored.driver_spec = type(stored.driver_spec).restore_from_simple_view(**values)
        stored.update(session=session)
        return stored

    @cloud_models.connection_guard(lambda self: self.uuid)
    def update_driver_settings(self, *, settings, session=None):
        if not isinstance(settings, dict) or (
            settings.keys() - specs.OpenStackHypervisorSpec.SETTINGS
        ):
            raise ex_exceptions.ValidateException(
                err="Only volume_type and key_name can be updated as driver settings"
            )
        stored = self.objects.get_one(
            filters={"uuid": dm_filters.EQ(self.uuid)}, session=session
        )
        if not isinstance(stored.driver_spec, specs.OpenStackHypervisorSpec):
            raise ex_exceptions.ValidateException(err="An OpenStack hypervisor is required")
        values = {**stored.driver_spec.dump_to_simple_view(), **settings}
        stored.driver_spec = type(stored.driver_spec).restore_from_simple_view(**values)
        stored.update(session=session)
        return stored

    @cloud_models.connection_guard(lambda self: self.uuid)
    def delete(self, session=None, **kwargs):
        from exordos_core.cloud import links

        if (
            any(
                str(self.uuid) in [str(ref) for ref in subnet.hypervisors]
                for subnet in Subnet.objects.get_all(session=session)
            )
            or links.CloudLinkEndpoint.objects.get_all(
                filters={"connection": dm_filters.EQ(self.uuid)}, session=session
            )
            or any(
                str(network.driver_spec.get("connection")) == str(self.uuid)
                for network in Network.objects.get_all(session=session)
            )
        ):
            raise ra_storage_exc.ConflictRecords(
                model="MachinePool", msg="hypervisor is used by network resources"
            )
        if self.is_cloud:
            session.execute(
                "SELECT uuid FROM machine_pools WHERE uuid=%s FOR UPDATE",
                (str(self.uuid),),
            )
            occupied = any(
                model.objects.get_all(
                    filters={"pool": dm_filters.EQ(self.uuid)}, session=session
                )
                for model in (Machine, MachineVolume, Volume)
            )
            for model in (ua_models.TargetResource, ua_models.Resource):
                occupied |= any(
                    str(resource.value.get("pool")) == str(self.uuid)
                    for resource in model.objects.get_all(
                        filters={
                            "kind": dm_filters.In(
                                ["pool_machine", "pool_volume", "pool_port"]
                            )
                        },
                        session=session,
                    )
                )
            if occupied:
                raise ra_storage_exc.ConflictRecords(
                    model="MachinePool", msg="cloud workloads have not finished cleanup"
                )
        return super().delete(session=session, **kwargs)


class Volume(
    infra_models.Volume,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "node_volumes"

    uuid = properties.property(
        types.UUID(),
        read_only=True,
        id_property=True,
        default=lambda: sys_uuid.uuid4(),
    )
    status = properties.property(
        types.Enum([s.value for s in ua_pool.VolumeStatus]),
        default=ua_pool.VolumeStatus.NEW.value,
    )
    # Changing a disk's tier/ephemeral policy after creation would mean
    # migrating it to a different storage pool, which isn't implemented -
    # read-only makes that unsupported change fail loudly instead of
    # being silently accepted with no actual effect on where the disk
    # lives.
    tier = properties.property(
        types.Enum([s.value for s in ic.DiskTier]),
        default=ic.DiskTier.WARM.value,
        read_only=True,
    )
    ephemeral = properties.property(types.Boolean(), default=True, read_only=True)

    # Internal field for scheduling purposes
    pool = properties.property(types.AllowNone(types.UUID()), default=None)

    def update_dm(self, values):
        if "size" in values:
            validate_volume_growth(self.size, values["size"])
        super().update_dm(values)


class DiskShrinkNotSupportedError(ra_e.ValidationErrorException):
    message = "Shrinking disks is unsupported"


class InvalidDiskSizeError(ra_e.ValidationErrorException):
    message = "Disk size must be a positive integer"


def validate_volume_growth(old_size, new_size):
    if isinstance(new_size, bool) or not isinstance(new_size, int) or new_size < 1:
        raise InvalidDiskSizeError()
    if new_size < old_size:
        raise DiskShrinkNotSupportedError()


class UnscheduledVolume(models.ModelWithUUID, orm.SQLStorableMixin):
    __tablename__ = "compute_unscheduled_volumes"

    volume = relationships.relationship(
        Volume,
        prefetch=True,
        required=True,
    )


class ImmutableDiskPolicyError(ra_e.ValidationErrorException):
    message = "Changing tier or ephemeral of an existing disk is unsupported"


class InvalidDiskSpecError(ra_e.ValidationErrorException):
    message = "Disk specification must be an object and its disks must be a list"


def validate_disk_policy_update(old_spec, new_spec):
    def disks(spec):
        value = spec.as_simple_view() if hasattr(spec, "as_simple_view") else spec
        if not isinstance(value, abc.Mapping):
            raise InvalidDiskSpecError()
        if value.get("kind") == "root_disk":
            return [{"size": ic.DEF_ROOT_DISK_SIZE, **value}]
        entries = value.get("disks", [])
        if not isinstance(entries, (list, tuple)):
            raise InvalidDiskSpecError()
        return entries

    # The SDK derives volume UUIDs from the root role or the extra disk label.
    def disk_key(index, disk):
        if index == 0:
            return infra_models.DisksSpec.ROOT_LABEL
        label = disk.get("label")
        if not isinstance(label, str) or not label:
            raise InvalidDiskSpecError()
        return label

    previous = {disk_key(i, disk): disk for i, disk in enumerate(disks(old_spec))}
    for index, disk in enumerate(disks(new_spec)):
        if not isinstance(disk, abc.Mapping):
            raise InvalidDiskSizeError()
        old = previous.get(disk_key(index, disk))
        validate_volume_growth(old["size"] if old else 0, disk.get("size"))
        if old and any(
            old.get(field, default) != disk.get(field, default)
            for field, default in (("tier", "WARM"), ("ephemeral", True))
        ):
            raise ImmutableDiskPolicyError()


class ImmutableDiskPolicyMixin:
    def update_dm(self, values):
        if "disk_spec" in values:
            validate_disk_policy_update(self.disk_spec, values["disk_spec"])
        super().update_dm(values)


class NodeSet(
    ImmutableDiskPolicyMixin,
    infra_models.NodeSet,
    ua_models.InstanceWithDerivativesMixin,
    quota_models.QuotaModelMixin,
    models.ModelWithTags,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "compute_sets"
    _allow_foreign_subnet = False

    def __init__(self, _allow_foreign_subnet=False, **kwargs):
        self._allow_foreign_subnet = _allow_foreign_subnet
        super().__init__(**kwargs)

    network_subnet = properties.property(
        types.AllowNone(types.UUID()), default=None, read_only=True
    )

    uuid = properties.property(
        types.UUID(),
        read_only=True,
        id_property=True,
        default=lambda: sys_uuid.uuid4(),
    )

    status = properties.property(
        types.Enum([s.value for s in nc.NodeStatus]),
        default=nc.NodeStatus.NEW.value,
    )

    default_network = properties.property(
        networking_types.DefaultNetworkType(template=True), default=None
    )

    @staticmethod
    def validate_network_input(value):
        if "default_network" in value:
            from exordos_core.network import node_creation

            node_creation.validate_default_network(value["default_network"], template=True)

    def _validate_default_network(self):
        if self.default_network is not None:
            self.validate_network_input({"default_network": self.default_network})
        if self.placement is not None and (
            not isinstance(self.placement, dict)
            or set(self.placement) - {"kind", "scope"}
            or self.placement.get("kind", "soft-anti-affinity")
            not in {p.value for p in nc.PlacementPolicyKind}
            or self.placement.get("scope", "site") not in {"pool", "site"}
        ):
            raise ex_exceptions.ValidateException(
                err="Invalid NodeSet placement policy"
            )

    def insert(self, session=None):
        self._validate_default_network()
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            self._select_network(current)
            return super().insert(session=current)

    def update(self, session=None, force=False):
        self._validate_default_network()
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            stored = NodeSet.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current, locked=True
            )
            if self.default_network != stored.default_network:
                from exordos_core.network import routed

                if Node.objects.get_all(
                    filters={"node_set": dm_filters.EQ(self.uuid)},
                    session=current,
                    limit=1,
                ) and any(
                    routed.requested_network(
                        request,
                        self.project_id,
                        current,
                        allow_foreign=True,
                        allow_missing=True,
                    )
                    is not None
                    for request in (stored.default_network, self.default_network)
                ):
                    raise ra_storage_exc.ConflictRecords(
                        model="NodeSet",
                        msg="recreate replicas before changing their logical network",
                    )
                self._select_network(current)
            else:
                self.properties["network_subnet"].set_value_force(stored.network_subnet)
            return super().update(session=current, force=force)

    def _select_network(self, session):
        from exordos_core.network import defaults as exordos_core_network_defaults
        from exordos_core.network import node_creation
        from exordos_core.network import routed

        routed.require_logical_request(self.default_network, session)

        if (
            routed.requested_network(
                self.default_network,
                self.project_id,
                session,
                allow_foreign=self._allow_foreign_subnet,
            )
            is not None
        ):
            if self.node_type != "VM":
                raise ex_exceptions.ValidateException(
                    err="logical networks require virtual machines"
                )
            self.properties["network_subnet"].set_value_force(None)
            return

        subnet = None
        delegated = (
            "project_id" in (self.default_network or {}) or self._allow_foreign_subnet
        )
        if (
            delegated
            and self.node_type == "VM"
            and (
                self.default_network != {}
                or exordos_core_network_defaults.find_legacy_flat_subnet(self.project_id, session) is not None
            )
        ):
            subnet = node_creation.select_subnet(
                self.default_network,
                self.project_id,
                session,
                allow_foreign=self._allow_foreign_subnet,
            )
        self.properties["network_subnet"].set_value_force(
            subnet.uuid if subnet else None
        )

    def get_agents_private_keys(self):
        enc_keys = ua_models.NodeEncryptionKey.objects.get_all(
            filters={"uuid": dm_filters.In(self.nodes.keys())}
        )

        return {i.uuid: i.private_key for i in enc_keys}

    def delete(self, session=None):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            for node in Node.objects.get_all(
                filters={"node_set": dm_filters.EQ(self.uuid)}, session=current
            ):
                node.delete(session=current)
            return super().delete(session=current)

    def set_active(self):
        self.status = nc.NodeStatus.ACTIVE.value
        self.save()


class Node(
    ImmutableDiskPolicyMixin,
    infra_models.Node,
    quota_models.QuotaModelMixin,
    audit_models.AuditLogSQLStorableMixin,
    orm.SQLStorableWithJSONFieldsMixin,
):
    __tablename__ = "nodes"
    __jsonfields__ = ["default_network"]
    _allow_foreign_subnet = False

    def __init__(self, _allow_foreign_subnet=False, **kwargs):
        self._allow_foreign_subnet = _allow_foreign_subnet
        super().__init__(**kwargs)

    uuid = properties.property(
        types.UUID(),
        read_only=True,
        id_property=True,
        default=lambda: sys_uuid.uuid4(),
    )

    status = properties.property(
        types.Enum([s.value for s in nc.NodeStatus]),
        default=nc.NodeStatus.NEW.value,
    )

    node_set = properties.property(types.AllowNone(types.UUID()), default=None)
    # Changed only by the power actions
    target_power_state = properties.property(
        types.Enum(TARGET_POWER_STATES),
        default=ic.PowerState.ON.value,
    )

    @staticmethod
    def validate_network_input(value):
        if "default_network" in value:
            from exordos_core.network import node_creation

            node_creation.validate_default_network(value["default_network"])

    @property
    def default_network(self):
        request = self.properties.get_value("default_network")
        observed = getattr(self, "_default_network_view", None)
        if observed is not None and observed[0] == request:
            return observed[1]
        return request

    @classmethod
    def project_observations(cls, nodes, session=None):
        from exordos_core.network import views

        return views.project_nodes(nodes, session=session)

    def volumes(self) -> tp.Collection[Volume]:
        """Return the list of volumes for this node."""
        return self.disk_spec.volumes(self)

    @property
    def volume_project_id(self) -> sys_uuid.UUID:
        """Project ID to use for this node's volumes.

        Handle a special case for EM. We cannot put volumes in the same
        project as the node because the volumes are created as children
        of the node and they aren't present in the manifest. So EM
        doesn't know about the volumes.
        """
        return (
            self.project_id
            if self.project_id != cc.EM_PROJECT_ID
            else cc.EM_HIDDEN_PROJECT_ID
        )

    def get_resource_target_fields(self) -> tp.Collection[str]:
        """Return the collection of Node target fields.

        Refer to the Resource model for more details about target fields.
        """
        return frozenset(
            (
                "uuid",
                "name",
                "cores",
                "ram",
                "node_type",
                "project_id",
                "node_set",
                "placement_policies",
                "disk_spec",
                "target_power_state",
            )
        )

    def _validate_default_network(self):
        request = self.properties.get_value("default_network")
        if request is not None:
            self.validate_network_input({"default_network": request})

    def insert(self, session=None):
        self._validate_default_network()
        from exordos_core.network import routed

        if self.node_type != "VM":
            routed.require_logical_request(
                self.properties.get_value("default_network"), session
            )
            from exordos_core.network import routed

            if (
                routed.requested_network(
                    self.properties.get_value("default_network"),
                    self.project_id,
                    session,
                )
                is not None
            ):
                raise ex_exceptions.ValidateException(
                    err="logical networks require a VM node"
                )
            return self._insert_node(session=session)
        from exordos_core.network import contracts
        from exordos_core.network import node_creation

        request = self.properties.get_value("default_network")
        with contracts.atomic_session(self._get_engine(), session) as s:
            project_id = self.project_id
            parent = None
            if self.node_set is not None:
                parent = NodeSet.objects.get_one(
                    filters={"uuid": dm_filters.EQ(self.node_set)}, session=s
                )
                if self.project_id == nc.NODE_SET_PROJECT:
                    project_id = parent.project_id
                if str(parent.project_id) != str(project_id):
                    raise ex_exceptions.ValidateException(
                        err="NodeSet belongs to another project"
                    )
            if parent is None or parent.default_network != request:
                routed.require_logical_request(request, s)
            self._insert_node(session=s)
            node_creation.create_default_port(
                self,
                request,
                project_id,
                s,
                allow_foreign=self._allow_foreign_subnet
                or (parent is not None and parent.default_network == request),
            )

    def update(self, session=None, force=False):
        self.__dict__.pop("_default_network_view", None)
        self._validate_default_network()
        stored = Node.objects.get_one(
            filters={"uuid": dm_filters.EQ(self.uuid)}, session=session
        )
        before = stored.properties.get_value("default_network")
        after = self.properties.get_value("default_network")
        if before != after:
            from exordos_core.network import routed

            routed.require_logical_request(after, session)

            for request in (before, after):
                if (
                    routed.requested_network(
                        request,
                        self.project_id,
                        session,
                        allow_foreign=True,
                        allow_missing=True,
                    )
                    is not None
                ):
                    raise ra_storage_exc.ConflictRecords(
                        model="Node",
                        msg="logical network is immutable; recreate the node to change placement",
                    )
        return super().update(session=session, force=force)

    def _insert_node(self, session=None):
        super().insert(session=session)

        for policy in self.placement_policies:
            allocation = FlatPlacementPolicyAllocation(
                node=self.uuid,
                policy=policy,
            )
            allocation.insert(session=session)

        # Update or create volumes for the node
        volumes = self.disk_spec.volumes(self, project_id=self.volume_project_id)
        for sdk_volume in volumes:
            # Need to convert as they are different types (SDK vs DM)
            view = sdk_volume.dump_to_simple_view()
            volume = Volume.restore_from_simple_view(**view)
            volume.insert(session=session)

        # A key may already exist for this uuid (e.g. it's also
        # registered as a local hypervisor's node, which provisions its
        # own key the same way) - reuse it instead of conflicting.
        ua_models.NodeEncryptionKey.get_or_create(self.uuid, session=session)

    def get_agent_private_key(self):
        # Provision on fetch like the ua issue_key action: a node registered
        # out of band (a hypervisor host joined via the CLI) may have no key yet.
        enc_key = ua_models.NodeEncryptionKey.get_or_create(self.uuid)

        return enc_key.private_key

    def delete(self, session=None):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            for key in ua_models.NodeEncryptionKey.objects.get_all(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current
            ):
                key.delete(session=current)
            for port in Port.objects.get_all(
                filters=dm_filters.OR(
                    {"node": dm_filters.EQ(self.uuid)},
                    {"owner_node": dm_filters.EQ(self.uuid)},
                ),
                session=current,
            ):
                port.delete(session=current, owner_node=self.uuid)
            return super().delete(session=current)

    def set_active(self):
        self.status = nc.NodeStatus.ACTIVE.value
        self.save()


class Machine(
    cm.ModelWithFullAsset, audit_models.AuditLogSQLStorableMixin, models.SimpleViewMixin
):
    __tablename__ = "machines"

    cores = properties.property(
        types.Integer(min_value=0, max_value=4096), required=True
    )
    ram = properties.property(types.Integer(min_value=0), required=True)
    status = properties.property(
        types.Enum([s.value for s in ua_pool.MachineStatus]),
        default=ua_pool.MachineStatus.NEW.value,
    )
    machine_type = properties.property(
        types.Enum([t.value for t in ua_pool.NodeType]),
        default=ua_pool.NodeType.VM.value,
    )
    node = properties.property(types.AllowNone(types.UUID()), default=None)
    pool = properties.property(types.AllowNone(types.UUID()), default=None)
    boot = properties.property(
        types.Enum([b.value for b in ua_pool.BootAlternative]),
        default=ua_pool.BootAlternative.network.value,
    )
    image = properties.property(
        types.AllowNone(types.String(max_length=255)), default=None
    )

    # UUID from the firmware of the machine
    firmware_uuid = properties.property(
        types.AllowNone(types.UUID()),
        default=None,
    )

    # TODO(akremenetsky): Use a custom type for this field
    # It's a `fact` field
    block_devices = properties.property(types.Dict(), default=dict)

    # The target power state comes from the node, the actual one comes
    # from the pool machine
    target_power_state = properties.property(
        types.Enum(TARGET_POWER_STATES),
        default=ua_pool.PowerState.ON.value,
    )
    power_state = properties.property(
        types.Enum([s.value for s in ua_pool.PowerState]),
        default=ua_pool.PowerState.ON.value,
    )

    def set_active(self):
        self.status = ua_pool.MachineStatus.ACTIVE.value
        self.save()


class MachineVolume(
    cm.ModelWithFullAsset,
    audit_models.AuditLogSQLStorableMixin,
    models.SimpleViewMixin,
):
    __tablename__ = "compute_machine_volumes"

    pool = properties.property(types.AllowNone(types.UUID()), default=None)
    machine = properties.property(types.AllowNone(types.UUID()), default=None)
    node_volume = properties.property(types.AllowNone(types.UUID()), default=None)
    size = properties.property(types.Integer(min_value=1, max_value=1000000))
    image = properties.property(
        types.AllowNone(types.String(max_length=255)), default=None
    )
    boot = properties.property(types.Boolean(), default=True)
    label = properties.property(
        types.AllowNone(types.String(max_length=127)), default=None
    )
    # TODO(g.melikov): DON'T USE! Should be dropped.
    device_type = properties.property(types.String(max_length=64), default="")
    tier = properties.property(
        types.Enum([s.value for s in ic.DiskTier]),
        default=ic.DiskTier.WARM.value,
    )
    ephemeral = properties.property(types.Boolean(), default=True)
    # Local libvirt pool name, or stable StoragePool UUID for a cluster disk.
    storage_pool = properties.property(
        types.AllowNone(types.String(max_length=255)), default=None
    )
    # Record the selected backend independently of mutable local pool names.
    storage_backend = properties.property(
        types.Enum(["local", "rawstor"]), default="local"
    )
    # Pinned when a cluster disk is placed: the hypervisor attaches it by
    # these values, so they must not depend on later storage lookups.
    storage_location = properties.property(
        types.AllowNone(types.String(max_length=255)), default=None
    )
    storage_policy = properties.property(types.Dict(), default=dict)
    status = properties.property(
        types.Enum([s.value for s in ua_pool.VolumeStatus]),
        default=ua_pool.VolumeStatus.NEW.value,
    )
    index = properties.property(
        types.Integer(min_value=0, max_value=4096), default=4096
    )

    def set_active(self):
        self.status = ua_pool.VolumeStatus.ACTIVE.value
        self.save()

    # Fields that change what the storage_volumes row mirrors. A new size is
    # not among them: it is published after admission (Volume.sync_disk).
    _STORAGE_FIELDS = (
        "project_id",
        "storage_pool",
        "storage_backend",
        "storage_location",
        "storage_policy",
    )

    def _mirror_storage_volume(self, session, relevant):
        if relevant and (self.storage_backend == "rawstor" or self._left_rawstor):
            # Imported here: the storage models depend on the compute models.
            from exordos_core.storage.dm import models as storage_models

            storage_models.Volume.sync_disk(self, session=session)

    def insert(self, session=None):
        with self._get_engine().session_manager(session=session) as session:
            super().insert(session=session)
            self._left_rawstor = False
            self._mirror_storage_volume(session, True)

    def update(self, session=None, force=False):
        with self._get_engine().session_manager(session=session) as session:
            relevant = force or any(
                self.properties[n].is_dirty() for n in self._STORAGE_FIELDS
            )
            self._left_rawstor = self.properties["storage_backend"].is_dirty()
            super().update(session=session, force=force)
            self._mirror_storage_volume(session, relevant)


class UnscheduledNode(models.ModelWithUUID, orm.SQLStorableMixin):
    __tablename__ = "unscheduled_nodes"

    node = relationships.relationship(
        Node,
        prefetch=True,
        required=True,
    )


class Netboot(models.ModelWithUUID, orm.SQLStorableMixin, models.SimpleViewMixin):
    __tablename__ = "netboots"

    boot = properties.property(
        types.Enum([b.value for b in ua_pool.BootAlternative]),
        default=ua_pool.BootAlternative.network.value,
    )


class Builder(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    orm.SQLStorableMixin,
    models.SimpleViewMixin,
):
    __tablename__ = "n_builders"

    status = properties.property(
        types.Enum([s.value for s in nc.BuilderStatus]),
        default=nc.BuilderStatus.ACTIVE.value,
    )


class MachinePoolReservations(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    orm.SQLStorableMixin,
    models.SimpleViewMixin,
):
    __tablename__ = "n_machine_pool_reservations"

    pool = properties.property(types.UUID())
    machine = properties.property(types.AllowNone(types.UUID()), default=None)
    cores = properties.property(
        types.Integer(min_value=0, max_value=4096),
        required=True,
        default=0,
    )
    ram = properties.property(types.Integer(min_value=0), required=True, default=0)


class Network(
    cm.ModelWithFullAsset,
    audit_models.AuditLogSQLStorableMixin,
    ua_models.ResourceMixin,
):
    __tablename__ = "compute_networks"
    __driver_map__ = {}

    cidr = properties.property(types.AllowNone(types_net.Network()), default=None)
    connectivity = properties.property(types.Dict(), default=dict)
    driver_spec = properties.property(types.Dict(), default=lambda: {})
    driver_state = properties.property(types.Dict(), default=dict)
    is_default = properties.property(types.Boolean(), default=False)
    owner_network = properties.property(types.AllowNone(types.UUID()), default=None)

    def validate_cloud_spec(self, session=None):
        if self.driver_spec.get("driver") == "cloud":
            from exordos_core.cloud import models as cloud_models

            allowed = {"driver", "connection", "external_network"}
            if set(self.driver_spec) - allowed:
                raise ex_exceptions.ValidateException(
                    err="Unknown cloud network option"
                )
            return cloud_models.connection(self.driver_spec["connection"], self.project_id, session)

    @cloud_models.connection_guard(lambda self: self.driver_spec.get("connection"))
    def insert(self, session=None):
        if self.cidr is not None or self.driver_spec.get("driver") == "routed":
            from exordos_core.network import routed

            return routed.save_network(self, session=session)
        provider = self.validate_cloud_spec(session)
        if provider and provider.driver_spec.KIND == "core" and not self.owner_network:
            raise ex_exceptions.ValidateException(
                err="Remote Core requires a logical network with a CIDR. "
                "Select the Core hypervisor on its subnet."
            )
        if not nc.is_overlay(self.driver_spec):
            return super().insert(session=session)
        self.validate_overlay_spec(self.driver_spec)
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as s:
            result = super().insert(session=s)
            self.reconcile_driver_state(session=s, validate_underlay=True)
            return result

    def reconcile_driver_state(self, session=None, validate_underlay=False):
        from exordos_core.network import contracts
        from exordos_core.network.driver import evpn
        from exordos_core.network.driver.evpn import LOG as evpn_log

        with contracts.atomic_session(self._get_engine(), session) as s:
            # Serialize all VNI allocations, including the empty table case.
            s.execute("SELECT pg_advisory_xact_lock(1163415635, 1)")
            stored = Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=s, locked=True
            )
            state = dict(stored.driver_state)
            if "vni" not in state:
                used = {
                    n.driver_state.get("vni")
                    for n in Network.objects.get_all(session=s)
                }
                vni = next(
                    (
                        v
                        for v in range(
                            evpn.CONF.evpn.vni_range_start, evpn.CONF.evpn.vni_range_end + 1
                        )
                        if v not in used
                    ),
                    None,
                )
                if vni is None:
                    raise evpn.EvpnVniExhausted(
                        start=evpn.CONF.evpn.vni_range_start, end=evpn.CONF.evpn.vni_range_end
                    )
                state["vni"] = vni
                state["rt"] = "%d:%d" % (evpn.CONF.evpn.as_number, vni)
            underlay_mtu = evpn.effective_underlay_mtu(session=s)
            max_overlay = min(
                max(nc.OVERLAY_MTU_RANGE[0], underlay_mtu - evpn.VXLAN_OVERHEAD),
                nc.OVERLAY_MTU_RANGE[1],
            )
            requested_mtu = self.driver_spec.get("mtu")
            if requested_mtu is not None:
                if requested_mtu > max_overlay:
                    if validate_underlay:
                        raise ex_exceptions.ValidateException(
                            err="driver_spec.mtu (%d) exceeds cluster underlay "
                            "capacity (%d = %d - %d)"
                            % (
                                requested_mtu,
                                max_overlay,
                                underlay_mtu,
                                evpn.VXLAN_OVERHEAD,
                            )
                        )
                    evpn_log.warning(
                        "Network %s MTU %d exceeds cluster underlay capacity %d",
                        self.uuid,
                        requested_mtu,
                        max_overlay,
                    )
                state["mtu"] = requested_mtu
            else:
                state["mtu"] = max_overlay
            self.driver_state = state
            if stored.driver_state != state:
                stored.driver_state = state
                orm.SQLStorableMixin.update(stored, session=s)

    @staticmethod
    def validate_overlay_spec(spec):
        if set(spec) - {"driver", "mtu"} or spec.get("driver") != nc.OVERLAY_DRIVER:
            raise ex_exceptions.ValidateException(
                err="overlay driver_spec accepts only driver and optional mtu"
            )
        mtu = spec.get("mtu")
        if mtu is not None and (
            not isinstance(mtu, int)
            or isinstance(mtu, bool)
            or not nc.OVERLAY_MTU_RANGE[0] <= mtu <= nc.OVERLAY_MTU_RANGE[1]
        ):
            raise ex_exceptions.ValidateException(
                err="driver_spec.mtu must be null or an integer in %d..%d"
                % nc.OVERLAY_MTU_RANGE
            )

    @cloud_models.connection_guard(lambda self: self.driver_spec.get("connection"))
    def update(self, session=None, force=False):
        if self.cidr is not None or self.driver_spec.get("driver") == "routed":
            from exordos_core.network import routed

            return routed.save_network(self, session=session, update=True)
        self.validate_cloud_spec(session)
        if not nc.is_overlay(self.driver_spec):
            stored = Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=session
            )
            if (
                nc.is_overlay(stored.driver_spec)
                or stored.driver_spec.get("driver") == "routed"
                or stored.project_id != self.project_id
                or (
                    "cloud" in (
                        stored.driver_spec.get("driver"),
                        self.driver_spec.get("driver"),
                    )
                    and stored.driver_spec != self.driver_spec
                )
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Network", msg="driver/project_id are immutable"
                )
            return super().update(session=session, force=force)
        self.validate_overlay_spec(self.driver_spec)
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as s:
            s.execute("SELECT pg_advisory_xact_lock(1163415635, 1)")
            stored = Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=s, locked=True
            )
            if (
                stored.driver_spec.get("driver") != self.driver_spec.get("driver")
                or stored.project_id != self.project_id
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Network", msg="driver/project_id are immutable"
                )
            self.driver_state = stored.driver_state
            result = super().update(session=s, force=force)
            self.reconcile_driver_state(session=s, validate_underlay=True)
            return result

    # The tenancy boundary. `private`: owner-only; `public`: visible to and
    # allocatable by every project (publishing needs `network.network.share`).
    access = properties.property(
        types.Enum(["private", "public"]),
        default="private",
    )

    @locking.network_delete_guard
    def delete(self, session=None, *, _provider_cleaned=False, **kwargs):
        from exordos_core.network import contracts
        from exordos_core.user_api.network.dm import models as catalog

        with contracts.atomic_session(self._get_engine(), session) as s:
            if self.driver_spec.get("driver") == "routed":
                from exordos_core.network import routed

                return routed.delete_network(self, session=s)
            subnets = Subnet.objects.get_all(
                filters={"network": dm_filters.EQ(self.uuid)}, session=s
            )
            if subnets:
                raise ra_storage_exc.ConflictRecords(
                    model="Network", msg="still has subnets; delete them first"
                )
            if catalog.ProxyService.objects.get_all(
                filters={"network": dm_filters.EQ(self.uuid)}, session=s
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Network", msg="still has proxy services"
                )
            for nf in catalog.NetworkFunction.objects.get_all(
                filters={"owner_network": dm_filters.EQ(self.uuid)}, session=s
            ):
                nf.collect_generated(session=s)
            if not _provider_cleaned and self.driver_spec.get("driver") == "cloud":
                self.load_driver().delete_network()
            self.__driver_map__.pop(self.uuid, None)
            return super().delete(session=s, **kwargs)

    def load_driver(self) -> tp.Type["network_base.AbstractNetworkDriver"]:
        # Keyed by network uuid with (spec, state) signature so updates replace
        # the entry instead of leaking stale drivers per spec/state version.
        spec_key = "%s/%s" % (self.driver_spec, self.driver_state)
        cached = self.__driver_map__.get(self.uuid)
        if cached is not None and cached[0] == spec_key:
            driver = cached[1]
            # Rebind: fields outside the key (access) may have changed.
            driver.bind(self)
            return driver

        ep_group = utils.load_group_from_entry_point(nc.EP_NETWORK_DRIVERS)
        for e in ep_group:
            try:
                class_ = e.load()
                driver = class_(self)
                self.__driver_map__[self.uuid] = (spec_key, driver)
                return driver
            except Exception:
                # Just try another driver
                pass

        raise ValueError(f"Driver for spec '{self.driver_spec}' not found")


class Subnet(
    cm.ModelWithFullAsset,
    audit_models.AuditLogSQLStorableMixin,
    orm.SQLStorableWithJSONFieldsMixin,
    # Declarable from a manifest as `$core.network.subnets`; see Network.
    ua_models.ResourceMixin,
):
    __tablename__ = "compute_subnets"
    __jsonfields__ = ["dns_servers", "routers", "hypervisors", "gateway"]

    logical_network = properties.property(types.AllowNone(types.UUID()), default=None)
    hypervisors = properties.property(types.TypedList(types.UUID()), default=list)
    gateway = properties.property(types.Dict(), default=dict)
    status = properties.property(
        types.Enum(["ACTIVE", "IN_PROGRESS", "ERROR", "DELETING"]),
        default="ACTIVE",
    )
    error = properties.property(types.String(), default="")
    network = properties.property(types.UUID())
    cidr = properties.property(
        types_net.Network(),
        required=False,
        read_only=True,
    )
    ip_range = properties.property(
        types.AllowNone(IPRange()),
        default=None,
    )
    dhcp = properties.property(
        types.Boolean(),
        default=True,
    )
    ip_discovery_range = properties.property(
        types.AllowNone(IPRange()),
        default=None,
    )

    dns_servers = properties.property(
        types.AllowNone(types.TypedList(types.String(min_length=1, max_length=128))),
        default=None,
    )
    routers = properties.property(
        types.AllowNone(
            types.TypedList(
                types.SchemeDict(
                    {
                        "to": types_net.Network(),
                        "via": types_net.IPAddress(),
                    }
                )
            )
        ),
        default=None,
    )
    next_server = properties.property(
        types.AllowNone(types.String(max_length=256)), default=None
    )
    # May the scheduler put node ports here? False for address-only subnets
    # such as a floating pool: on libvirt a subnet names the libvirt network
    # a guest plugs into, and a pool has none.
    placeable = properties.property(
        types.Boolean(),
        default=True,
    )
    # May other projects allocate addresses here? The narrow grant an ingress
    # pool needs, instead of publishing the whole network (management range
    # included).
    shared_pool = properties.property(
        types.Boolean(),
        default=False,
    )
    floating_pool = properties.property(types.Boolean(), default=False)
    default_floating_pool = properties.property(types.Boolean(), default=False)

    def insert(self, session=None):
        from exordos_core.network import contracts
        from exordos_core.user_api.network.dm import models as net_models

        with contracts.atomic_session(self._get_engine(), session) as current:
            selected = Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.network)}, session=current
            )
            if selected.cidr is not None:
                from exordos_core.network import routed

                return routed.save_subnet(self, selected, current)
            if self.hypervisors or self.gateway:
                raise ex_exceptions.ValidateException(
                    err="placement requires a logical network"
                )
            if self.cidr is None:
                raise ex_exceptions.ValidateException(
                    err="CIDR is required for a local subnet"
                )
            net_models.validate_reference(
                self.project_id, Network, self.network, "network", session=current
            )
            Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.network)},
                session=current,
                locked=True,
            )
            self._validate_routes()
            self._validate_no_overlapping_pool(session=current)
            return super().insert(session=current)

    def update(self, session=None, force=False):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            selected = Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.network)}, session=current
            )
            stored = Subnet.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current
            )
            if selected.cidr is not None and stored.logical_network is None:
                from exordos_core.network import routed

                return routed.save_subnet(self, selected, current, imported=stored)
            if stored.logical_network is not None:
                from exordos_core.network import routed

                return routed.update_subnet(self, stored, current, force=force)
            selected = Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.network)},
                session=current,
                locked=True,
            )
            stored = Subnet.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current, locked=True
            )
            for field in ("network", "cidr", "ip_range", "project_id"):
                before, after = getattr(stored, field), getattr(self, field)
                if str(getattr(before, "uuid", before)) != str(
                    getattr(after, "uuid", after)
                ):
                    raise ra_storage_exc.ConflictRecords(
                        model="Subnet", msg=f"{field} is immutable"
                    )
            self._validate_cloud_gateway_update(stored, selected, current)
            self._validate_routes()
            self._validate_no_overlapping_pool(session=current)
            return super().update(session=current, force=force)

    def _validate_cloud_gateway_update(self, stored, network, session):
        if (
            self.routers == stored.routers
            or network.driver_spec.get("driver") != "cloud"
        ):
            return
        from exordos_core.cloud import models as cloud_models
        from exordos_core.network import routed
        from exordos_core.network.driver import cloud as driver_cloud

        previous_gateway = driver_cloud.default_gateway(stored.routers)
        if (
            previous_gateway is not None
            and driver_cloud.default_gateway(self.routers) != previous_gateway
            and (
                network.driver_spec.get("external_network")
                or routed.router_id(network, session)
            )
            and cloud_models.connection(
                network.driver_spec["connection"], network.project_id, session
            ).driver_spec.KIND == "openstack"
        ):
            raise ra_storage_exc.ConflictRecords(
                model="Subnet",
                msg="default gateway is immutable with a managed cloud router",
            )

    def _allocatable(self) -> netaddr.IPSet:
        """The CIDR narrowed by `ip_range`, if set."""
        window = netaddr.IPSet([self.cidr])
        if self.ip_range_pair is not None:
            first, last = self.ip_range_pair
            window &= netaddr.IPSet(netaddr.IPRange(first, last))
        return window

    def _validate_no_overlapping_pool(self, session=None) -> None:
        """Two subnets of one network must not hand out the same address.

        Only within one network: different networks are separate VRFs and
        overlap on purpose (every realm overlay reuses the same addressing).
        """
        if self.default_floating_pool and (not self.floating_pool or self.placeable):
            raise ex_exceptions.ValidateException(
                err="default_floating_pool requires an address-only floating_pool"
            )
        if self.cidr is None or self.network is None:
            return
        network_ref = getattr(self.network, "uuid", self.network)
        mine = self._allocatable()
        for other in Subnet.objects.get_all(
            filters={"network": dm_filters.EQ(network_ref)}, session=session
        ):
            if str(other.uuid) == str(self.uuid) or other.cidr is None:
                continue
            clash = mine & other._allocatable()
            if clash:
                raise ex_exceptions.ValidateException(
                    err=(
                        f"subnet {self.cidr} would hand out "
                        f"{next(iter(clash))}, which subnet {other.uuid} "
                        f"({other.cidr}) also hands out; they are on one "
                        "network and so on one segment. Narrow one of them "
                        "with ip_range"
                    )
                )

    def _validate_routes(self) -> None:
        """A gateway is an address of the subnet, and there is one of it.

        Overlay subnets only (flat input is left alone). The guest's DHCP and
        the hypervisor's egress namespace both take the default `via`
        literally, with the subnet's prefix, so an off-subnet or second
        default gateway breaks egress silently.
        """
        if self.cidr is None:
            return
        network = Network.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(self.network)}
        )
        if network is None:
            return
        if not nc.is_overlay(network.driver_spec):
            return
        if self.cidr.version != 4:
            raise ex_exceptions.ValidateException(
                err="ovs_evpn subnets require an IPv4 CIDR"
            )
        defaults = 0
        for route in subnet_utils.effective_routers(self):
            if not isinstance(route, dict):
                continue
            destination = route.get("to")
            if (
                str(destination) != "default"
                and netaddr.IPNetwork(str(destination)).version != 4
            ):
                raise ex_exceptions.ValidateException(
                    err="ovs_evpn requires IPv4 routes"
                )
            if str(destination) in ("0.0.0.0/0", "default"):
                defaults += 1
            via = route.get("via")
            if via is None:
                continue
            try:
                nexthop = netaddr.IPAddress(str(via))
            except (netaddr.AddrFormatError, ValueError):
                raise ex_exceptions.ValidateException(
                    err=f"route via {via!r} is not an address"
                )
            if nexthop not in self.cidr:
                raise ex_exceptions.ValidateException(
                    err=(
                        f"route via {nexthop} is not an address of "
                        f"{self.cidr}: a next hop is reached on the subnet it "
                        "is handed out on, so one outside it is a gateway "
                        "nothing can answer for"
                    )
                )
        if defaults > 1:
            raise ex_exceptions.ValidateException(
                err=(
                    "a subnet has one default route: its guests are handed "
                    "one gateway and their host builds one way out"
                )
            )

    @locking.network_delete_guard
    def delete(self, session=None, *, _retire_routed=False, **kwargs):
        from exordos_core.network import contracts
        from exordos_core.user_api.network.dm import models as net_models

        with contracts.atomic_session(self._get_engine(), session) as s:
            if self.logical_network is not None and not _retire_routed:
                from exordos_core.network import routed

                return routed.delete_subnet(self, s)
            from exordos_core.cloud import links

            if links.endpoints_for_subnet(self.uuid, session=s):
                raise ra_storage_exc.ConflictRecords(
                    model="Subnet", msg="still has cloud network links"
                )
            # Same as Network: name what is in the way.
            ports = Port.objects.get_all(
                filters={"subnet": dm_filters.EQ(self.uuid)}, session=s
            )
            if ports:
                raise ra_storage_exc.ConflictRecords(
                    model="Subnet",
                    msg=f"still has {len(ports)} port(s); delete them first",
                )
            if NodeSet.objects.get_all(
                filters={"network_subnet": dm_filters.EQ(self.uuid)}, session=s
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Subnet", msg="still selected by a node set; delete it first"
                )
            # A reserved address is somebody's, maybe a port's floating one.
            addresses = net_models.Address.objects.get_all(
                filters={"subnet": dm_filters.EQ(self.uuid)}, session=s
            )
            if addresses:
                raise ra_storage_exc.ConflictRecords(
                    model="Subnet",
                    msg=f"still has {len(addresses)} reserved address(es); "
                    "release them first",
                )
            network = None
            # Tell the driver before the row goes: cascaded port rows leave
            # resources on the hypervisor that nothing could find afterwards.
            try:
                network = Network.objects.get_one(
                    filters={"uuid": dm_filters.EQ(self.network)}
                )
                if not _retire_routed or network.driver_spec.get("driver") != "cloud":
                    network.load_driver().delete_subnet(self)
            except Exception:
                LOG.exception("Could not retire subnet %s on the data plane", self.uuid)
                if network is not None and network.driver_spec.get("driver") == "cloud":
                    raise
            # After the driver, which collects the functions' slices by them.
            for nf in net_models.NetworkFunction.objects.get_all(
                filters={"owner_subnet": dm_filters.EQ(self.uuid)}, session=s
            ):
                nf.collect_generated(session=s)
            return super().delete(session=s, **kwargs)

    def port(
        self,
        target_ipv4: tp.Optional[netaddr.IPAddress] = None,
        ipv4: tp.Optional[netaddr.IPAddress] = None,
        target_mask: tp.Optional[netaddr.IPAddress] = None,
        mask: tp.Optional[netaddr.IPAddress] = None,
        mac: tp.Optional[str] = None,
        node_uuid: tp.Optional[sys_uuid.UUID] = None,
        machine_uuid: tp.Optional[sys_uuid.UUID] = None,
        project_id: tp.Optional[str] = None,
    ) -> "Port":
        port = Port(
            subnet=self.uuid,
            target_ipv4=target_ipv4,
            target_mask=target_mask,
            node=node_uuid,
            machine=machine_uuid,
            mac=mac,
            ipv4=ipv4,
            mask=mask,
            project_id=project_id or self.project_id,
        )
        return port

    @property
    def ip_range_pair(
        self,
    ) -> tp.Optional[tp.Tuple[netaddr.IPAddress, netaddr.IPAddress]]:
        if self.ip_range is None:
            return None

        return (
            netaddr.IPAddress(self.ip_range.first),
            netaddr.IPAddress(self.ip_range.last),
        )

    @property
    def ip_discovery_range_pair(
        self,
    ) -> tp.Optional[tp.Tuple[netaddr.IPAddress, netaddr.IPAddress]]:
        if self.ip_discovery_range is None:
            return None

        return (
            netaddr.IPAddress(self.ip_discovery_range.first),
            netaddr.IPAddress(self.ip_discovery_range.last),
        )


class Port(
    cm.CustomPropertiesMixin,
    cm.ModelWithFullAsset,
    audit_models.AuditLogSQLStorableMixin,
    ua_models.ResourceMixin,
):
    __tablename__ = "compute_ports"
    _allow_foreign_subnet = False

    network = None
    security_groups = ()

    __custom_properties__ = {
        "security_groups": types.TypedList(types.UUID()),
        "network": types.AllowNone(types.UUID()),
    }

    def __init__(
        self, network=None, security_groups=(), _allow_foreign_subnet=False, **kwargs
    ):
        super().__init__(**kwargs)
        self._allow_foreign_subnet = _allow_foreign_subnet
        self._check_custom_property_value("network", network)
        self._network_selector = network
        self.network = network
        self.security_groups = list(security_groups)

    @staticmethod
    def validate_input(value, stored=None):
        from exordos_core.network import contracts

        contracts.validate_port_input(value, stored)

    @classmethod
    def project_observations(cls, ports, session=None):
        from exordos_core.network import views

        return views.project_ports(ports, session=session)

    subnet = properties.property(types.UUID())

    node = properties.property(types.AllowNone(types.UUID()), default=None)
    machine = properties.property(types.AllowNone(types.UUID()), default=None)

    interface = properties.property(
        types.AllowNone(types.String(min_length=1, max_length=32)),
        default=None,
    )
    target_ipv4 = properties.property(
        types.AllowNone(types_net.IPAddress()),
        default=None,
    )
    target_mac = properties.property(types.AllowNone(types.Mac()), default=None)
    dhcp = properties.property(types.AllowNone(types.Boolean()), default=None)
    dns = properties.property(types.AllowNone(types.Boolean()), default=None)
    target_mask = properties.property(
        types.AllowNone(types_net.IPAddress()),
        default=None,
    )
    ipv4 = properties.property(types.AllowNone(types_net.IPAddress()), default=None)
    mask = properties.property(
        types.AllowNone(types_net.IPAddress()),
        default=None,
    )
    mac = properties.property(types.AllowNone(types.Mac()), default=None)
    status = properties.property(
        types.Enum([s.value for s in ua_pool.PortStatus]),
        default=ua_pool.PortStatus.NEW.value,
    )
    source = properties.property(
        types.AllowNone(types.String(max_length=128)),
        default=None,
    )
    # ``port_security`` is the anti-spoof toggle. The single-address columns
    # above stay as the primary-address compat projection.
    port_security = properties.property(types.Boolean(), default=True)
    enforce_security_group = properties.property(types.Boolean(), default=False)
    # Device order; 0 is the primary interface. Unique per node.
    index = properties.property(
        types.AllowNone(types.Integer(min_value=0)),
        default=None,
    )
    owner_node = properties.property(types.AllowNone(types.UUID()), default=None)

    def _validate_references(self) -> None:
        from exordos_core.network import contracts

        contracts.validate_mac(self.mac)
        contracts.validate_mac(self.target_mac)
        cloud = False
        if self.enforce_security_group:
            subnet = Subnet.objects.get_one(
                filters={
                    "uuid": dm_filters.EQ(getattr(self.subnet, "uuid", self.subnet))
                }
            )
            network = Network.objects.get_one(
                filters={
                    "uuid": dm_filters.EQ(
                        getattr(subnet.network, "uuid", subnet.network)
                    )
                }
            )
            cloud = network.driver_spec.get("driver") == "cloud"
        if self.enforce_security_group and not (self.is_overlay() or cloud):
            raise ex_exceptions.ValidateException(
                err="enforce_security_group requires an overlay or cloud network"
            )
        subnet = Subnet.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(getattr(self.subnet, "uuid", self.subnet))}
        )
        self._validate_node_ownership()
        if subnet is not None:
            self._validate_ipv4(subnet)
        self.validate_security_group_policy()

    def validate_security_group_policy(self, *, binding=False, session=None):
        if self.port_security:
            return
        from exordos_core.cloud import models as cloud_models
        from exordos_core.user_api.network.dm import models as catalog

        if not (binding or self.enforce_security_group or self.security_groups):
            if not catalog.PortSecurityGroup.objects.get_all(
                filters={"port": dm_filters.EQ(self.uuid)}, session=session
            ):
                return
        subnet = Subnet.objects.get_one(
            filters={"uuid": dm_filters.EQ(self.subnet)}, session=session
        )
        network = Network.objects.get_one(
            filters={"uuid": dm_filters.EQ(subnet.network)}, session=session
        )
        if (
            network.driver_spec.get("driver") == "cloud"
            and cloud_models.connection(network.driver_spec["connection"], session=session)
            .driver_spec.KIND == "openstack"
        ):
            raise ex_exceptions.ValidateException(
                err="OpenStack security groups require port_security=true"
            )

    def _validate_node_ownership(self) -> None:
        node_ref = getattr(self.node, "uuid", self.node)
        if self.owner_node is not None and self.owner_node != node_ref:
            raise ra_storage_exc.ConflictRecords(
                model="Port", msg="a node-owned port cannot move to another node"
            )
        if self.node is None:
            return
        node = self.node
        if not hasattr(node, "project_id"):
            node = Node.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(node_ref)}
            )
        if node is None:
            raise ex_exceptions.ValidateException(err=f"node {node_ref} does not exist")
        project_id = node.project_id
        if self.owner_node == node_ref:
            if node.node_type == "HW":
                return
            if node.node_set is not None and project_id == nc.NODE_SET_PROJECT:
                project_id = NodeSet.objects.get_one(
                    filters={"uuid": dm_filters.EQ(node.node_set)}
                ).project_id
        if str(project_id) != str(self.project_id):
            raise ex_exceptions.ValidateException(
                err=(
                    f"node {node_ref} belongs to another project; "
                    "a port is its node's leg and carries its project"
                )
            )

    def is_overlay(self) -> bool:
        """Does this port belong to an overlay network?

        Relations may be objects or uuids; only a bare uuid costs a query.
        """
        subnet = self.subnet
        if isinstance(subnet, (sys_uuid.UUID, str)):
            subnet = Subnet.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(subnet)}
            )
        network = getattr(subnet, "network", None)
        if isinstance(network, (sys_uuid.UUID, str)):
            network = Network.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(network)}
            )
        return nc.is_overlay(getattr(network, "driver_spec", None))

    def _validate_subnet_access(self, subnet) -> None:
        # No port into another project's private subnet unless its network
        # is published (as for Address). On a flat subnet the platform's own
        # legs (generated) sit in the subnet owner's network by design; a
        # hand-made one would hand ISC dhcpd an address of the caller's.
        if subnet is None:
            return
        if self._allow_foreign_subnet:
            return
        if self.node is None:
            return
        if str(subnet.project_id) == str(self.project_id):
            return
        network_ref = getattr(subnet.network, "uuid", subnet.network)
        network = Network.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(network_ref)}
        )
        if network is None:
            return
        if network.access == "public" or subnet.shared_pool is True:
            return
        if not nc.is_overlay(network.driver_spec):
            if self.owner_node is not None:
                return
        raise ex_exceptions.ValidateException(
            err=f"subnet {self.subnet} belongs to another project's private network"
        )

    def _validate_ipv4(self, subnet) -> None:
        """A port's address is one of its subnet's, and nobody else's there."""
        if self.ipv4 is None or subnet.cidr is None:
            return
        if netaddr.IPAddress(str(self.ipv4)) not in subnet.cidr:
            raise ex_exceptions.ValidateException(
                err=f"ipv4 {self.ipv4} is not in {subnet.cidr}, the port's subnet"
            )
        taken = Port.objects.get_all(
            filters={
                "uuid": dm_filters.NE(self.uuid),
                "subnet": dm_filters.EQ(subnet.uuid),
                "ipv4": dm_filters.EQ(self.ipv4),
            },
            limit=1,
        )
        for other in taken:
            raise ex_exceptions.ValidateException(
                err=f"ipv4 {self.ipv4} is already port {other.uuid}'s"
            )

    def _assign_index(self, session):
        if self.index is not None and (
            not isinstance(self.index, int)
            or isinstance(self.index, bool)
            or self.index < 0
        ):
            raise ex_exceptions.ValidateException(
                err="index must be a non-negative integer"
            )
        if self.node is None:
            self.index = None
            return
        node_ref = getattr(self.node, "uuid", self.node)
        Node.objects.get_one(
            filters={"uuid": dm_filters.EQ(node_ref)}, session=session, locked=True
        )
        others = Port.objects.get_all(
            filters={"node": dm_filters.EQ(node_ref), "uuid": dm_filters.NE(self.uuid)},
            session=session,
        )
        taken = {p.index for p in others}
        if self.index is None:
            self.index = next(i for i in range(len(taken) + 1) if i not in taken)
        elif self.index in taken:
            raise ra_storage_exc.ConflictRecords(
                model="Port", msg=f"index {self.index} is occupied"
            )

    def insert(self, session=None):
        from exordos_core.network import contracts
        from exordos_core.user_api.network.dm import models as catalog

        with contracts.atomic_session(self._get_engine(), session) as s:
            legacy = None
            if self.subnet is None and self._network_selector is None:
                from exordos_core.network import (
                    defaults as exordos_core_network_defaults,
                )

                legacy = exordos_core_network_defaults.find_legacy_flat_subnet(self.project_id, s)
                self.subnet = (legacy or exordos_core_network_defaults.ensure_default_subnet(self.project_id, s)).uuid
            # Node-created ports already carry validated placement/address.
            if self.subnet is None or (self.owner_node is None and legacy is None):
                subnet = contracts.resolve_subnet(
                    self.project_id,
                    self.subnet,
                    getattr(self, "_network_selector", None),
                    self.target_ipv4,
                    session=s,
                    allow_foreign=self._allow_foreign_subnet,
                )
                self.subnet = subnet.uuid
            else:
                subnet = Subnet.objects.get_one(
                    filters={
                        "uuid": dm_filters.EQ(getattr(self.subnet, "uuid", self.subnet))
                    },
                    session=s,
                )
            # The network lock serializes MAC assignment across all its subnets.
            network_ref = getattr(subnet.network, "uuid", subnet.network)
            network = Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(network_ref)}, session=s, locked=True
            )
            if (
                self.source is None
                and network.driver_spec.get("driver") == "flat_bridge"
            ):
                self.source = subnet.name
            self._validate_references()
            if legacy is None:
                self._validate_subnet_access(subnet)
            self._assign_index(s)
            Subnet.objects.get_one(
                filters={"uuid": dm_filters.EQ(subnet.uuid)}, session=s, locked=True
            )
            cloud = network.driver_spec.get("driver") == "cloud"
            if self.ipv4 is None and (not cloud or self.target_ipv4 is not None):
                allocator = catalog.Address(
                    project_id=self.project_id,
                    subnet=subnet.uuid,
                    address=str(self.target_ipv4) if self.target_ipv4 else None,
                )
                if self.target_ipv4 is not None:
                    allocator._validate_address_value(subnet)
                    allocator._validate_address_free(subnet, session=s)
                    self.ipv4 = self.target_ipv4
                else:
                    self.ipv4 = netaddr.IPAddress(
                        allocator._allocate_free_address(subnet, session=s)
                    )
            self.mask = subnet.cidr.netmask
            network_subnets = Subnet.objects.get_all(
                filters={"network": dm_filters.EQ(network_ref)}, session=s
            )
            used_macs = {
                p.mac.lower()
                for p in Port.objects.get_all(
                    filters={
                        "subnet": dm_filters.In([item.uuid for item in network_subnets])
                    },
                    session=s,
                )
                if p.mac
            }
            requested_mac = self.mac or self.target_mac
            if self.node is not None:
                used_macs.update(
                    p.mac.lower()
                    for p in Port.objects.get_all(
                        filters={
                            "node": dm_filters.EQ(getattr(self.node, "uuid", self.node))
                        },
                        session=s,
                    )
                    if p.mac
                )
            if requested_mac:
                self.mac = requested_mac.lower()
                if self.mac in used_macs:
                    raise ra_storage_exc.ConflictRecords(
                        model="Port", msg="MAC is already allocated in this network"
                    )
            elif not cloud:
                self.mac = self.generate_mac()
                while self.mac in used_macs:
                    self.mac = self.generate_mac()
            result = super().insert(session=s)
            return result

    def update(self, session=None, force=False):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as s:
            stored = Port.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=s, locked=True
            )
            if self.ipv4 is not None and stored.ipv4 != self.ipv4:
                from exordos_core.user_api.network.dm import models as catalog

                Subnet.objects.get_one(
                    filters={"uuid": dm_filters.EQ(stored.subnet)},
                    session=s,
                    locked=True,
                )
                if catalog.Address.objects.get_all(
                    filters={
                        "subnet": dm_filters.EQ(stored.subnet),
                        "address": dm_filters.EQ(str(self.ipv4)),
                    },
                    session=s,
                ):
                    raise ra_storage_exc.ConflictRecords(
                        model="Port", msg="address is already reserved"
                    )
            old_node = getattr(stored.node, "uuid", stored.node)
            new_node = getattr(self.node, "uuid", self.node)
            for field in (
                "subnet",
                "target_ipv4",
                "target_mac",
                "project_id",
            ):
                if getattr(
                    getattr(stored, field), "uuid", getattr(stored, field)
                ) != getattr(getattr(self, field), "uuid", getattr(self, field)):
                    raise ra_storage_exc.ConflictRecords(
                        model="Port", msg=f"{field} is immutable"
                    )
            selector = getattr(self, "_network_selector", None)
            if selector is not None:
                subnet = Subnet.objects.get_one(
                    filters={"uuid": dm_filters.EQ(stored.subnet)}, session=s
                )
                if str(selector) != str(
                    getattr(subnet.network, "uuid", subnet.network)
                ):
                    raise ra_storage_exc.ConflictRecords(
                        model="Port", msg="network is immutable"
                    )
            if (
                old_node is not None
                and new_node is not None
                and str(old_node) != str(new_node)
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Port", msg="detach before moving to another node"
                )
            if (
                old_node is not None
                and old_node == new_node
                and self.index != stored.index
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Port", msg="attached index is immutable"
                )
            self._assign_index(s)
            if new_node is not None and self.mac:
                peers = Port.objects.get_all(
                    filters={
                        "node": dm_filters.EQ(new_node),
                        "uuid": dm_filters.NE(self.uuid),
                    },
                    session=s,
                )
                if any(
                    peer.mac and peer.mac.lower() == self.mac.lower() for peer in peers
                ):
                    raise ra_storage_exc.ConflictRecords(
                        model="Port", msg="MAC is already attached to this node"
                    )
            if new_node is None:
                self.machine = None
                if old_node is not None:
                    self.owner_node = None
            self._validate_references()
            result = super().update(session=s, force=force)
            return result

    def delete(self, session=None, *, owner_node=None):
        from exordos_core.network import contracts
        from exordos_core.user_api.network.dm import models as catalog

        with contracts.atomic_session(self._get_engine(), session) as current:
            stored = Port.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current, locked=True
            )
            if owner_node is not None and stored.owner_node != owner_node:
                if getattr(stored.node, "uuid", stored.node) == owner_node:
                    stored.node = None
                    stored.machine = None
                    stored.update(session=current)
                return
            cascade = owner_node is not None
            bindings = [
                link
                for model in (catalog.PortSecurityGroup,)
                for link in model.objects.get_all(
                    filters={"port": dm_filters.EQ(self.uuid)}, session=current
                )
            ]
            addresses = catalog.Address.objects.get_all(
                filters=dm_filters.OR(
                    {"port": dm_filters.EQ(self.uuid)},
                    {"association": dm_filters.EQ(self.uuid)},
                    {"owner_port": dm_filters.EQ(self.uuid)},
                ),
                session=current,
            )
            if not cascade and (
                bindings or any(a.owner_port != self.uuid for a in addresses)
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Port", msg="still has group bindings or floating addresses"
                )
            for link in bindings:
                link.delete(session=current)
            for address in addresses:
                if address.owner_port == self.uuid:
                    address.delete(session=current, owner_port=self.uuid)
                retained = catalog.Address.objects.get_one_or_none(
                    filters={"uuid": dm_filters.EQ(address.uuid)}, session=current
                )
                if retained is not None and retained.port == self.uuid:
                    if not cascade:
                        raise ra_storage_exc.ConflictRecords(
                            model="Port", msg="still has a floating address"
                        )
                    retained.port = None
                    retained.update(session=current)
            if stored.node is not None:
                stored.node = None
                stored.machine = None
                stored.update(session=current)
            return super().delete(session=current)

    def set_active(self):
        self.status = ua_pool.PortStatus.ACTIVE.value
        self.save()

    @staticmethod
    def generate_mac(virtual_machine: bool = True) -> str:
        octets = tuple(random.randint(0, 255) for _ in range(5))

        if virtual_machine:
            return "52:54:00:%02x:%02x:%02x" % octets[2:]

        return "a9:%02x:%02x:%02x:%02x:%02x" % octets


class HWNodeWithoutPorts(models.ModelWithUUID, orm.SQLStorableMixin):
    __tablename__ = "compute_hw_nodes_without_ports"

    machine = properties.property(types.UUID())
    node = properties.property(types.UUID())
    iface = properties.property(types.UUID())

    @classmethod
    def get_nodes(cls):
        return cls.objects.get_all()


class Interface(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    models.SimpleViewMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "compute_net_interfaces"

    machine = properties.property(types.UUID())
    mac = properties.property(types.Mac(), required=True)
    ipv4 = properties.property(types.AllowNone(types_net.IPAddress()), default=None)
    mask = properties.property(
        types.AllowNone(types_net.IPAddress()),
        default=None,
    )
    mtu = properties.property(types.Integer(min_value=1, max_value=65536), default=1500)

    @classmethod
    def from_system(cls) -> tp.List["Interface"]:
        ifaces = []
        system_uuid = system.system_uuid()
        for iface in system.get_ifaces():
            # TODO(akremenetsky): Support multiple IPv4 addresses for
            # an interface
            uuid = sys_uuid.uuid5(system_uuid, iface["mac"])
            ipv4 = next(iter(iface["ipv4_addresses"]), None)
            mask = next(iter(iface["masks"]), None)
            ifaces.append(
                cls(
                    uuid=uuid,
                    name=iface["name"],
                    mac=iface["mac"],
                    ipv4=ipv4,
                    mask=mask,
                    mtu=iface["mtu"],
                )
            )

        return ifaces


# Placement


class PlacementDomain(
    models.SimpleViewMixin,
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "compute_placement_domains"


class PlacementZone(
    models.SimpleViewMixin,
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "compute_placement_zones"

    domain = relationships.relationship(
        PlacementDomain,
        prefetch=True,
        required=True,
    )


class PlacementPolicy(
    models.SimpleViewMixin,
    cm.ModelWithFullAsset,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "compute_placement_policies"

    domain = relationships.relationship(
        PlacementDomain,
        prefetch=True,
    )
    zone = relationships.relationship(
        PlacementZone,
        prefetch=True,
    )
    kind = properties.property(
        types.Enum([p.value for p in nc.PlacementPolicyKind]),
        required=True,
        default=nc.PlacementPolicyKind.SOFT_ANTI_AFFINITY.value,
    )
    scope = properties.property(types.Enum(["pool", "site"]), default="pool")


class FlatPlacementPolicyAllocation(
    models.ModelWithUUID,
    models.SimpleViewMixin,
    orm.SQLStorableMixin,
):
    __tablename__ = "compute_placement_policy_allocations"

    node = properties.property(
        types.UUID(),
        required=True,
    )
    policy = properties.property(
        types.UUID(),
        required=True,
    )


class PlacementPolicyAllocation(FlatPlacementPolicyAllocation):
    node = relationships.relationship(
        Node,
        prefetch=True,
        required=True,
    )
    policy = relationships.relationship(
        PlacementPolicy,
        prefetch=True,
        required=True,
    )
