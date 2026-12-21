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

from gcl_iam.api import controllers as iam_controllers
from oslo_config import cfg
from restalchemy.api import constants
from restalchemy.api import controllers as ra_controllers
from restalchemy.api import field_permissions as field_p
from restalchemy.api import resources
from restalchemy.dm import filters as dm_filters

from exordos_core.common import constants as core_constants
from exordos_core.common.api import controllers
from exordos_core.compute import constants as nc
from exordos_core.compute.dm import models as compute_models
from exordos_core.user_api.network.dm import address as address_dm
from exordos_core.user_api.network.dm import models
from exordos_core.user_api.network.dm import network_function as nf_dm
from exordos_core.user_api.network.dm import proxy as proxy_dm
from exordos_core.user_api.network.dm import security_group as sg_dm

CONF = cfg.CONF


class PlacementResource(resources.ResourceByModelWithCustomProps):
    def generate_schema_object(self, method, openapi_version):
        schema = super().generate_schema_object(method, openapi_version)
        if "network" in schema["properties"]:
            schema["properties"]["network"].pop("readOnly", None)
        if method == constants.CREATE:
            schema["oneOf"] = [
                {"required": ["subnet"], "not": {"required": ["network"]}},
                {"required": ["network"], "not": {"required": ["subnet"]}},
            ]
            if issubclass(self.get_model(), compute_models.Port):
                schema["oneOf"].append(
                    {
                        "not": {
                            "anyOf": [
                                {"required": ["subnet"]},
                                {"required": ["network"]},
                            ]
                        }
                    }
                )
            if self.get_model() is address_dm.Address:
                schema.setdefault("required", []).append("kind")
        return schema


class NetworkController(ra_controllers.RoutesListController):
    __TARGET_PATH__ = "/v1/network/"


def _own_or(project_id, filters, others=None):
    """The caller's own rows, or those matching ``others``, within ``filters``."""
    scope = dm_filters.AND({"project_id": dm_filters.EQ(project_id)})
    if others:
        scope = dm_filters.OR(scope, dm_filters.AND(others))
    return dm_filters.AND(filters, scope) if filters else scope


def _stored_for_write(controller, uuid, action):
    scope = {}
    controller._enforce_and_override_project_id_in_kwargs(action, scope)
    return ra_controllers.BaseResourceController.get(controller, uuid, **scope)


class _VisibleScopeMixin:
    """A listing wider than the caller's project, as `_visible_scope` says."""

    def filter(self, filters, order_by=None):
        self._enforce("read")
        if self._ctx_project_id is not None:
            return super(iam_controllers.PolicyBasedController, self).filter(
                self._visible_scope(filters), order_by=order_by
            )
        return super().filter(filters, order_by=order_by)


def _gate_existing_proxies(controller, network, *, subnet=None, changes=None):
    from exordos_core.network import permissions

    compute_models.Network.objects.get_one(
        filters={"uuid": dm_filters.EQ(network)}, locked=True
    )
    if subnet is not None:
        # A concurrent update can change the other flag before we lock.
        stored = _stored_for_write(controller, subnet, "update")
        if not (
            changes.get("shared_pool", stored.shared_pool)
            and changes.get("placeable", stored.placeable)
        ):
            return
    if proxy_dm.ProxyService.objects.get_all(
        filters={"network": dm_filters.EQ(network)}, limit=1
    ):
        permissions.enforce_network(controller, "proxy_service", "custom_destination")


