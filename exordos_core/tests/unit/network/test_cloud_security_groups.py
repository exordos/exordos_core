# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import types
from unittest import mock
import uuid

from gcl_sdk.cloud.drivers import openstack
import pytest

from exordos_core.compute.dm import models
from exordos_core.network import routed
from exordos_core.network.driver import cloud
from exordos_core.user_api.network.dm import models as catalog


class ProviderObject(dict):
    def __getattr__(self, name):
        return self[name]


class Neutron:
    def __init__(self):
        self.groups = []
        self.rules = []
        self.sequence = 0

    def security_groups(self):
        return self.groups

    def create_security_group(self, **values):
        self.sequence += 1
        group = ProviderObject(id=f"sg-{self.sequence}", **values)
        self.groups.append(group)
        return group

    def security_group_rules(self, security_group_id):
        return [r for r in self.rules if r.security_group_id == security_group_id]

    def create_security_group_rule(self, **values):
        self.sequence += 1
        rule = ProviderObject(id=f"rule-{self.sequence}", **values)
        self.rules.append(rule)
        return rule

    def delete_security_group_rule(self, identifier):
        self.rules = [r for r in self.rules if r.id != identifier]


@pytest.fixture
def topology(monkeypatch):
    provider = openstack.OpenStackDriver.__new__(openstack.OpenStackDriver)
    provider.config = types.SimpleNamespace(connection=uuid.uuid4())
    provider.api = types.SimpleNamespace(network=Neutron())
    group = types.SimpleNamespace(uuid=uuid.uuid4())
    roots = [types.SimpleNamespace(uuid=uuid.uuid4()) for _ in range(2)]
    segments = [
        types.SimpleNamespace(uuid=uuid.uuid4(), logical_network=root.uuid) for root in roots
    ]
    ports = [
        types.SimpleNamespace(uuid=uuid.uuid4(), subnet=segment.uuid, ipv4=f"10.{i}.0.10")
        for i, segment in enumerate(segments, 1)
    ]
    members = [
        types.SimpleNamespace(port=port.uuid, security_group=group.uuid) for port in ports
    ]
    source = {
        "direction": "ingress",
        "protocol": "tcp",
        "port": 5432,
        "remote_group_id": str(group.uuid),
    }
    for cls in (
        catalog.PortSecurityGroup,
        catalog.SecurityGroup,
        catalog.SecurityGroupRule,
        models.Network,
        models.Port,
    ):
        monkeypatch.setattr(cls, "objects", mock.Mock())
    catalog.PortSecurityGroup.objects.get_all.side_effect = lambda filters: (
        [m for m in members if m.port == filters["port"].value]
        if "port" in filters
        else members
    )
    catalog.SecurityGroup.objects.get_one.return_value = group
    catalog.SecurityGroupRule.objects.get_all.return_value = [
        types.SimpleNamespace(dump_to_simple_view=lambda: source)
    ]
    models.Network.objects.get_one.side_effect = lambda filters: next(
        root for root in roots if root.uuid == filters["uuid"].value
    )
    models.Port.objects.get_all.return_value = ports
    monkeypatch.setattr(
        routed,
        "owner",
        lambda *, subnet: next(
            segment for segment in segments if segment.uuid == subnet
        ),
    )
    monkeypatch.setattr(
        routed,
        "parts",
        lambda root: [segment for segment in segments if segment.logical_network == root.uuid],
    )
    drivers = []
    for root in roots:
        driver = cloud.CloudNetworkDriver.__new__(cloud.CloudNetworkDriver)
        driver.network = types.SimpleNamespace(
            uuid=uuid.uuid4(), owner_network=root.uuid, driver_state={}
        )
        driver.cloud = provider
        drivers.append(driver)
    return drivers, ports, provider.api.network


def test_shared_catalog_group_keeps_both_networks_rules_after_repeated_reconcile(
    topology,
):
    drivers, ports, neutron = topology
    first = drivers[0]._security_groups(ports[0])
    second = drivers[1]._security_groups(ports[1])
    assert first != second
    for _ in range(3):
        assert drivers[0]._security_groups(ports[0]) == first
        assert drivers[1]._security_groups(ports[1]) == second
        assert [r.remote_ip_prefix for r in neutron.security_group_rules(first[0])] == [
            "10.1.0.10/32"
        ]
        assert [
            r.remote_ip_prefix for r in neutron.security_group_rules(second[0])
        ] == ["10.2.0.10/32"]
    assert len(neutron.groups) == 2
    assert len(neutron.rules) == 2


