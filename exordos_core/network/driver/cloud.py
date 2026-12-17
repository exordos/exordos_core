# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

import collections
import contextlib
import functools
import uuid

import netaddr
from restalchemy.dm import filters
from restalchemy.storage.sql import orm

from exordos_core.cloud import links as cloud_links
from exordos_core.cloud import locking
from exordos_core.cloud import models as cloud_models
from exordos_core.cloud import reservations
from exordos_core.compute.dm import models
from exordos_core.network.driver import base
from exordos_core.user_api.network.dm import models as catalog


def default_gateway(routers):
    return next(
        (
            str(route["via"])
            for route in (routers or [])
            if str(route["to"]) == "0.0.0.0/0"
        ),
        None,
    )


def link_routes(subnet):
    from exordos_core.network import routed

    for endpoint in cloud_links.endpoints_for_subnet(subnet.uuid):
        link = cloud_links.CloudNetworkLink.objects.get_one(
            filters={"uuid": filters.EQ(endpoint.link)}
        )
        native = routed.native_subnets(link)
        state = link.state.get(str(endpoint.uuid), {})
        if state.get("gateway_ip") and link.status != "DELETING":
            destinations = {
                e["subnet"]
                for e in link.endpoints
                if e["subnet"] != str(subnet.uuid)
                and frozenset((e["subnet"], str(subnet.uuid))) not in native
            }
            if destinations:
                yield state["gateway_ip"], sorted(
                    str(other.cidr)
                    for other in models.Subnet.objects.get_all(
                        filters={"uuid": filters.In(list(destinations))}
                    )
                )


class _Inventory:
    """Observations for one locked network pass. Writes still use fresh lookups."""

    def __init__(self, cloud, network, resource):
        self.cloud = cloud
        self.resource = resource
        self.subnets = {}
        self.subnets_by_id = {}
        self.ports = {}
        self.by_subnet = collections.defaultdict(list)
        self.synced_groups = {}
        for subnet in cloud.subnets(network):
            key = cloud.identity(subnet, "subnet")
            if key in self.subnets:
                raise RuntimeError(f"Duplicate managed subnet identity: {key}")
            self.subnets[key] = subnet
            self.subnets_by_id[subnet.id] = subnet
        for port in cloud.api.network.ports(network_id=network.id):
            key = cloud.identity(port, "port")
            if key is not None:
                if key in self.ports:
                    raise RuntimeError(f"Duplicate managed port identity: {key}")
                self.ports[key] = port
            elif cloud.identity(port, "reservation") is None:
                continue
            for subnet_id in {ip["subnet_id"] for ip in port.fixed_ips}:
                self.by_subnet[subnet_id].append(port)

    @functools.cached_property
    def groups(self):
        return self.cloud.security_group_index(self.resource)