class NetworkCRUDController(
    controllers.StoredFieldsQueryMixin,
    _VisibleScopeMixin,
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    """CRUD for networks over the ``compute.Network`` model.

    For ``ovs_evpn`` the driver allocates ``vni``/``rt``/``mtu``.
    """

    __policy_service_name__ = "network"
    __policy_name__ = "network"

    __resource__ = resources.ResourceByRAModel(
        compute_models.Network,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                # A VNI named here could be another network's overlay.
                "driver_state": {constants.ALL: field_p.Permissions.RO},
                "is_default": {constants.ALL: field_p.Permissions.RO},
            },
        ),
    )

    def create(self, **kwargs):
        # `flat_bridge` is operator-only: its spec names a host file.
        kwargs.setdefault("driver_spec", {"driver": "ovs_evpn"})
        compute_models.Network.validate_overlay_spec(kwargs["driver_spec"] or {})
        # Publishing exposes the network to every project. Manifests bypass
        # this gate; they are operator-authored.
        if kwargs.get("access") == "public":
            self._enforce("share")
        return super().create(**kwargs)

    def update(self, uuid, **kwargs):
        if "driver_spec" in kwargs:
            compute_models.Network.validate_overlay_spec(kwargs["driver_spec"] or {})
        if kwargs.get("access") == "public":
            self._enforce("share")
            from exordos_core.network import contracts

            with contracts.atomic_session(self.model._get_engine()) as session:
                session.execute("SELECT pg_advisory_xact_lock(1163415635, 1)")
                _gate_existing_proxies(self, uuid)
                return super().update(uuid, **kwargs)
        return super().update(uuid, **kwargs)

    def get(self, uuid, **kwargs):
        self._enforce("read")
        filters = {"uuid": dm_filters.EQ(uuid)}
        if self._ctx_project_id is not None:
            filters = self._visible_scope(filters)
        return self.model.objects.get_one(filters=filters)

    def _visible_scope(self, filters):
        """Own networks plus every ``access=public`` one."""
        return _own_or(
            self._ctx_project_id, filters, {"access": dm_filters.EQ("public")}
        )


class SubnetController(
    _VisibleScopeMixin,
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    """CRUD for subnets over the ``compute.Subnet`` model."""

    __policy_service_name__ = "network"
    __policy_name__ = "subnet"

    __resource__ = resources.ResourceByRAModel(
        compute_models.Subnet,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                # Ownership is checked on create only.
                "network": {constants.ALL: field_p.Permissions.RW},
            },
        ),
    )

    def create(self, **kwargs):
        from exordos_core.network import contracts

        with contracts.atomic_session(self.model._get_engine()):
            if kwargs.get("shared_pool") and kwargs.get("placeable", True):
                _gate_existing_proxies(self, kwargs["network"])
            if kwargs.get("floating_pool") or kwargs.get("default_floating_pool"):
                self._enforce("floating_pool")
            return super().create(**kwargs)

    def update(self, uuid, **kwargs):
        from exordos_core.network import contracts

        with contracts.atomic_session(self.model._get_engine()):
            if kwargs.get("shared_pool") or kwargs.get("placeable"):
                stored = _stored_for_write(self, uuid, "update")
                _gate_existing_proxies(
                    self, stored.network, subnet=uuid, changes=kwargs
                )
            if "floating_pool" in kwargs or "default_floating_pool" in kwargs:
                self._enforce("floating_pool")
            return super().update(uuid, **kwargs)

    def get(self, uuid, **kwargs):
        self._enforce("read")
        filters = {"uuid": dm_filters.EQ(uuid)}
        if self._ctx_project_id is not None:
            filters = self._visible_scope(filters)
        return self.model.objects.get_one(filters=filters)

    def _visible_scope(self, filters):
        """Own subnets plus those of public networks, to allocate from."""
        public_nets = [
            n.uuid
            for n in compute_models.Network.objects.get_all(
                filters={"access": dm_filters.EQ("public")}
            )
        ]
        return _own_or(
            self._ctx_project_id,
            filters,
            {"network": dm_filters.In(public_nets)} if public_nets else None,
        )


class LBController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "network"
    __policy_name__ = "lb"

    __resource__ = resources.ResourceByRAModel(
        models.LB,
        process_filters=True,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "ipsv4": {constants.ALL: field_p.Permissions.RO},
            },
        ),
    )


class VhostController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __pr_name__ = "parent"
    __policy_service_name__ = "network"
    __policy_name__ = "lb_vhost"

    __resource__ = resources.ResourceByRAModel(
        models.Vhost,
        process_filters=True,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "parent": {constants.ALL: field_p.Permissions.HIDDEN},
            },
        ),
    )


class VhostRouteController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __pr_name__ = "parent"
    __policy_service_name__ = "network"
    __policy_name__ = "lb_vhost_route"

    __resource__ = resources.ResourceByRAModel(
        models.Route,
        process_filters=True,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "parent": {constants.ALL: field_p.Permissions.HIDDEN},
            },
        ),
    )


