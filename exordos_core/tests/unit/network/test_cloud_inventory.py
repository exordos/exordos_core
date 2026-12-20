#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

import contextlib
import types
from unittest import mock
import uuid

from gcl_sdk.cloud.drivers import openstack
import netaddr
import pytest

from exordos_core.network import routed
from exordos_core.network import service
from exordos_core.network.driver import cloud


@pytest.mark.parametrize("count", [1, 10, 100])
@pytest.mark.parametrize("drift", [False, True])
def test_network_inventory(count, drift):
    api = mock.Mock()
    provider = openstack.OpenStackDriver(
        types.SimpleNamespace(connection=uuid.uuid4()), connection=api
    )
    neutron = api.network
    network = types.SimpleNamespace(
        uuid=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="test",
        driver_spec={"driver": "cloud", "connection": provider.config.connection},
        driver_state={"network_id": "net"},
        owner_network=None,
    )
    neutron.networks.return_value = [
        mock.Mock(
            id="net", get={"description": provider.marker("network", network.uuid)}.get
        )
    ]
    subnet = mock.Mock(
        uuid=uuid.uuid4(),
        cidr=netaddr.IPNetwork("10.0.0.0/24"),
        dhcp=True,
        routers=[],
        dns_servers=[],
        next_server=None,
    )
    subnet.cast_to_base.return_value = subnet
    external = types.SimpleNamespace(
        id=str(uuid.uuid4()),
        network_id="net",
        cidr=str(subnet.cidr),
        is_dhcp_enabled=True,
        gateway_ip=None,
        dns_nameservers=[],
        host_routes=[],
        get={"description": provider.marker("subnet", subnet.uuid)}.get,
    )
    neutron.subnets.return_value = [external]
    neutron.get_subnet.return_value = external
    group = uuid.uuid5(network.uuid, "deny-security")
    neutron.security_groups.return_value = [
        types.SimpleNamespace(
            id="sg",
            get={
                "description": provider.marker(f"security_group:{network.uuid}", group)
            }.get,
        )
    ]
    neutron.security_group_rules.return_value = []
    ports = []
    targets = []
    for i in range(count):
        port = mock.Mock(
            uuid=uuid.uuid4(),
            node=uuid.uuid4(),
            source=str(i),
            ipv4=netaddr.IPAddress(f"10.0.0.{i + 2}"),
            mask=subnet.cidr.netmask,
            mac=f"fa:16:3e:00:00:{i:02x}",
            status="ACTIVE",
            port_security=True,
            enforce_security_group=True,
        )
        port.cast_to_base.return_value = port
        targets.append(port)
        ports.append(
            types.SimpleNamespace(
                id=port.source,
                mac_address=port.mac,
                security_group_ids=["sg"],
                is_port_security_enabled=True,
                fixed_ips=[dict(subnet_id=external.id, ip_address=str(port.ipv4))],
                get={"description": provider.marker("port", port.uuid)}.get,
            )
        )
    neutron.ports.return_value = ports
    by_id = {p.id: p for p in ports}

    def update_port(identifier, **attrs):
        observed = by_id[identifier]
        vars(observed).update(attrs)
        return observed

    neutron.update_port.side_effect = update_port
    if drift:
        for observed in ports:
            observed.security_group_ids = []
    with (
        mock.patch.object(cloud.cloud_models, "connection") as config,
        mock.patch.object(
            cloud.locking,
            "provider_lock",
            side_effect=lambda _: contextlib.nullcontext(),
        ),
        mock.patch.object(cloud.models.Network, "objects") as networks,
        mock.patch.object(cloud.cloud_links, "endpoints_for_subnet", return_value=[]),
        mock.patch.object(cloud.reservations, "desired", return_value=set()),
        mock.patch.object(cloud.catalog.PortSecurityGroup, "objects") as bindings,
        mock.patch.object(routed, "router_id", return_value=None),
    ):
        networks.get_one.return_value = network
        config.return_value.load_driver.return_value = provider
        bindings.get_all.return_value = []
        driver = cloud.CloudNetworkDriver(network)
        worker = service.NetworkService()
        for writes in (count if drift else 0, 0):
            neutron.reset_mock()
            with driver.reconcile():
                worker._actualize_network(driver, {subnet: targets})
            neutron.ports.assert_called_once_with(network_id="net")
            neutron.subnets.assert_called_once_with(network_id="net")
            neutron.security_groups.assert_called_once_with()
            neutron.security_group_rules.assert_called_once_with(security_group_id="sg")
            assert neutron.update_port.call_count == writes
            assert len(neutron.method_calls) == 5 + writes
            assert all(p.security_group_ids == ["sg"] for p in ports)


