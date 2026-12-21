# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

import collections
import uuid

import netaddr

from exordos_core.compute.dm import models
from exordos_core.network.dhcp import isc
from exordos_core.network.driver import flat


def test_flat_lease_survives_dhcp_context_reload(tmp_path):
    project = uuid.uuid4()
    subnet = models.Subnet(
        project_id=project,
        network=uuid.uuid4(),
        cidr=netaddr.IPNetwork("192.0.2.0/24"),
        next_server="192.0.2.2",
        dns_servers=["192.0.2.53"],
        routers=[
            {"to": netaddr.IPNetwork(to), "via": netaddr.IPAddress(via)}
            for to, via in [
                ("0.0.0.0/0", "192.0.2.1"),
                ("198.51.100.0/24", "192.0.2.3"),
            ]
        ],
    )
    port = models.Port(
        project_id=project,
        subnet=subnet.uuid,
        node=uuid.uuid4(),
        machine=uuid.uuid4(),
        source="br-flat",
        mac="52:54:00:ab:cd:ef",
        ipv4=netaddr.IPAddress("192.0.2.10"),
        status="ACTIVE",
    )
    context = flat.DHCPContext(
        "lease", [subnet], collections.defaultdict(list, {subnet.uuid: [port]})
    )
    path = str(tmp_path / "dhcp.json")
    context.save_ctx(path)
    restored = flat.DHCPContext.load_ctx(path)
    (lease,) = restored.port_map[subnet.uuid]
    assert lease.uuid == port.uuid
    assert lease.node == port.node
    assert lease.machine == port.machine
    assert lease.source == "br-flat"
    assert lease.status == "ACTIVE"
    rendered = isc.dhcp_config(restored.subnet_map)
    assert rendered == isc.dhcp_config(context.subnet_map)
    assert f"host P_{port.uuid} " in rendered
    assert "hardware ethernet 52:54:00:ab:cd:ef;" in rendered
    assert "fixed-address 192.0.2.10;" in rendered
    assert "next-server 192.0.2.2;" in rendered
    assert "option domain-name-servers 192.0.2.53;" in rendered
    assert "option routers 192.0.2.1;" in rendered
    assert "24, 198,51,100, 192,0,2,3, 0, 192,0,2,1;" in rendered