class BackendPoolController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __pr_name__ = "parent"
    __policy_service_name__ = "network"
    __policy_name__ = "lb_backendpool"

    __resource__ = resources.ResourceByRAModel(
        models.BackendPool,
        process_filters=True,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "parent": {constants.ALL: field_p.Permissions.HIDDEN},
            },
        ),
    )


class NetworkFunctionController(
    controllers.StoredFieldsQueryMixin,
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    """Read and edit network functions, never create them.

    The compiler finds functions by their owner; an ownerless one would look
    in force while nothing reads it.
    """

    __policy_service_name__ = "network"
    __policy_name__ = "nf"

    __resource__ = resources.ResourceByRAModel(
        nf_dm.NetworkFunction,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                # The compiler's: a nulled owner orphans the function while
                # a second one is seeded beside it.
                "kind": {constants.UPDATE: field_p.Permissions.RO},
                "owner_subnet": {constants.ALL: field_p.Permissions.RO},
                "owner_network": {constants.ALL: field_p.Permissions.RO},
            },
        ),
    )

    def update(self, uuid, **kwargs):
        from exordos_core.network import permissions

        # The relay connects from the host, including on public underlays.
        if (kwargs.get("config") or {}).get("forwarders"):
            permissions.enforce_network(self, "proxy_service", "custom_destination")
        return super().update(uuid, **kwargs)


def _network_of(subnet):
    """The network uuid a subnet names, however the row hands it over."""
    return getattr(subnet.network, "uuid", subnet.network)


class PortController(
    controllers.ObservationResponseMixin,
    controllers.StoredFieldsQueryMixin,
    _VisibleScopeMixin,
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    """CRUD for ports over the ``compute.Port`` model."""

    __policy_service_name__ = "network"
    __policy_name__ = "port"

    __resource__ = PlacementResource(
        compute_models.Port,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "source": {constants.ALL: field_p.Permissions.RO},
                "interface": {constants.ALL: field_p.Permissions.RO},
                "target_mask": {constants.ALL: field_p.Permissions.RO},
                "machine": {constants.ALL: field_p.Permissions.RO},
                "owner_node": {constants.CREATE: field_p.Permissions.RO},
                # On the platform's legs the address is IPAM's, and it is
                # what a door onto the node leads to.
                "ipv4": {constants.ALL: field_p.Permissions.RO},
                "security_groups": {constants.ALL: field_p.Permissions.RO},
                "network": {constants.ALL: field_p.Permissions.RW},
                "mask": {constants.ALL: field_p.Permissions.RO},
                "mac": {constants.ALL: field_p.Permissions.RO},
            },
        ),
    )

    def create(self, **kwargs):
        self.model.validate_input(kwargs)
        from exordos_core.network import contracts
        from exordos_core.network import permissions

        permissions._require_unmanaged_node(permissions._ref(kwargs.get("node")))
        permissions.gate_explicit_address(
            self,
            kwargs,
            self._ctx_project_id or kwargs.get("project_id", core_constants.ZERO_UUID),
        )
        with contracts.atomic_session(self.model._get_engine()) as session:
            port = super().create(**kwargs)
            permissions.gate_allocated_private_address(self, port, session)
            return port

    def update(self, uuid, **kwargs):
        stored = _stored_for_write(self, uuid, "update")
        self.model.validate_input(kwargs, stored)
        from exordos_core.network import permissions

        permissions.gate_port_ownership(self, kwargs, stored)
        # The selector is a read-only projection once placement is resolved.
        kwargs.pop("network", None)
        return super().update(uuid, **kwargs)

    def delete(self, uuid):
        from exordos_core.network import permissions

        stored = _stored_for_write(self, uuid, "delete")
        permissions._require_unmanaged_node(
            getattr(stored.node, "uuid", stored.node) or stored.owner_node
        )
        return super().delete(uuid)

    def _own_overlay_subnets(self):
        """The caller's overlay subnets, where foreign ports are shown.

        Flat subnets are shared metal; an overlay subnet is the tenant's own
        segment, so any port in it is theirs to see.
        """
        subnets = compute_models.Subnet.objects.get_all(
            filters={"project_id": dm_filters.EQ(self._ctx_project_id)}
        )
        if not subnets:
            return []
        networks = {
            str(network.uuid): network
            for network in compute_models.Network.objects.get_all(
                filters={
                    "uuid": dm_filters.In(
                        list({str(_network_of(subnet)) for subnet in subnets})
                    )
                }
            )
        }
        return [
            subnet.uuid
            for subnet in subnets
            if nc.is_overlay(
                getattr(networks.get(str(_network_of(subnet))), "driver_spec", None)
            )
        ]

    def _visible_scope(self, filters):
        """Own ports plus any port on the caller's overlay subnets.

        A managed service's port (requester-managed) would otherwise hold
        addresses in the tenant's subnet invisibly. Read-only: `update` and
        `delete` still force `project_id`.
        """
        subnets = self._own_overlay_subnets()
        return _own_or(
            self._ctx_project_id,
            filters,
            {"subnet": dm_filters.In(subnets)} if subnets else None,
        )

    def get(self, uuid, **kwargs):
        """What `filter` lists, fetched one by one.

        `get` cannot take the `OR` scope, so fetch wide and decide; a
        refusal re-asks the narrow way so "not yours" fails as before.
        """
        self._enforce("read")
        # The policy-based `get` takes the uuid by keyword, the base one
        # positionally.
        if self._ctx_project_id is None:
            return super().get(uuid=uuid, **kwargs)
        port = super(iam_controllers.PolicyBasedController, self).get(uuid, **kwargs)
        if str(port.project_id) == str(self._ctx_project_id):
            return port
        subnet = getattr(port.subnet, "uuid", port.subnet)
        if any(str(subnet) == str(own) for own in self._own_overlay_subnets()):
            return port
        return super().get(uuid=uuid, **kwargs)