def test_remote_core_reuses_port_list_and_shared_group():
    from exordos_core.network.driver import core

    driver = object.__new__(core.CoreNetworkDriver)
    driver.network = types.SimpleNamespace(uuid=uuid.uuid4(), owner_network=None)
    driver.cloud = mock.Mock()
    driver.bind = mock.Mock()
    driver._network = mock.Mock()
    subnet = types.SimpleNamespace(uuid=uuid.uuid4())
    external = dict(uuid=str(uuid.uuid4()), cidr="10.0.0.0/24")
    group = uuid.uuid4()
    ports = [
        dict(
            uuid=str(uuid.uuid4()),
            subnet=external["uuid"],
            security_groups=["sg"],
            port_security=True,
            enforce_security_group=False,
        )
        for _ in range(10)
    ]
    driver.cloud.list.return_value = ports
    driver.cloud.identity.side_effect = lambda kind, obj: uuid.UUID(obj["uuid"])
    driver.cloud.get.return_value = external
    driver.cloud.client.get.return_value = external
    driver.cloud.ensure.return_value = {"uuid": "sg"}
    driver.cloud.client.filter.return_value = []
    driver.network.project_id = uuid.uuid4()
    with (
        mock.patch.object(
            core.locking, "provider_lock", return_value=contextlib.nullcontext()
        ),
        mock.patch.object(core.models.Network, "objects"),
        mock.patch.object(cloud.cloud_links, "endpoints_for_subnet", return_value=[]),
        mock.patch.object(core.catalog.PortSecurityGroup, "objects") as bindings,
        mock.patch.object(core.catalog.SecurityGroup, "objects") as groups,
        mock.patch.object(core.catalog.SecurityGroupRule, "objects") as rules,
    ):
        bindings.get_all.return_value = [types.SimpleNamespace(security_group=group)]
        groups.get_one.return_value = types.SimpleNamespace(uuid=group)
        rules.get_all.return_value = []
        with driver.reconcile():
            listed = driver.list_ports(subnet)
            assert len(listed) == len(ports)
            driver.cloud.get.side_effect = lambda kind, identity: next(
                p for p in ports if p["uuid"] == str(identity)
            )
            for port in listed:
                target = types.SimpleNamespace(
                    uuid=port.uuid, port_security=True, enforce_security_group=False
                )
                assert not driver.port_is_stale(target)
        driver.cloud.client.get.assert_not_called()
        driver.cloud.get.assert_called_once_with("subnet", subnet.uuid)
        driver.cloud.ensure.assert_called_once()
        driver.cloud.client.filter.assert_called_once()


def test_shared_catalog_group_is_synced_once_and_refreshed_next_pass():
    from exordos_core.tests.unit.network import test_cloud_security_groups

    provider = object.__new__(openstack.OpenStackDriver)
    provider.config = types.SimpleNamespace(connection=uuid.uuid4())
    neutron = test_cloud_security_groups.Neutron()
    provider.api = types.SimpleNamespace(network=neutron)
    neutron.ports = mock.Mock(return_value=[])
    neutron.security_groups = mock.Mock(wraps=neutron.security_groups)
    neutron.security_group_rules = mock.Mock(wraps=neutron.security_group_rules)
    provider.subnets = mock.Mock(return_value=[])
    driver = object.__new__(cloud.CloudNetworkDriver)
    driver.network = types.SimpleNamespace(
        uuid=uuid.uuid4(), owner_network=None, driver_state={}
    )
    driver.cloud = provider
    driver.bind = mock.Mock()
    driver._network = mock.Mock()
    group = uuid.uuid4()
    rule = {
        "direction": "ingress",
        "protocol": "tcp",
        "port": 443,
        "remote_group_id": str(group),
    }
    with (
        mock.patch.object(
            cloud.locking,
            "provider_lock",
            side_effect=lambda _: contextlib.nullcontext(),
        ),
        mock.patch.object(cloud.models.Network, "objects") as networks,
        mock.patch.object(routed, "owner", return_value=None),
        mock.patch.object(cloud.catalog.PortSecurityGroup, "objects") as bindings,
        mock.patch.object(cloud.catalog.SecurityGroup, "objects") as groups,
        mock.patch.object(cloud.catalog.SecurityGroupRule, "objects") as rules,
    ):
        networks.get_one.return_value = driver.network
        bindings.get_all.return_value = [types.SimpleNamespace(security_group=group)]
        groups.get_one.return_value = types.SimpleNamespace(uuid=group)
        rules.get_all.return_value = [types.SimpleNamespace(dump_to_simple_view=lambda: rule)]
        for iteration in (1, 2):
            with driver.reconcile():
                for _ in range(10):
                    assert driver._security_groups(
                        types.SimpleNamespace(uuid=uuid.uuid4(), subnet=uuid.uuid4())
                    ) == ["sg-1"]
            assert neutron.security_groups.call_count == iteration
            assert neutron.security_group_rules.call_count == iteration
            assert len(neutron.groups) == len(neutron.rules) == 1
            assert neutron.rules[0].remote_group_id == "sg-1"
            neutron.rules.clear()


