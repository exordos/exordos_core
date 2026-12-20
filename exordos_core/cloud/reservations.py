#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

"""Mirror catalog reservations before asking provider IPAM for guest addresses."""

import uuid

from restalchemy.dm import filters

from exordos_core.cloud import links
from exordos_core.user_api.network.dm import models as catalog


def desired(subnet):
    # The gateway's own port already holds its address at the provider.
    gateways = {endpoint.uuid for endpoint in links.endpoints_for_subnet(subnet)}
    return {
        row.address
        for row in catalog.Address.objects.get_all(
            filters={"subnet": filters.EQ(subnet), "kind": filters.EQ("reservation")}
        )
        if row.uuid not in gateways
    }


def neutron(cloud, external, addresses, *, ports=None):
    # A separate marker keeps these detached ports out of workload cleanup.
    network = cloud.api.network
    missing = set(addresses)
    if ports is None:
        ports = network.ports(network_id=external.network_id)
    for port in ports:
        identity = cloud.identity(port, "reservation")
        if identity is None or len(port.fixed_ips) != 1:
            continue
        fixed = port.fixed_ips[0]
        if fixed["subnet_id"] != external.id:
            continue
        address = fixed["ip_address"]
        if port.device_id or identity != uuid.uuid5(uuid.UUID(external.id), address):
            continue
        if address in addresses:
            missing.discard(address)
        else:
            network.delete_port(port.id, ignore_missing=True)
    for address in sorted(missing):
        identity = uuid.uuid5(uuid.UUID(external.id), address)
        network.create_port(
            network_id=external.network_id,
            description=cloud.marker("reservation", identity),
            fixed_ips=[{"subnet_id": external.id, "ip_address": address}],
            security_group_ids=[],
            is_admin_state_up=False,
        )


def core(cloud, external, addresses):
    # Address has no description field. Its UUID scopes ownership to this
    # connection, provider subnet and IP, even after the local row is gone.
    path = "/v1/network/catalog/addresses/"
    subnet = external["uuid"]
    scope = {"subnet": subnet, "project_id": cloud.project, "kind": "reservation"}
    missing = set(addresses)
    obsolete = []
    marker = None
    while True:
        page = cloud.client.filter(
            path, **scope, page_limit=100, **({"page_marker": marker} if marker else {})
        )
        for row in page:
            if any(row[key] != value for key, value in scope.items()):
                continue
            address = row["address"]
            identity = cloud.resource_id("reservation", f"{subnet}:{address}")
            if row["uuid"] != str(identity):
                continue
            if address in addresses:
                missing.discard(address)
            else:
                obsolete.append(identity)
        if len(page) < 100:
            break
        if page[-1]["uuid"] == marker:
            raise ValueError("Remote reservation pagination did not advance")
        marker = page[-1]["uuid"]
    for identity in obsolete:
        cloud.client.delete(path, identity)
    for address in sorted(missing):
        identity = cloud.resource_id("reservation", f"{subnet}:{address}")
        cloud.client.create(path, {**scope, "uuid": str(identity), "address": address})
