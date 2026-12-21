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
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.dm import types_dynamic
from restalchemy.dm import types_network
from restalchemy.storage.sql import orm

from exordos_core.common import exceptions as ex_exceptions
from exordos_core.compute import constants as nc
from exordos_core.compute.dm import models as compute_models
from exordos_core.user_api.network.dm import address as address_dm
from exordos_core.user_api.network.dm import references

LOG = logging.getLogger(__name__)


class ProxyDestinationNodeKind(types_dynamic.AbstractKindModel, models.SimpleViewMixin):
    """Where a door leads, as a node of the caller's.

    Not an address: the hypervisor fetches it from the management network,
    so a caller-supplied address would be an open relay. A node is
    ownership-checked, its address looked up, and its door goes with it.
    """

    KIND = "node"

    node = properties.property(types.UUID(), required=True)


class ProxyDestinationAddressKind(
    types_dynamic.AbstractKindModel, models.SimpleViewMixin
):
    """Where a door leads, as a bare address — operator-only.

    For services not modelled as nodes; gated by its own permission. An
    address, not a URL, so no name is resolved after the check.
    """

    KIND = "address"

    address = properties.property(types_network.IPAddress(), required=True)


class ProxyService(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    models.ModelWithProject,
    orm.SQLStorableMixin,
    ua_models.ResourceMixin,
):
    """A door from an overlay network onto a service of the installation.

    The per-host proxy relays HTTP on ``port`` and stamps the caller's node
    uuid (`NODE_UUID_HEADER`). The header is a second factor, never a
    credential: the upstream still authenticates its callers.

    Compiled into the network's `proxy` NF, which stays the installation's
    (`NetworkFunction._refuse_if_the_installations`).
    """

    __tablename__ = "net_proxy_services"

    network = properties.property(types.UUID(), required=True)
    # Same port on both ends; claimed by number whatever address the guest
    # dialled.
    port = properties.property(
        types.Integer(min_value=1, max_value=65535),
        required=True,
    )
    destination = properties.property(
        types_dynamic.KindModelSelectorType(
            types_dynamic.KindModelType(ProxyDestinationNodeKind),
            types_dynamic.KindModelType(ProxyDestinationAddressKind),
        ),
        required=True,
    )
    # Optional name resolving to the metadata address inside this network.
    domain = properties.property(
        types.AllowNone(types.String(min_length=1, max_length=255)),
        default=None,
    )

    def _validate(self):
        from exordos_core.network.driver.evpn import common

        references.validate_reference(
            self.project_id, compute_models.Network, self.network, "network"
        )
        network = compute_models.Network.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(self.network)}
        )
        if network is not None and not nc.is_overlay(network.driver_spec):
            # A flat network already routes to the service; a door would be
            # a second path through the hypervisor.
            raise ex_exceptions.ValidateException(
                err=(
                    f"network {self.network} is not an overlay; its guests "
                    "reach the installation directly and need no door"
                )
            )
        if self.port in common.reserved_proxy_ports():
            raise ex_exceptions.ValidateException(
                err=(
                    f"port {self.port} is the platform's own; a door there "
                    "would answer for every agent on this network"
                )
            )
        if getattr(self.destination, "KIND", None) == "node":
            references.validate_reference(
                self.project_id,
                compute_models.Node,
                self.destination.node,
                "destination.node",
            )
        taken = ProxyService.objects.get_all(
            filters={
                "uuid": dm_filters.NE(self.uuid),
                "network": dm_filters.EQ(self.network),
                "port": dm_filters.EQ(self.port),
            },
            limit=1,
        )
        for other in taken:
            raise ex_exceptions.ValidateException(
                err=(
                    f"port {self.port} on this network is already the door to "
                    f"{other.uuid}"
                )
            )
        self._validate_destination_is_the_only_path()

    def _validate_destination_is_the_only_path(self) -> None:
        """A door has to be the *only* way a guest reaches the service.

        The stamped identity is trustworthy only because guests cannot go
        around the proxy. Checked here and again on every pass by
        `upstream`, since a second path can appear later.
        """
        reason = self._second_path()
        if reason:
            raise ex_exceptions.ValidateException(err=reason)

    def _second_path(self) -> tp.Optional[str]:
        """Why this destination is reachable other than through the door.

        * an overlay guest: unreachable from the hypervisor's root namespace;
        * a floating address: `ensure_published_reachable` opens it to every
          guest on the host.

        Checks every port the node actually has, not its declaration.
        """

        if getattr(self.destination, "KIND", None) != "node":
            # A bare address is the operator's (privileged) call.
            return None
        node = compute_models.Node.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(self.destination.node)}
        )
        if node is None:
            return None
        ports = compute_models.Port.objects.get_all(
            filters={"node": dm_filters.EQ(getattr(node, "uuid", node))}
        )
        for port in ports:
            if self._is_overlay_subnet(port.subnet):
                return (
                    f"destination.node {self.destination.node} is a guest of "
                    "an overlay, so no hypervisor can reach it; a service "
                    "behind a door has to sit on a network the installation "
                    "itself routes to"
                )
            # Desired bindings and retained publications both close the door.
            for field in ("port", "association"):
                published = address_dm.Address.objects.get_all(
                    filters={
                        field: dm_filters.EQ(port.uuid),
                        "kind": dm_filters.EQ("floating"),
                    },
                    limit=1,
                )
                for address in published:
                    return (
                        f"destination.node {self.destination.node} answers on the "
                        f"floating address {address.address}, which its guests can "
                        "reach directly — a door beside it would identify nobody"
                    )
        return None

    @staticmethod
    def _is_overlay_subnet(subnet_uuid) -> bool:

        subnet = compute_models.Subnet.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(subnet_uuid)}
        )
        if subnet is None:
            return False
        network = compute_models.Network.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(subnet.network)}
        )
        return network is not None and nc.is_overlay(network.driver_spec)

    def upstream(self) -> tp.Optional[str]:
        """Where the hypervisor fetches, or None while nothing is there yet.

        The address of the node's primary port, never its `default_network`:
        the node's owner can write that one. A node without an addressed
        port (still being built) is left out of the compiled set until it
        has one.
        """

        kind = getattr(self.destination, "KIND", None)
        if kind == "address":
            address = self.destination.address
            host = f"[{address}]" if address.version == 6 else str(address)
            return f"http://{host}:{self.port}"
        reason = self._second_path()
        if reason:
            # Shut while a second path exists; reopens when it goes away.
            LOG.warning("Door %s stays shut: %s", self.uuid, reason)
            return None
        for port in compute_models.Port.objects.get_all(
            filters={"node": dm_filters.EQ(self.destination.node)},
            order_by={"index": "asc"},
        ):
            if port.ipv4 is not None:
                return "http://%s:%d" % (port.ipv4, self.port)
        return None

    def insert(self, session=None):
        self._validate()
        return super().insert(session=session)

    def update(self, session=None, force=False):
        self._validate()
        return super().update(session=session, force=force)
