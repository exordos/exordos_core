# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

"""Manage OpenStack gateways for cloud network links."""

import functools
import uuid

from gcl_sdk.agents.universal.dm import models as ua
from gcl_sdk.cloud import openvpn
from restalchemy.dm import filters

from exordos_core.cloud import bootstrap
from exordos_core.cloud import local
from exordos_core.cloud import reservations
from exordos_core.compute.dm import models as compute
from exordos_core.user_api.network.dm import models as catalog


class OpenStackGateway:
    def __init__(self, cloud):
        self.cloud = cloud
        self._reserved = {}

    @functools.cached_property
    def _groups(self):
        return self.cloud.security_group_index(None)

    def _subnet(self, endpoint):
        cloud = self.cloud
        subnet = compute.Subnet.objects.get_one(
            filters={"uuid": filters.EQ(endpoint.subnet)}
        )
        from exordos_core.network import routed

        external = cloud.network(routed.provider_id(subnet.network, subnet.connection))
        remote = (
            cloud._find(cloud.subnets(external), "subnet", subnet.uuid)
            if external
            else None
        )
        return subnet, remote

    def reserve(self, link, endpoint, remote_cidrs):
        cloud = self.cloud
        subnet, provider_subnet = self._subnet(endpoint)
        if provider_subnet is None:
            raise ValueError("Cloud subnet is not ready")
        if addresses := reservations.desired(endpoint.subnet):
            reservations.neutron(cloud, provider_subnet, addresses)
        transport = link.transport
        rules = [
            {
                "direction": "ingress",
                "ethertype": "IPv4",
                "protocol": transport["protocol"],
                "port_range_min": transport["port"],
                "port_range_max": transport["port"],
                "remote_ip_prefix": "0.0.0.0/0",
            },
            {
                "direction": "ingress",
                "ethertype": "IPv4",
                "remote_ip_prefix": str(subnet.cidr),
            },
            {
                "direction": "egress",
                "ethertype": "IPv4",
                "remote_ip_prefix": "0.0.0.0/0",
            },
        ]
        if endpoint.definition.get("role") == "client":
            rules = rules[1:]
        group = cloud.security_group(endpoint.uuid, rules, index=self._groups)
        port = cloud.ensure_port(
            endpoint.uuid,
            provider_subnet,
            security_group_ids=[group.id],
            allowed_address_pairs=[{"ip_address": c} for c in remote_cidrs],
        )
        self._reserved[endpoint.uuid] = provider_subnet, port
        assigned = port.fixed_ips[0]["ip_address"]
        reservation = catalog.Address.objects.get_one_or_none(
            filters={"uuid": filters.EQ(endpoint.uuid)}
        )
        if reservation and reservation.address != assigned:
            reservation.delete()
            reservation = None
        if reservation is None:
            catalog.Address(
                uuid=endpoint.uuid,
                subnet=subnet.uuid,
                project_id=link.project_id,
                kind="reservation",
                address=assigned,
            ).insert(provider_locked=True)
        if sorted(p["ip_address"] for p in port.allowed_address_pairs or []) != sorted(
            remote_cidrs
        ):
            cloud.api.network.update_port(
                port.id, allowed_address_pairs=[{"ip_address": c} for c in remote_cidrs]
            )
        floating = None
        if endpoint.definition.get("role") != "client":
            floating = cloud.ensure_floating_ip(
                port, endpoint.definition["external_network"]
            )
        return {
            "endpoint": floating.floating_ip_address if floating is not None else None,
            "gateway_ip": assigned,
            "port_id": port.id,
            "agent": str(endpoint.uuid),
        }

    def routes(self, endpoint, state, remote_cidrs):
        if getattr(endpoint, "uuid", None) in self._reserved:
            subnet, _ = self._reserved[endpoint.uuid]
        else:
            _, subnet = self._subnet(endpoint)
        old = list(subnet.host_routes or [])
        routes = local.gateway_routes(old, state["gateway_ip"], remote_cidrs)
        if routes != old:
            self.cloud.api.network.update_subnet(subnet.id, host_routes=routes)

    def boot(self, link, endpoint, state, bundle):
        cloud = self.cloud
        server = cloud.server(
            endpoint.uuid, uuid.uuid5(endpoint.connection, "network-gateways")
        )
        recovering = link.recovery.get(str(endpoint.uuid))
        if link.status == "ACTIVE" and (
            server is None or server.id != state.get("server_id")
            or server.status != "ACTIVE" or recovering
        ):
            link.observed(status="IN_PROGRESS")
        if server and (recovering == server.id or server.status in {"ERROR", "SHUTOFF"}):
            cloud.delete_server(server)
            return False
        if server is None:
            for actual in ua.Resource.objects.get_all(
                filters={
                    "uuid": filters.EQ(endpoint.uuid),
                    "kind": filters.EQ("cloud_net_link"),
                }
            ):
                actual.delete()
            _, port = self._reserved[endpoint.uuid]
            agent_data = bootstrap.gateway_agent_data(endpoint.uuid)
            server = cloud.ensure_server(
                endpoint.uuid,
                name="exordos-gateway-" + endpoint.uuid.hex[:8],
                pool=uuid.uuid5(endpoint.connection, "network-gateways"),
                project=link.project_id,
                cores=endpoint.definition["gateway_cores"],
                ram=endpoint.definition["gateway_ram"],
                image=endpoint.definition["gateway_image"],
                ports=[port],
                user_data=openvpn.bootstrap_user_data(endpoint.uuid, bundle, agent_data),
            )
        state["server_id"] = server.id
        if recovering and server.id != recovering:
            link.complete_recovery(endpoint.uuid, recovering)
        return server.status == "ACTIVE"

    def fence(self, endpoint):
        server = self.cloud.server(
            endpoint.uuid, uuid.uuid5(endpoint.connection, "network-gateways")
        )
        if server:
            self.cloud.delete_server(server)
        return bool(server)

    def remove(self, link, endpoint, actual):
        if self.fence(endpoint):
            return False
        cloud = self.cloud
        _, provider_subnet = self._subnet(endpoint)
        port = cloud._find(cloud.api.network.ports(), "port", endpoint.uuid)
        if port:
            if provider_subnet:
                routes = [
                    r
                    for r in provider_subnet.host_routes or []
                    if r["nexthop"] != port.fixed_ips[0]["ip_address"]
                ]
                cloud.api.network.update_subnet(provider_subnet.id, host_routes=routes)
            for floating in cloud.api.network.ips(port_id=port.id):
                cloud._require(floating, "floating_ip")
                cloud.api.network.delete_ip(floating.id)
            cloud.delete_port(port)
        group = cloud._find(
            cloud.api.network.security_groups(), "security_group", endpoint.uuid
        )
        if group:
            cloud.api.network.delete_security_group(group.id)
        for model in [catalog.Address, ua.UniversalAgent, ua.NodeEncryptionKey]:
            for obj in model.objects.get_all(
                filters={"uuid": filters.EQ(endpoint.uuid)}
            ):
                obj.delete()
        return True
