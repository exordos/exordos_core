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


from gcl_sdk.agents.universal.dm import models as ua_models
import netaddr
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.storage import exceptions as ra_storage_exc
from restalchemy.storage.sql import orm

from exordos_core.common import exceptions as ex_exceptions
from exordos_core.common import utils as u
from exordos_core.common.dm import models as common_models
from exordos_core.compute.dm import models as compute_models
from exordos_core.network import ipam
from exordos_core.user_api.network.dm import references


def is_floating_pool(subnet, network=None) -> bool:
    """Explicit operator-approved, address-only pool, independent of access.

    HTTP creation/update of the flag requires subnet.floating_pool. Manifest
    installation is operator-authorized. Ordinary tenant subnets never become
    external pools merely by choosing a CIDR or making a network public.
    """
    return (
        subnet is not None
        and not getattr(subnet, "placeable", True)
        and getattr(subnet, "floating_pool", False)
    )


def may_allocate_in(project_id, subnet, network=None) -> bool:
    """May this project take addresses from this subnet?

    Its own, or another's that is a `shared_pool` or on a public network.
    Otherwise a tenant could exhaust another project's pool (cross-tenant
    IPAM DoS).
    """

    if str(subnet.project_id) == str(project_id) or subnet.shared_pool:
        return True
    if network is None:
        network = compute_models.Network.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(subnet.network)}
        )
    return network is not None and network.access == "public"


def validate_floating_pool(project_id, ref, field: str) -> None:
    """Refuse a floating-address source that is not a pool this project may use.

    Usable means what `Address` allows allocating in (`may_allocate_in`).
    """

    subnet = compute_models.Subnet.objects.get_one_or_none(
        filters={"uuid": dm_filters.EQ(ref)}
    )
    if subnet is None:
        raise ex_exceptions.ValidateException(
            err=f"{field} references {ref}, which does not exist"
        )
    network = compute_models.Network.objects.get_one_or_none(
        filters={"uuid": dm_filters.EQ(subnet.network)}
    )
    if not is_floating_pool(subnet, network):
        raise ex_exceptions.ValidateException(
            err=(
                f"{field} references subnet {ref}, which is not a floating "
                "pool: an operator-approved address-only subnet"
            )
        )
    if not may_allocate_in(project_id, subnet, network):
        raise ex_exceptions.ValidateException(
            err=(
                f"{field} references subnet {ref}, which belongs to another "
                "project and is neither a shared pool nor on a public network"
            )
        )


