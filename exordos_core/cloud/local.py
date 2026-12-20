# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

"""Manage an SDN-side link gateway through ordinary Core compute resources."""

import ipaddress
import uuid

from gcl_sdk.agents.universal.dm import models as ua
import netaddr
from restalchemy.dm import filters

from exordos_core.compute.dm import models as compute
from exordos_core.config.dm import models as config
from exordos_core.elements.dm import models as elements
from exordos_core.network import contracts

AGENT_NAME = "cloud-net-link"


def managed(endpoint):
    return endpoint.connection is None and "external_subnet" in endpoint.definition


def require_unmanaged(node):
    from restalchemy.storage import exceptions

    from exordos_core.cloud import links

    if node is None:
        return
    endpoint = links.CloudLinkEndpoint.objects.get_one_or_none(
        filters={"uuid": filters.EQ(getattr(node, "uuid", node))}
    )
    if endpoint is not None and managed(endpoint):
        raise exceptions.ConflictRecords(
            model="Node", msg="owned by a cloud link; change the link instead"
        )


def reserve(link, endpoint, remote_cidrs=()):
    if not managed(endpoint):
        return {
            "endpoint": endpoint.definition.get("endpoint"),
            "agent": endpoint.definition["agent"],
        }

    definition = endpoint.definition
    with contracts.atomic_session(compute.Node._get_engine(), None) as session:
        node = compute.Node.objects.get_one_or_none(
            filters={"uuid": filters.EQ(endpoint.uuid)}, session=session
        )
        if node is None:
            node = compute.Node.restore_from_simple_view(
                uuid=str(endpoint.uuid),
                project_id=str(link.project_id),
                name="cloud-link-" + endpoint.uuid.hex[:8],
                cores=definition["gateway_cores"],
                ram=definition["gateway_ram"],
                disk_spec={
                    "kind": "root_disk",
                    "size": definition["gateway_disk"],
                    "image": definition["gateway_image"],
                    "ephemeral": True,
                },
                default_network={
                    "subnet": str(endpoint.subnet),
                    "port_security": False,
                },
            )
            # Both gateway ports are reserved below, including managed subnets.
            node._insert_node(session=session)
        ports = compute.Port.objects.get_all(
            filters={"node": filters.EQ(endpoint.uuid)}, session=session
        )
        previous = link.state.get(str(endpoint.uuid), {})
        for index, subnet, suffix, security, address in [
            (0, endpoint.subnet, "private-port", False, previous.get("gateway_ip")),
            (
                1,
                uuid.UUID(definition["external_subnet"]),
                "external-port",
                True,
                previous.get("endpoint"),
            ),
        ]:
            if not any(port.index == index for port in ports):
                compute.Port.restore_from_simple_view(
                    uuid=str(uuid.uuid5(endpoint.uuid, suffix)),
                    project_id=str(link.project_id),
                    subnet=str(subnet),
                    node=str(endpoint.uuid),
                    owner_node=str(endpoint.uuid),
                    index=index,
                    port_security=security,
                    target_ipv4=address,
                ).insert(session=session)
    agent = uuid.uuid5(endpoint.uuid, AGENT_NAME)
    if (
        ua.UniversalAgent.objects.get_one_or_none(filters={"uuid": filters.EQ(agent)})
        is None
    ):
        ua.UniversalAgent(
            uuid=agent,
            node=endpoint.uuid,
            name=AGENT_NAME,
            capabilities={"capabilities": ["cloud_net_link"]},
            facts={"facts": []},
        ).insert()
    filename = "/etc/exordos_universal_agent/cloud-link.conf"
    identifier = uuid.uuid5(endpoint.uuid, "agent-config")
    if (
        config.Config.objects.get_one_or_none(filters={"uuid": filters.EQ(identifier)})
        is None
    ):
        config.Config.restore_from_simple_view(
            uuid=str(identifier),
            project_id=str(link.project_id),
            path=filename,
            mode="0600",
            target={"kind": "node", "node": str(endpoint.uuid)},
            body={
                "kind": "text",
                "content": "[universal_agent]\nuuid5_name = cloud-net-link\ncaps_drivers = OpenVPNCapabilityDriver\npayload_path = /var/lib/exordos/universal_agent/cloud-link-payload.json\n",
            },
        ).insert()
    identifier = uuid.uuid5(endpoint.uuid, "agent-service")
    if (
        elements.Service.objects.get_one_or_none(
            filters={"uuid": filters.EQ(identifier)}
        )
        is None
    ):
        elements.Service.restore_from_simple_view(
            uuid=str(identifier),
            project_id=str(link.project_id),
            name=AGENT_NAME,
            path="/usr/bin/exordos-universal-agent --config-file /etc/exordos_universal_agent/exordos_universal_agent.conf --config-file "
            + filename,
            target={"kind": "node", "node": str(endpoint.uuid)},
            service_type={"kind": "simple"},
            before=[
                {
                    "kind": "shell",
                    "command": "test -s "
                    + filename
                    + " && (command -v openvpn >/dev/null || (apt-get update && apt-get install -y openvpn iptables))",
                }
            ],
        ).insert()
    ports = compute.Port.objects.get_all(filters={"node": filters.EQ(endpoint.uuid)})
    addresses = {port.index: port.ipv4 for port in ports}
    if not addresses.get(0) or not addresses.get(1):
        raise ValueError("Local gateway ports are not ready")
    return {
        "agent": str(agent),
        "endpoint": str(addresses[1]),
        "gateway_ip": str(addresses[0]),
        "node_id": str(node.uuid),
    }