def test_duplicate_port_marker_aborts_inventory():
    provider = object.__new__(openstack.OpenStackDriver)
    provider.config = types.SimpleNamespace(connection=uuid.uuid4())
    provider.api = mock.Mock()
    provider.subnets = mock.Mock(return_value=[])
    marker = provider.marker("port", uuid.uuid4())
    provider.api.network.ports.return_value = [
        types.SimpleNamespace(
            id=str(uuid.uuid4()), fixed_ips=[], get={"description": marker}.get
        )
        for _ in range(2)
    ]
    with pytest.raises(RuntimeError, match="Duplicate managed port"):
        cloud._Inventory(provider, types.SimpleNamespace(id="net"), uuid.uuid4())


def test_remote_core_reuses_network_and_subnets():
    from exordos_core.network.driver import core

    driver = object.__new__(core.CoreNetworkDriver)
    driver.network = types.SimpleNamespace(
        uuid=uuid.uuid4(), owner_network=None, project_id=uuid.uuid4()
    )
    driver.cloud = mock.Mock()
    driver.bind = mock.Mock()
    driver._network = mock.Mock(return_value={"uuid": "net"})
    subnet = types.SimpleNamespace(
        uuid=uuid.uuid4(), status="ACTIVE", dhcp=True, dns_servers=[]
    )
    external = dict(
        uuid=str(uuid.uuid4()),
        cidr="10.0.0.0/24",
        status="ACTIVE",
        dhcp=True,
        dns_servers=[],
        routers=[],
    )
    driver.cloud.identity.return_value = subnet.uuid
    driver.cloud.list.side_effect = lambda kind, **kw: (
        [external] if kind == "subnet" else []
    )
    driver.cloud.get.return_value = external
    with (
        mock.patch.object(
            core.locking, "provider_lock", return_value=contextlib.nullcontext()
        ),
        mock.patch.object(core.models.Network, "objects"),
        mock.patch.object(core, "_routers", return_value=[]),
        mock.patch.object(core.reservations, "desired", return_value=set()),
        mock.patch.object(core.reservations, "core"),
        mock.patch.object(cloud.cloud_links, "endpoints_for_subnet", return_value=[]),
        driver.reconcile(),
    ):
        assert len(driver.list_subnets()) == 1
        driver.refresh_generated(subnet)
        assert not driver.list_ports(subnet)
        driver.sync_reservations(subnet)
    driver.cloud.get.assert_not_called()
    driver.cloud.update.assert_not_called()


def test_openstack_session_survives_inventory_refresh_but_not_rotation():
    spec = mock.Mock(KIND="openstack")
    spec.dump_to_simple_view.return_value = {"auth": {"password": "first"}}
    pool = types.SimpleNamespace(
        uuid=uuid.uuid4(), project_id=uuid.uuid4(), driver_spec=spec,
        driver_state={"project_id": "one"}, load_driver=mock.Mock(side_effect=object),
    )
    with openstack.network_inventory():
        first = cloud.cloud_models.provider(pool)
    with openstack.network_inventory():
        assert cloud.cloud_models.provider(pool) is first
        spec.dump_to_simple_view.return_value["auth"]["password"] = "second"
        second = cloud.cloud_models.provider(pool)
        assert second is not first
        pool.driver_state["project_id"] = "two"
        assert cloud.cloud_models.provider(pool) is not second
    assert pool.load_driver.call_count == 3
