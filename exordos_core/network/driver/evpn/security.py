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


import sys
import typing as tp
import uuid as sys_uuid

from restalchemy.dm import filters as dm_filters

from exordos_core.compute.dm import models
from exordos_core.network.driver.evpn import common


class _SecurityCompilationMixin:
    """Compiles port FIPs, security group rules, identity masks, and guest names."""

    def _compile_fips(self, port: models.Port, claim: bool = True) -> list:
        """Compile the bound Address into a 1:1 NAT mapping.

        ``claim`` is False on the comparing compile, which must not write.
        """
        addr = self._public_address(port, cached=not claim)
        if addr is None or addr.address is None:
            return []
        if claim and str(addr.association or "") != str(port.uuid):
            addr.claim_publication(port.uuid)
        return [{"public": str(addr.address)}]

    @staticmethod
    def _comparison_addresses(ports):
        from exordos_core.user_api.network.dm import models as catalog

        uuids = [str(port.uuid) for port in ports]
        singles = {("bound-address", uuid): [] for uuid in uuids}
        for address in catalog.Address.objects.get_all(
            filters={"port": dm_filters.In(uuids), "kind": dm_filters.EQ("floating")}
        ):
            key = ("bound-address", str(address.port))
            if key in singles:
                singles[key].append(address)
        # Ambiguous single-row lookups retain get_one's HasManyRecords error.
        return {
            key: rows[0] if rows else None
            for key, rows in singles.items()
            if len(rows) <= 1
        }

    def _public_address(self, port: models.Port, cached: bool = True):
        """The floating Address bound to this port."""
        from exordos_core.user_api.network.dm import models as net_api_models

        read = common._comparison_read if cached else (lambda key, reader: reader())
        return read(
            ("bound-address", str(port.uuid)),
            lambda: net_api_models.Address.objects.get_one_or_none(
                filters={
                    "port": dm_filters.EQ(port.uuid),
                    "kind": dm_filters.EQ("floating"),
                }
            ),
        )

    @staticmethod
    def _compile_rule(rule: dict, network=None, seed=True) -> dict:
        """Lower one ruleset entry to the agent's allow-list entry.

        ``{direction, protocol, port?, remote_ip?}`` becomes
        ``{direction, proto, port?, remote?}``; ``remote`` is a destination
        for egress and a source for ingress.
        """
        compiled = {
            "direction": rule.get("direction", "egress"),
            "proto": rule.get("protocol") or "any",
        }
        if rule.get("port") is not None:
            compiled["port"] = int(rule["port"])
        group = rule.get("remote_group_id")
        if group is not None:
            # The agent matches the group's numeric identity. A dangling
            # reference compiles to a match-nothing rule (fail closed).
            carried = (
                sys.modules[__package__].OvsEvpnNetworkDriver._security_group_identity(
                    network, group, seed=seed
                )
                if network is not None
                else None
            )
            if carried is None:
                common.LOG.error(
                    "Rule has no identity for security group %s in network %s",
                    group,
                    network,
                )
                return {"direction": compiled["direction"], "proto": "none"}
            compiled["remote_identity"] = int(carried.identity)
        remote = rule.get("remote_ip")
        if remote:
            compiled["remote"] = remote
        return compiled

    @staticmethod
    def _security_group_identity(network, group, seed=False):
        from exordos_core.user_api.network.dm import models as catalog

        def read():
            assignment = catalog.SecurityGroupIdentity.objects.get_one_or_none(
                filters={
                    "network": dm_filters.EQ(network),
                    "security_group": dm_filters.EQ(group),
                }
            )
            if assignment is None and seed:
                assignment = catalog.SecurityGroupIdentity.ensure(network, group)
            return assignment

        return common._comparison_read(
            ("security-group-identity", str(network), str(group)), read
        )

    @staticmethod
    def _port_security_groups(port):
        from exordos_core.network.views import port_security_groups

        return common._comparison_read(
            ("security-groups", str(port.uuid)),
            lambda: port_security_groups([port])[port.uuid],
        )

    @staticmethod
    def _security_group_rules(group):
        from exordos_core.network.views import security_group_rules

        return security_group_rules([group])[group]

    def _compile_identity(
        self, port: models.Port, subnet: tp.Optional[models.Subnet], seed: bool = True
    ) -> int:
        """Stamp memberships in SGs referenced within this network."""
        if subnet is None:
            return 0
        network = getattr(subnet.network, "uuid", subnet.network)
        mark = 0
        for group in self._port_security_groups(port):
            assignment = self._security_group_identity(network, group)
            if assignment is not None:
                mark |= int(assignment.identity)
        return mark

    @staticmethod
    def _guest_name(port: models.Port, nodes=None) -> tp.Optional[str]:
        """The guest's DNS name: the port's name, else its node's.

        The platform creates node ports unnamed, so the node name is needed
        for guests to appear in the internal zone at all. Only a single DNS
        label is published: a dotted name would claim names below the zone
        suffix, and anything else is not a name a resolver can answer.
        """
        name = port.name
        if not name and port.node is not None:
            node = (
                nodes.get(port.node)
                if nodes is not None
                else common._comparison_read(
                    ("node", str(port.node)),
                    lambda: models.Node.objects.get_one_or_none(
                        filters={"uuid": dm_filters.EQ(port.node)}
                    ),
                )
            )
            name = node.name if node is not None else None
        if not name or not common._DNS_LABEL.fullmatch(name):
            return None
        return name

    def _compile_security_rules(
        self,
        port: models.Port,
        subnet: tp.Optional[models.Subnet] = None,
        seed: bool = True,
    ) -> list:
        """Compile the port's security groups into the agent's allow-list.

        Without bindings, enforcement selects deny-all instead of no filtering.
        Bound groups union their allow rules; empty or missing groups grant nothing.
        """
        sg_uuids = self._port_security_groups(port)
        if not sg_uuids:
            return list(self.DENY_ALL) if port.enforce_security_group else []
        # Lazy import: the SG catalog model lives in user_api (a higher layer);
        # imported here only when a port actually references a group.
        from exordos_core.user_api.network.dm import models as net_api_models

        rules = []
        for sg_uuid in sg_uuids:
            sg = common._comparison_read(
                ("security-group", str(sg_uuid)),
                lambda: net_api_models.SecurityGroup.objects.get_one_or_none(
                    filters={"uuid": dm_filters.EQ(sg_uuid)}
                ),
            )
            if sg is None:
                # Removed out of band (the API refuses it): fail closed.
                common.LOG.error(
                    "Port %s references missing security group %s; "
                    "keeping the port filtered",
                    port.uuid,
                    sg_uuid,
                )
                rules.extend(self.DENY_ALL)
                continue
            source_rules = common._comparison_read(
                ("rules", str(sg_uuid)),
                lambda: self._security_group_rules(sg_uuid),
            )
            network = getattr(self, "_network", None)
            if isinstance(getattr(network, "owner_network", None), sys_uuid.UUID) or (
                isinstance(getattr(network, "driver_state", None), dict)
                and network.driver_state.get("routed_segments")
            ):
                from exordos_core.network.routed import expand_security_rules

                source_rules = expand_security_rules(port, source_rules)
            for rule in source_rules:
                rules.append(
                    self._compile_rule(
                        rule,
                        network=getattr(subnet.network, "uuid", subnet.network)
                        if subnet is not None
                        else None,
                        seed=seed,
                    )
                )
        return rules or list(self.DENY_ALL)

    # `proto: none` matches nothing: an allow-list with no allow isolates
    # the port. Used whenever the rules cannot be determined.
    DENY_ALL = ({"direction": "egress", "proto": "none"},)