class CloudNetworkDriver(base.AbstractNetworkDriver):
    _inventory = None

    def __init__(self, network):
        if network.driver_spec.get("driver") != "cloud":
            raise ValueError("Not a cloud network")
        self.bind(network)

    def bind(self, network):
        self.network = network
        config = cloud_models.connection(
            network.driver_spec["connection"], network.project_id
        )
        if config.driver_spec.KIND == "core":
            raise ValueError("Not an OpenStack network")
        self.cloud = config.load_driver()
        self.external = None

    def _network(self):
        if self.external is None:
            self.external = self.cloud.ensure_network(
                self.network.uuid, self.network.name
            )
            state = {**self.network.driver_state, "network_id": self.external.id}
            if self.network.driver_state != state:
                self.network.driver_state = state
                orm.SQLStorableMixin.update(self.network)
        return self.external

    @contextlib.contextmanager
    def reconcile(self):
        with locking.provider_lock(self.cloud.config.connection):
            current = models.Network.objects.get_one(
                filters={"uuid": filters.EQ(self.network.uuid)}
            )
            self.bind(current)
            self._inventory = _Inventory(self.cloud, self._network(), current.uuid)
            try:
                yield
            finally:
                self._inventory = None

    def _subnet(self, resource):
        if self._inventory is not None:
            subnet = self._inventory.subnets.get(uuid.UUID(str(resource)))
        else:
            subnet = self.cloud._find(
                self.cloud.subnets(self._network()), "subnet", resource
            )
        if subnet is None:
            raise ValueError(f"Cloud subnet is not ready: {resource}")
        return subnet

    def native_ready(self, subnet, shared):
        router = self.cloud._find(self.cloud.api.network.routers(), "router", shared)
        external = self._subnet(subnet)
        return bool(
            router
            and any(
                ip["subnet_id"] == external.id
                for port in self.cloud.api.network.ports(device_id=router.id)
                for ip in port.fixed_ips
            )
        )

    def list_subnets(self):
        subnets = (
            self._inventory.subnets.values()
            if self._inventory is not None
            else self.cloud.subnets(self._network())
        )
        return [
            models.Subnet(
                uuid=self.cloud.identity(s, "subnet"),
                network=self.network.uuid,
                project_id=self.network.project_id,
                cidr=netaddr.IPNetwork(s.cidr),
                dhcp=s.is_dhcp_enabled,
            )
            for s in subnets
        ]

    def create_subnet(self, subnet):
        routers = subnet.routers or []
        gateway_ip = default_gateway(routers)
        attributes = {
            "is_dhcp_enabled": subnet.dhcp,
            "dns_nameservers": subnet.dns_servers or [],
            "host_routes": [
                {"destination": str(r["to"]), "nexthop": str(r["via"])}
                for r in routers
                if str(r["to"]) != "0.0.0.0/0"
            ],
        }
        attributes["gateway_ip"] = gateway_ip
        external = self.cloud.ensure_subnet(
            subnet.uuid, self._network(), subnet.cidr, **attributes
        )
        external_network = self.network.driver_spec.get("external_network")
        if external_network:
            if gateway_ip is None:
                raise ValueError("An external router needs a subnet default gateway")
            from exordos_core.network import routed

            self.cloud.ensure_router(
                routed.router_id(self.network) or subnet.uuid, external, external_network
            )
        else:
            from exordos_core.network import routed

            if router := routed.router_id(self.network):
                self.cloud.ensure_router(router, external)
        return subnet

    def refresh_generated(self, subnet):
        self.update_subnet(subnet)
        external_network = self.network.driver_spec.get("external_network")
        from exordos_core.network import routed

        shared = routed.router_id(self.network)
        if external_network or shared:
            self.cloud.ensure_router(
                shared or subnet.uuid,
                self._subnet(subnet.uuid),
                external_network,
            )

    def update_subnet(self, subnet):
        external = self._subnet(subnet.uuid)
        routes = [
            {"destination": str(r["to"]), "nexthop": str(r["via"])}
            for r in subnet.routers or []
            if str(r["to"]) != "0.0.0.0/0"
        ]
        for gateway, destinations in link_routes(subnet):
            routes.extend(
                {"destination": cidr, "nexthop": gateway} for cidr in destinations
            )
        desired = {
            "gateway_ip": default_gateway(subnet.routers),
            "is_dhcp_enabled": subnet.dhcp,
            "dns_nameservers": subnet.dns_servers or [],
            "host_routes": sorted(
                routes, key=lambda r: (r["destination"], r["nexthop"])
            ),
        }
        observed = {
            "gateway_ip": str(external.gateway_ip) if external.gateway_ip else None,
            "is_dhcp_enabled": external.is_dhcp_enabled,
            "dns_nameservers": external.dns_nameservers or [],
            "host_routes": sorted(
                external.host_routes or [],
                key=lambda r: (r["destination"], r["nexthop"]),
            ),
        }
        if desired != observed:
            self.cloud.api.network.update_subnet(external.id, **desired)
        return subnet

    def sync_reservations(self, subnet):
        external = self._subnet(subnet.uuid)
        reservations.neutron(
            self.cloud, external, reservations.desired(subnet.uuid),
            ports=self._inventory.by_subnet[external.id] if self._inventory else None,
        )

    def delete_subnet(self, subnet):
        external = self.cloud._find(
            self.cloud.subnets(self._network()), "subnet", subnet.uuid
        )
        if external is None:
            return
        reservations.neutron(self.cloud, external, set())
        from exordos_core.network import routed

        shared = routed.router_id(self.network)
        router = self.cloud._find(
            self.cloud.api.network.routers(), "router", shared or subnet.uuid
        )
        if router:
            if shared:
                if any(
                    ip["subnet_id"] == external.id
                    for p in self.cloud.api.network.ports(device_id=router.id)
                    for ip in p.fixed_ips
                ):
                    self.cloud.api.network.remove_interface_from_router(
                        router.id, subnet_id=external.id
                    )
                if not any(
                    p.device_owner.startswith("network:router_interface")
                    for p in self.cloud.api.network.ports(device_id=router.id)
                ):
                    self.cloud.delete_router(router)
            else:
                self.cloud.delete_router(router)
        self.cloud.delete_subnet(external)

    def delete_network(self):
        external = self.cloud._find(self.cloud.networks(), "network", self.network.uuid)
        if external:
            self.cloud.delete_network(external)
        self.cloud.delete_network_security_groups(self.network.uuid)

    def _port_model(self, port):
        ip = port.fixed_ips[0]
        subnet = (
            self._inventory.subnets_by_id.get(ip["subnet_id"])
            if self._inventory else None
        )
        if subnet is None:
            subnet = self.cloud.api.network.get_subnet(ip["subnet_id"])

        return models.Port(
            uuid=self.cloud.identity(port, "port"),
            subnet=self.cloud.identity(subnet, "subnet"),
            project_id=self.network.project_id,
            ipv4=netaddr.IPAddress(ip["ip_address"]),
            mask=netaddr.IPNetwork(subnet.cidr).netmask,
            mac=port.mac_address,
            source=port.id,
            status="ACTIVE",
        )

    def list_ports(self, subnet):
        gateways = {endpoint.uuid for endpoint in cloud_links.endpoints_for_subnet(subnet.uuid)}
        external = self._subnet(subnet.uuid)
        ports = (
            self._inventory.by_subnet[external.id]
            if self._inventory else self.cloud.ports(self._network(), external)
        )
        return [
            self._port_model(p)
            for p in ports
            if (identity := self.cloud.identity(p, "port")) and identity not in gateways
        ]

    def _security_group_id(self, group):
        scope = getattr(self.network, "owner_network", None) or self.network.uuid
        return uuid.uuid5(scope, "security-group:" + str(group))

    def _security_groups(self, port):
        # Catalog groups are shared across segments of a logical network.
        network = None if self.network.owner_network else self.network.uuid
        bindings = catalog.PortSecurityGroup.objects.get_all(
            filters={"port": filters.EQ(port.uuid)}
        )
        groups = []
        synced = self._inventory.synced_groups if self._inventory else {}
        for binding in bindings:
            resource = self._security_group_id(binding.security_group)
            if resource in synced:
                groups.append(synced[resource])
                continue
            group = catalog.SecurityGroup.objects.get_one(
                filters={"uuid": filters.EQ(binding.security_group)}
            )
            rules = []
            source_rules = catalog.SecurityGroupRule.objects.get_all(
                filters={"security_group": filters.EQ(group.uuid)}
            )
            source_rules = [r.dump_to_simple_view() for r in source_rules]
            if getattr(
                self.network, "owner_network", None
            ) is not None or self.network.driver_state.get("routed_segments"):
                from exordos_core.network import routed

                source_rules = routed.expand_security_rules(port, source_rules)
            for source_rule in source_rules:
                item = {"direction": source_rule["direction"], "ethertype": "IPv4"}
                if source_rule["protocol"] != "any":
                    item["protocol"] = source_rule["protocol"]
                if source_rule.get("port"):
                    item.update(
                        port_range_min=source_rule["port"],
                        port_range_max=source_rule["port"],
                    )
                if source_rule.get("remote_ip"):
                    item["remote_ip_prefix"] = source_rule["remote_ip"]
                if source_rule.get("remote_group_id"):
                    item["remote_group_id"] = self.cloud.ensure_security_group(
                        self._security_group_id(source_rule["remote_group_id"]),
                        network=network,
                        index=self._inventory.groups if self._inventory else None,
                    ).id
                rules.append(item)
            synced[resource] = self.cloud.security_group(
                resource, rules, network=network,
                index=self._inventory.groups if self._inventory else None,
            ).id
            groups.append(synced[resource])
        if not groups:
            default = uuid.uuid5(self.network.uuid, "default-security")
            rules = (
                []
                if port.enforce_security_group
                else [
                    {
                        "direction": direction,
                        "ethertype": "IPv4",
                        "remote_ip_prefix": "0.0.0.0/0",
                    }
                    for direction in ("ingress", "egress")
                ]
            )
            if port.enforce_security_group:
                default = uuid.uuid5(self.network.uuid, "deny-security")
            if default not in synced:
                synced[default] = self.cloud.security_group(
                    default, rules, network=self.network.uuid,
                    index=self._inventory.groups if self._inventory else None,
                ).id
            groups.append(synced[default])
        return groups

    def _port_attributes(self, port):
        if not port.port_security and (
            port.enforce_security_group
            or catalog.PortSecurityGroup.objects.get_all(
                filters={"port": filters.EQ(port.uuid)}
            )
        ):
            raise ValueError("OpenStack security groups require port_security=true")
        return {
            "security_group_ids": self._security_groups(port) if port.port_security else [],
            "is_port_security_enabled": port.port_security,
        }

    def create_port(self, port):
        attributes = self._port_attributes(port)
        if port.ipv4:
            attributes["ip_address"] = str(port.ipv4)
        if port.mac:
            attributes["mac_address"] = port.mac
        external = self.cloud.ensure_port(
            port.uuid, self._subnet(port.subnet), **attributes
        )
        return self._port_model(external)

    def delete_port(self, port):
        external = self.cloud._find(
            self.cloud.ports(self._network()), "port", port.uuid
        )
        if external:
            for floating in self.cloud.api.network.ips(port_id=external.id):
                self.cloud._require(floating, "floating_ip")
                self.cloud.api.network.delete_ip(floating.id)
            self.cloud.delete_port(external)

    def _observed_port(self, resource):
        if self._inventory:
            return self._inventory.ports.get(resource)
        return self.cloud._find(self.cloud.ports(self._network()), "port", resource)

    def update_port(self, port):
        attributes = self._port_attributes(port)
        external = self._observed_port(port.uuid)
        if external is None:
            return self.create_port(port)
        external = self.cloud.api.network.update_port(external.id, **attributes)
        if self._inventory:
            self._inventory.ports[port.uuid] = external
        return self._port_model(external)

    def port_is_stale(self, port):
        external = self._observed_port(port.uuid)
        attributes = self._port_attributes(port)
        return (
            external is None
            or set(external.security_group_ids) != set(attributes["security_group_ids"])
            or external.is_port_security_enabled != port.port_security
        )