def boot(link, endpoint, state, bundle):
    if not managed(endpoint):
        return True
    node = compute.Node.objects.get_one_or_none(
        filters={"uuid": filters.EQ(endpoint.uuid)}
    )
    machines = compute.Machine.objects.get_all(filters={"node": filters.EQ(endpoint.uuid)})
    machine = machines[0] if len(machines) == 1 else None
    ready = bool(node and node.status == "ACTIVE" and machine and machine.status == "ACTIVE")
    if link.status == "ACTIVE" and (
        not ready or state.get("machine_id") != str(machine.uuid)
    ):
        link.observed(status="IN_PROGRESS")
    if machine:
        state["machine_id"] = str(machine.uuid)
    return ready


def fence(endpoint):
    if not managed(endpoint):
        return
    node = compute.Node.objects.get_one_or_none(
        filters={"uuid": filters.EQ(endpoint.uuid)}
    )
    if node:
        node.delete()


def remove(link, endpoint, actual):
    if not managed(endpoint):
        return not actual
    state = link.state.get(str(endpoint.uuid), {})
    if state.get("gateway_ip"):
        routes(endpoint, state, [])
    for model, suffix in [
        (elements.Service, "agent-service"),
        (config.Config, "agent-config"),
    ]:
        resource = model.objects.get_one_or_none(
            filters={"uuid": filters.EQ(uuid.uuid5(endpoint.uuid, suffix))}
        )
        if resource:
            resource.delete()
    fence(endpoint)
    # Core's normal builders own machine, disk and port teardown.
    if compute.Machine.objects.get_all(filters={"node": filters.EQ(endpoint.uuid)}):
        return False
    agent = ua.UniversalAgent.objects.get_one_or_none(
        filters={"uuid": filters.EQ(uuid.uuid5(endpoint.uuid, AGENT_NAME))}
    )
    if agent:
        agent.delete()
    return True


def gateway_routes(old, gateway, remote_cidrs):
    # Own all routes through the dedicated link gateway, preserve other next hops.
    routes = [r for r in old if r["nexthop"] != gateway]
    if any(
        ipaddress.IPv4Network(r["destination"]).overlaps(ipaddress.IPv4Network(cidr))
        for r in routes
        for cidr in remote_cidrs
        if r["destination"] != "0.0.0.0/0"
    ):
        raise ValueError("An existing subnet route conflicts with the cloud link")
    routes += [{"destination": c, "nexthop": gateway} for c in remote_cidrs]
    return routes


def routes(endpoint, state, remote_cidrs):
    if not managed(endpoint):
        return
    from exordos_core.network import subnet as network_subnet

    subnet = compute.Subnet.objects.get_one(
        filters={"uuid": filters.EQ(endpoint.subnet)}
    )
    if not remote_cidrs and subnet.status == "DELETING":
        return
    old = [
        {"destination": str(r["to"]), "nexthop": str(r["via"])}
        for r in network_subnet.effective_routers(subnet)
    ]
    routes = gateway_routes(old, state["gateway_ip"], remote_cidrs)
    if routes != old:
        subnet.routers = [
            {
                "to": netaddr.IPNetwork(r["destination"]),
                "via": netaddr.IPAddress(r["nexthop"]),
            }
            for r in routes
        ]
        subnet.update()