class CatalogController(ra_controllers.RoutesListController):
    """Namespace router for /v1/network/catalog/ reference objects."""

    __TARGET_PATH__ = "/v1/network/catalog/"


class SecurityGroupController(
    controllers.ObservationResponseMixin,
    controllers.StoredFieldsQueryMixin,
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    """CRUD for security-group reference objects."""

    __policy_service_name__ = "network"
    __policy_name__ = "security_group"

    __resource__ = resources.ResourceByModelWithCustomProps(
        sg_dm.SecurityGroup,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={"rules": {constants.ALL: field_p.Permissions.RO}},
        ),
    )


class SecurityGroupRuleController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "network"
    __policy_name__ = "security_group_rule"
    __resource__ = resources.ResourceByRAModel(
        sg_dm.SecurityGroupRule, convert_underscore=False
    )


class PortSecurityGroupController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "network"
    __policy_name__ = "port_security_group"
    __resource__ = resources.ResourceByRAModel(
        sg_dm.PortSecurityGroup, convert_underscore=False
    )


class ProxyServiceController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    """CRUD for the doors an overlay network opens onto the installation.

    Needs `custom_destination` to name a bare address (not ownership-
    checkable) or to open a door on a non-private network (whose other
    tenants' agents would talk to the door owner as if to the platform).
    """

    __policy_service_name__ = "network"
    __policy_name__ = "proxy_service"

    __resource__ = resources.ResourceByRAModel(
        proxy_dm.ProxyService,
        convert_underscore=False,
    )

    def _gate_privileged(self, kwargs, uuid=None) -> None:
        # Fields an update omits are taken from the stored row.
        existing = None
        if uuid is not None:
            existing = proxy_dm.ProxyService.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(uuid)}, locked=True
            )
        destination = kwargs.get("destination", getattr(existing, "destination", None))
        kind = getattr(destination, "KIND", None) or (
            destination.get("kind") if isinstance(destination, dict) else None
        )
        if kind == "address":
            self._enforce("custom_destination")
        network = kwargs.get("network", getattr(existing, "network", None))
        if network is None:
            return
        found = compute_models.Network.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(network)}, locked=True
        )
        if found is None:
            return
        subnets = compute_models.Subnet.objects.get_all(
            filters={"network": dm_filters.EQ(network)}
        )
        # Revoking sharing leaves previously attached guests in place.
        if (
            found.access != "private"
            or any(s.placeable and s.shared_pool for s in subnets)
            or (
                subnets
                and compute_models.Port.objects.get_all(
                    filters={
                        "subnet": dm_filters.In([s.uuid for s in subnets]),
                        "project_id": dm_filters.NE(found.project_id),
                    },
                    limit=1,
                )
            )
        ):
            self._enforce("custom_destination")

    def create(self, **kwargs):
        from exordos_core.network import contracts

        with contracts.atomic_session(self.model._get_engine()):
            self._gate_privileged(kwargs)
            return super().create(**kwargs)

    def update(self, uuid, **kwargs):
        from exordos_core.network import contracts

        with contracts.atomic_session(self.model._get_engine()):
            self._gate_privileged(kwargs, uuid=uuid)
            return super().update(uuid, **kwargs)