def test_remote_group_reference_uses_same_network_scope(topology, monkeypatch):
    drivers, ports, neutron = topology
    monkeypatch.setattr(routed, "owner", lambda **kwargs: None)
    # Legacy cloud rules retain provider remote_group_id instead of CIDR expansion.
    for driver in drivers:
        driver.network.owner_network = None
    groups = [driver._security_groups(port)[0] for driver, port in zip(drivers, ports, strict=True)]
    assert groups[0] != groups[1]
    for group in groups:
        assert neutron.security_group_rules(group)[0].remote_group_id == group


def test_cloud_segments_of_one_logical_network_share_provider_group(topology):
    drivers, ports, neutron = topology
    drivers[1].network.owner_network = drivers[0].network.owner_network
    assert drivers[0]._security_groups(ports[0]) == drivers[1]._security_groups(
        ports[0]
    )
    assert len(neutron.groups) == 1


@pytest.mark.parametrize("binding,enforce", [(False, True), (True, False)])
@pytest.mark.parametrize("operation", ["create_port", "update_port"])
def test_openstack_rejects_security_groups_without_port_security(monkeypatch, binding, enforce, operation):
    driver = cloud.CloudNetworkDriver.__new__(cloud.CloudNetworkDriver)
    driver.cloud = mock.Mock()
    monkeypatch.setattr(catalog.PortSecurityGroup, "objects", mock.Mock())
    catalog.PortSecurityGroup.objects.get_all.return_value = [object()] if binding else []
    port = types.SimpleNamespace(uuid=uuid.uuid4(), port_security=False, enforce_security_group=enforce)
    with pytest.raises(ValueError, match="port_security=true"):
        getattr(driver, operation)(port)
    driver.cloud.ensure_port.assert_not_called()
    driver.cloud.api.network.update_port.assert_not_called()


@pytest.mark.parametrize("kind,expected", [("core", False), ("openstack", True)])
def test_native_pair_requires_a_provider_that_creates_shared_routers(monkeypatch, kind, expected):
    from exordos_core.cloud import models as cloud_models

    root = types.SimpleNamespace(uuid=uuid.uuid4(), connectivity={})
    ref = str(uuid.uuid4())
    members = [types.SimpleNamespace(uuid=uuid.uuid4(), network=uuid.uuid4(),
               gateway={"gateway_image": "image", "external_network": "net"}) for _ in range(2)]
    networks = {m.network: types.SimpleNamespace(owner_network=root.uuid,
        driver_spec={"driver": "cloud", "connection": ref}) for m in members}
    monkeypatch.setattr(routed, "backing_networks", lambda *args: networks)
    provider = mock.Mock(return_value=types.SimpleNamespace(driver_spec=types.SimpleNamespace(KIND=kind)))
    monkeypatch.setattr(cloud_models, "connection", provider)
    endpoints, native = routed.topology(routed.sites(root, members))
    assert bool(native) is expected
    assert bool(endpoints) is not expected
    provider.assert_called_once()


def test_standalone_cleanup_retries_after_network_disappeared(topology):
    drivers, ports, neutron = topology
    for driver in drivers:
        driver.network.owner_network = None
    own, other = [
        driver._security_groups(port)[0]
        for driver, port in zip(drivers, ports, strict=True)
    ]
    default = drivers[0]._security_groups(types.SimpleNamespace(
        uuid=uuid.uuid4(), enforce_security_group=False,
    ))[0]
    foreign = neutron.create_security_group(description="operator")
    neutron.networks = lambda: []
    neutron.delete_security_group = mock.Mock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        drivers[0].delete_network()

    def delete(identifier):
        assert identifier in (own, default)
        assert not any(
            r.get("remote_group_id") for r in neutron.security_group_rules(identifier)
        )
        neutron.groups = [group for group in neutron.groups if group.id != identifier]

    neutron.delete_security_group.side_effect = delete
    drivers[0].delete_network()
    drivers[0].delete_network()
    assert {group.id for group in neutron.groups} == {other, foreign.id}
    assert neutron.security_group_rules(other)
