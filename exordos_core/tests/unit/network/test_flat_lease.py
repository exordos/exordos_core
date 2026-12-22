# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

import collections
from unittest import mock
import uuid

import netaddr
import pytest

from exordos_core.compute.dm import models
from exordos_core.network import service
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


def test_flat_refresh_never_advertises_an_existing_lease(monkeypatch, tmp_path):
    context = flat.DHCPContext.get_empty_ctx()
    driver = object.__new__(flat.FlatBridgeNetworkDriver)
    driver._dhcp_cfg_path = tmp_path / "test"
    driver._dhcp_cfg_path.touch()
    rendered = []
    monkeypatch.setattr(driver, "_load_ctx", lambda: context)
    monkeypatch.setattr(
        driver,
        "_apply_cfg",
        lambda ctx: rendered.append(isc.dhcp_config(ctx.subnet_map)),
    )
    subnet = models.Subnet(
        project_id=uuid.uuid4(),
        network=uuid.uuid4(),
        cidr=netaddr.IPNetwork("192.0.2.0/24"),
        routers=None,
        dns_servers=None,
    )
    port = models.Port(
        project_id=subnet.project_id,
        subnet=subnet.uuid,
        node=uuid.uuid4(),
        mac="52:54:00:ab:cd:ef",
        ipv4=subnet.cidr[1],
    )
    driver.create_subnet_with_ports(subnet, [port])
    driver.update_subnet(subnet)
    # An option refresh may race recovery of a missing target lease.
    context.port_map[subnet.uuid].clear()
    actual = mock.Mock(uuid=subnet.uuid, cidr=subnet.cidr, routers=[])
    target = mock.Mock(uuid=subnet.uuid, cidr=subnet.cidr, routers=None)
    target.cast_to_base.return_value = subnet
    lease = mock.Mock(uuid=port.uuid, node=port.node, ipv4=port.ipv4, mask=port.mask)
    lease.cast_to_base.return_value = port
    service.NetworkService._actualize_subnet(None, driver, actual, target, [lease])
    assert len(rendered) == 3
    for config in rendered:
        assert "fixed-address 192.0.2.1;" in config
        assert "option routers" not in config
        assert "option domain-name-servers" not in config

    # The on-disk configuration changed after discovery.
    monkeypatch.setattr(driver, "_load_ctx", flat.DHCPContext.get_empty_ctx)
    with pytest.raises(flat.InvalidDhcpCtx):
        driver.update_subnet(subnet)
    assert len(rendered) == 3


def test_removed_discovery_pool_waits_for_last_lease(tmp_path, monkeypatch):
    cfg = tmp_path / "dhcpd.conf"
    cfg.touch()
    network = mock.Mock(driver_spec={"driver": "flat_bridge", "dhcp_cfg": str(cfg)})
    driver = flat.FlatBridgeNetworkDriver(network)
    monkeypatch.setattr(driver, "_reload_dhcp_service", lambda: None)
    subnet = models.Subnet(
        project_id=uuid.uuid4(),
        network=uuid.uuid4(),
        cidr=netaddr.IPNetwork("192.0.2.0/24"),
        ip_discovery_range=netaddr.IPRange("192.0.2.1", "192.0.2.10"),
        routers=None,
        dns_servers=None,
    )
    subnet.routers = None
    subnet.dns_servers = None
    driver.create_subnet(subnet)
    subnet.ip_discovery_range = None
    with mock.patch("time.time", return_value=1000):
        driver.update_subnet(subnet)
    assert "range 192" not in cfg.read_text()
    with mock.patch("time.time", return_value=1899):
        driver.list_subnets()
        assert "option routers" not in cfg.read_text()
        assert "option domain-name-servers" not in cfg.read_text()
    with mock.patch("time.time", return_value=1901):
        driver.list_subnets()
        assert "option routers 192.0.2.1;" in cfg.read_text()

    driver.list_subnets()
    other = flat.FlatBridgeNetworkDriver(network)
    monkeypatch.setattr(other, "_reload_dhcp_service", lambda: None)
    other.create_port(
        models.Port(
            project_id=subnet.project_id,
            subnet=subnet.uuid,
            node=uuid.uuid4(),
            mac="52:54:00:ab:cd:ef",
            ipv4=subnet.cidr[1],
        )
    )
    with pytest.raises(flat.InvalidDhcpCtx):
        driver.update_subnet_with_ports(subnet, [])
    assert "fixed-address 192.0.2.1;" in cfg.read_text()