class AddressController(
    controllers.ObservationResponseMixin,
    controllers.StoredFieldsQueryMixin,
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    """CRUD for address reference objects — the IPAM ledger."""

    __policy_service_name__ = "network"
    __policy_name__ = "address"

    __resource__ = PlacementResource(
        address_dm.Address,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "owner_port": {constants.CREATE: field_p.Permissions.RO},
                "association": {constants.ALL: field_p.Permissions.RO},
                "status": {constants.ALL: field_p.Permissions.RO},
                "network": {constants.ALL: field_p.Permissions.RW},
                # An allocation does not move: an update naming only the
                # address would pin one past the create-time gate below.
                "address": {constants.ALL: field_p.Permissions.RW},
                "subnet": {constants.ALL: field_p.Permissions.RW},
            },
        ),
    )

    def _gate_explicit_address(self, kwargs, stored=None) -> None:
        if kwargs.get("address") is None:
            return
        from exordos_core.network import contracts

        subnet = contracts.resolve_subnet(
            self._ctx_project_id
            or kwargs.get("project_id")
            or getattr(stored, "project_id", core_constants.ZERO_UUID),
            subnet=stored.subnet if stored is not None else kwargs.get("subnet"),
            network=None if stored is not None else kwargs.get("network"),
            address=kwargs["address"],
            floating=True
            if kwargs.get("kind", getattr(stored, "kind", None)) == "floating"
            else None,
        )
        owner = (
            self._ctx_project_id
            or kwargs.get("project_id")
            or getattr(stored, "project_id", core_constants.ZERO_UUID)
        )
        if str(subnet.project_id) != str(owner):
            self._enforce("explicit_address")

    def create(self, **kwargs):
        self.model.validate_input(kwargs)
        self._gate_explicit_address(kwargs)
        from exordos_core.network import permissions

        if kwargs.get("port") is not None:
            permissions._require_unmanaged_port(kwargs["port"])
        return super().create(**kwargs)

    def update(self, uuid, **kwargs):
        stored = _stored_for_write(self, uuid, "update")
        # Allocation placement and value are immutable; reject changes before
        # resolving a new location (which could otherwise mask a 409).
        for field in ("subnet", "address", "kind"):
            if field in kwargs and str(kwargs[field]) != str(getattr(stored, field)):
                if field == "address":
                    self._gate_explicit_address({"address": stored.address}, stored)
                from restalchemy.storage import exceptions as storage_exc

                raise storage_exc.ConflictRecords(
                    model="Address", msg=f"{field} is immutable"
                )
        self._gate_explicit_address(kwargs, stored)
        self.model.validate_input(kwargs, stored)
        from exordos_core.network import permissions

        permissions.gate_address_ownership(self, kwargs, stored)
        kwargs.pop("network", None)
        return super().update(uuid, **kwargs)

    def delete(self, uuid):
        from exordos_core.network import permissions

        stored = _stored_for_write(self, uuid, "delete")
        if stored.port is not None:
            permissions._require_unmanaged_port(stored.port)
        return super().delete(uuid)


class BorderController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "network"
    __policy_name__ = "border"

    __resource__ = resources.ResourceByRAModel(
        models.Border,
        process_filters=True,
        convert_underscore=False,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "ipsv4": {constants.ALL: field_p.Permissions.RO},
            },
        ),
    )