class Address(
    common_models.CustomPropertiesMixin,
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    models.ModelWithProject,
    orm.SQLStorableMixin,
    # Declarable in manifests as `$core.network.catalog.addresses`.
    ua_models.ResourceMixin,
):
    """An allocated address — the DB-backed IPAM ledger (Elastic-IP model).

    ``port`` is the desired binding; ``association`` records its publication.
    ``owner_port`` identifies allocations that live and die with their port.
    """

    __tablename__ = "net_addresses"
    network = None

    subnet = properties.property(types.UUID())
    kind = properties.property(
        types.Enum(["reservation", "floating"]), required=True, default="reservation"
    )
    port = properties.property(types.AllowNone(types.UUID()), default=None)
    __custom_properties__ = {
        "network": types.AllowNone(types.UUID()),
        "status": types.String(max_length=32),
    }

    def __init__(self, network=None, status=None, **kwargs):
        super().__init__(**kwargs)
        self._check_custom_property_value("network", network)
        self._network_selector = network
        self.network = network
        self._observed_status = status

    @property
    def status(self):
        observed = getattr(self, "_observed_status", None)
        if observed is not None:
            return observed
        if self.kind == "reservation":
            return "ACTIVE"
        return (
            "IN_PROGRESS"
            if self.port is not None or self.association is not None
            else "UNBOUND"
        )

    @status.setter
    def status(self, value):
        self._observed_status = value

    @staticmethod
    def validate_input(value, stored=None):
        from exordos_core.network import contracts

        contracts.validate_address_input(value, stored)

    @classmethod
    def project_observations(cls, addresses, session=None):
        from exordos_core.network import views

        return views.project_addresses(addresses, session=session)

    def _validate_port(self, session=None, *, lock=True):

        if self.owner_port is not None and self.port != self.owner_port:
            raise ra_storage_exc.ConflictRecords(
                model="Address", msg="a port-owned address cannot move to another port"
            )
        if self.kind == "reservation" and self.port is not None:
            raise ex_exceptions.ValidateException(
                err="reservation cannot bind to a port"
            )
        if self.kind == "floating":
            validate_floating_pool(self.project_id, self.subnet, "subnet")
        if self.port is None:
            return
        references.validate_reference(
            self.project_id, compute_models.Port, self.port, "port", session=session
        )
        if lock:
            compute_models.Port.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.port)}, session=session, locked=True
            )
        others = Address.objects.get_all(
            filters={
                "port": dm_filters.EQ(self.port),
                "uuid": dm_filters.NE(self.uuid),
            },
            session=session,
        )
        if others:
            raise ra_storage_exc.ConflictRecords(
                model="Address", msg="port already has a floating address"
            )

    # Omitted: allocated from the subnet.
    address = properties.property(
        types.AllowNone(types.String(min_length=2, max_length=45)),
        default=None,
    )
    owner_port = properties.property(types.AllowNone(types.UUID()), default=None)
    association = properties.property(types.AllowNone(types.UUID()), default=None)

    def _reserved_addresses(self, subnet):
        reserved = {str(a) for a in ipam.Ipam.infrastructure_addresses(subnet)}
        if subnet.cidr.size > 2:
            reserved.update((str(subnet.cidr.network), str(subnet.cidr.broadcast)))
        return reserved

    def _used_addresses(self, session=None):
        # Ledger plus compute_ports.ipv4, so this and
        # the reconcile Ipam never collide.

        used = {
            a.address
            for a in Address.objects.get_all(
                filters={
                    "subnet": dm_filters.EQ(self.subnet),
                },
                session=session,
            )
            if a.address is not None
        }
        if self.kind == "floating":
            used.update(
                a.address
                for a in Address.objects.get_all(
                    filters={
                        "kind": dm_filters.EQ("floating"),
                    },
                    session=session,
                )
                if a.address is not None
            )
        for port in compute_models.Port.objects.get_all(
            filters={"subnet": dm_filters.EQ(self.subnet)}, session=session
        ):
            if port.ipv4 is not None:
                used.add(str(port.ipv4))
        return used

    def _validate_address_value(self, subnet) -> None:
        """An address must be an IP inside the subnet.

        One non-IP row makes `ipam.ledger_reservations` raise and silently
        disables reservations for the whole subnet.
        """
        if self.address is None:
            return
        if not u.is_ip(self.address):
            raise ex_exceptions.ValidateException(
                err=f"address {self.address!r} is not an IP address"
            )
        if subnet.ip_range_pair is not None:
            first, last = subnet.ip_range_pair
            if not first <= netaddr.IPAddress(str(self.address)) <= last:
                raise ex_exceptions.ValidateException(
                    err="address is outside subnet ip_range"
                )
        if subnet.cidr is None:
            return
        if netaddr.IPAddress(str(self.address)) not in subnet.cidr:
            raise ex_exceptions.ValidateException(
                err=(
                    f"address {self.address} is not in {subnet.cidr}, the "
                    "subnet it would be held against"
                )
            )

    def _validate_address_free(self, subnet, session=None) -> None:
        """An address asked for by value must be free to hold.

        Not the subnet's network, broadcast or a gateway, and no port's.
        Another reserved row is the unique index's to refuse.
        """

        if self.address is None:
            return
        if str(self.address) in self._reserved_addresses(subnet):
            raise ex_exceptions.ValidateException(
                err=f"address {self.address} is the subnet's own, not a host's"
            )
        taken = compute_models.Port.objects.get_all(
            filters={
                "subnet": dm_filters.EQ(self.subnet),
                "ipv4": dm_filters.EQ(netaddr.IPAddress(str(self.address))),
            },
            limit=1,
            session=session,
        )
        filters = {
            "address": dm_filters.EQ(str(self.address)),
            "uuid": dm_filters.NE(self.uuid),
        }
        filters["subnet"] = dm_filters.EQ(self.subnet)
        reserved = Address.objects.get_all(filters=filters, session=session)
        if self.kind == "floating":
            # Every VNI publishes into the same host routing/ARP namespace.
            filters.pop("subnet")
            filters["kind"] = dm_filters.EQ("floating")
            reserved += Address.objects.get_all(filters=filters, session=session)
        if reserved:
            raise ra_storage_exc.ConflictRecords(
                model="Address", msg="address is already reserved"
            )
        for port in taken:
            raise ex_exceptions.ValidateException(
                err=f"address {self.address} is already port {port.uuid}'s"
            )

    def _resolve_subnet(self, session=None):
        """Fetch the target subnet, refusing one this project may not use."""
        from exordos_core.network import contracts

        selector = getattr(self, "_network_selector", None)
        if self.subnet is None:
            self.subnet = contracts.resolve_subnet(
                self.project_id,
                self.subnet,
                selector,
                self.address,
                floating=True if self.kind == "floating" else None,
                session=session,
            ).uuid

        subnet = compute_models.Subnet.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(self.subnet)}, session=session
        )
        if subnet is None:
            raise ex_exceptions.ValidateException(
                err=f"subnet {self.subnet} does not exist"
            )
        if selector is not None and str(selector) != str(
            getattr(subnet.network, "uuid", subnet.network)
        ):
            raise ra_storage_exc.ConflictRecords(
                model="Address", msg="network is immutable"
            )
        if not may_allocate_in(self.project_id, subnet):
            raise ex_exceptions.ValidateException(
                err=(
                    f"subnet {self.subnet} belongs to another project "
                    "and is neither a shared pool nor on a public network"
                )
            )
        return subnet

    def _allocate_free_address(self, subnet, session=None):
        blocked = self._used_addresses(session=session) | self._reserved_addresses(
            subnet
        )
        hosts = subnet.cidr.iter_hosts()
        if subnet.ip_range_pair is not None:
            if any(ip not in subnet.cidr for ip in subnet.ip_range_pair):
                raise ex_exceptions.ValidateException(err="address range outside subnet")
            hosts = netaddr.IPRange(*subnet.ip_range_pair)
        for host in hosts:
            candidate = str(host)
            if candidate not in blocked:
                return candidate
        raise ex_exceptions.ValidateException(
            err=f"No free addresses left in subnet {self.subnet}"
        )

    def insert(self, session=None):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            subnet = self._resolve_subnet(session=current)
            self._validate_port(current)
            compute_models.Subnet.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.subnet)},
                session=current,
                locked=True,
            )
            self._validate_address_value(subnet)
            self._validate_address_free(subnet, session=current)
            if self.address is None:
                self.address = self._allocate_free_address(subnet, session=current)
            result = super().insert(session=current)
            self._touch_node_sets([self.port], current)
            return result

    @staticmethod
    def _touch_node_sets(ports, session):
        ports = [str(port) for port in ports if port is not None]
        if ports:
            session.execute(
                "UPDATE compute_sets SET updated_at = NOW() WHERE uuid IN ("
                "SELECT n.node_set FROM nodes n JOIN compute_ports p ON p.node = n.uuid "
                "WHERE p.uuid = ANY(%s::uuid[]) AND n.node_set IS NOT NULL)",
                (ports,),
            )

    def update(self, session=None, force=False):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            stored = Address.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current, locked=True
            )
            subnet = self._resolve_subnet(session=current)
            for field in ("kind", "subnet", "address", "project_id"):
                if getattr(stored, field) != getattr(self, field):
                    raise ra_storage_exc.ConflictRecords(
                        model="Address", msg=f"{field} is immutable"
                    )
            self._validate_address_value(subnet)
            if (
                stored.port is not None
                and self.port is not None
                and stored.port != self.port
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="Address", msg="unbind before moving to another port"
                )
            if stored.port is not None and self.port is None:
                self.owner_port = None
            # A new binding is publishable without waiting for the former host.
            self.association = stored.association if stored.port == self.port else None
            self._validate_port(current, lock=stored.port != self.port)
            result = super().update(session=current, force=force)
            if stored.port != self.port:
                self._touch_node_sets([stored.port, self.port], current)
            return result

    def claim_publication(self, port, session=None):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            stored = Address.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current, locked=True
            )
            if stored.port != port or stored.association not in (None, port):
                raise ra_storage_exc.ConflictRecords(
                    model="Address", msg="floating binding changed before publication"
                )
            stored.association = port
            orm.SQLStorableMixin.update(stored, session=current)
            self.association = port

    def delete(self, session=None, **kwargs):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as current:
            stored = Address.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=current, locked=True
            )
            return stored._delete_allocated(session=current, **kwargs)

    def _delete_allocated(self, session=None, owner_port=None, **kwargs):
        if owner_port is not None and self.owner_port != owner_port:
            return
        if self.owner_port is not None and owner_port != self.owner_port:
            raise ra_storage_exc.ConflictRecords(
                model="Address",
                msg=f"owned by port {self.owner_port}; delete the port instead",
            )
        if self.kind == "reservation" and self.association is not None:
            raise ra_storage_exc.ConflictRecords(
                model="Address", msg=f"still associated with {self.association}"
            )
        result = super().delete(session=session, **kwargs)
        self._touch_node_sets([self.port], session)
        return result
