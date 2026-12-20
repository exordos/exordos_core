#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

import types
from unittest import mock
import uuid

from bazooka import exceptions
from gcl_sdk.cloud.drivers import core
from gcl_sdk.cloud.drivers import openstack
import netaddr
import pytest
from restalchemy.dm import filters
from restalchemy.storage import exceptions as storage_exc

from exordos_core.compute.dm import models
from exordos_core.network import service
from exordos_core.network.driver import cloud
from exordos_core.network.driver import core as remote
from exordos_core.tests.functional.restapi.compute import test_cloud_api as api
from exordos_core.tests.functional.restapi.network import (
    test_sdn_contract_api as contract,
)
from exordos_core.tests.functional.restapi.network import (
    test_subnet_placement as placement,
)

client = api.client

ADDRESSES = ("network", "catalog", "addresses")


@pytest.fixture
def reserved(client):
    network = api.network(client, api.connection(client))
    subnet = contract.create(
        client, ("network", "subnets"), network=network["uuid"], cidr="10.244.0.0/23"
    )
    address = contract.create(
        client,
        ADDRESSES,
        subnet=subnet["uuid"],
        kind="reservation",
        address="10.244.0.10",
    )
    return models.Subnet.objects.get_one(
        filters={"uuid": filters.EQ(subnet["uuid"])}
    ), address


def test_observation_cannot_take_reserved_ip(client, reserved):
    subnet, address = reserved
    port = contract.create(client, ("network", "ports"), subnet=str(subnet.uuid))
    stored = models.Port.objects.get_one(filters={"uuid": filters.EQ(port["uuid"])})
    assert stored.ipv4 is None
    stored.ipv4 = netaddr.IPAddress(address["address"])
    with pytest.raises(storage_exc.ConflictRecords):
        stored.update()


def test_neutron_reservations_precede_port_allocation_and_retry(client, reserved):
    subnet, address = reserved
    driver = object.__new__(cloud.CloudNetworkDriver)
    provider = object.__new__(openstack.OpenStackDriver)
    provider.config = types.SimpleNamespace(connection=uuid.uuid4())
    provider.api = mock.Mock()
    driver.cloud = provider
    external = types.SimpleNamespace(id=str(uuid.uuid4()), network_id="network")
    driver._subnet = mock.Mock(return_value=external)
    neutron = provider.api.network
    ports = []
    neutron.ports.side_effect = lambda **kwargs: list(ports)

    def allocate(**fields):
        port = types.SimpleNamespace(id="held", device_id="", **fields)
        port.get = vars(port).get
        ports.append(port)
        raise TimeoutError

    neutron.create_port.side_effect = allocate
    driver.list_ports = mock.Mock(return_value=[])
    driver.create_ports = mock.Mock(return_value=[])
    target = mock.Mock(uuid=uuid.uuid4(), node=uuid.uuid4())
    worker = service.NetworkService()
    subnet = types.SimpleNamespace(
        uuid=subnet.uuid,
        cidr=subnet.cidr,
        next_server=subnet.next_server,
        cast_to_base=mock.Mock(return_value=subnet),
    )
    worker._actualize_subnet(driver, subnet, subnet, [target])
    driver.create_ports.assert_not_called()
    assert ports[0].fixed_ips == [
        {"subnet_id": external.id, "ip_address": address["address"]}
    ]
    assert provider.identity(ports[0], "port") is None
    worker._actualize_subnet(driver, subnet, subnet, [target])
    driver.create_ports.assert_called_once()
    neutron.create_port.assert_called_once()
    client.delete(contract.resource(client, *ADDRESSES, address["uuid"]))
    worker._actualize_subnet(driver, subnet, subnet, [])
    neutron.delete_port.assert_called_once_with("held", ignore_missing=True)
    ports[0].device_id = "in-use"
    driver.sync_reservations(subnet)
    neutron.delete_port.assert_called_once()


def test_remote_core_reservations_block_real_ipam_and_release(client, reserved):
    subnet, address = reserved
    net = contract.create(client, ("network", "networks"), cidr=str(subnet.cidr))
    external = placement.subnet(client, net, placement.local(client))
    foreign = contract.create(
        client,
        ADDRESSES,
        subnet=external["uuid"],
        kind="reservation",
        address="10.244.0.12",
    )
    driver = object.__new__(remote.CoreNetworkDriver)
    driver._subnet = mock.Mock(return_value=external)
    transport = mock.Mock()
    driver.cloud = core.CoreDriver(
        core.CoreConfig(
            uuid.uuid4(),
            "https://provider.example",
            uuid.UUID(int=0),
            (uuid.uuid4(),),
            {"username": "operator", "password": "test"},
        ),
        client=transport,
    )

    def route(path):
        return path.strip("/").split("/")[1:]

    transport.filter.side_effect = lambda path, **params: client.get(
        contract.collection(client, *route(path)), params=params
    ).json()
    transport.create.side_effect = lambda path, body: contract.create(
        client, route(path), **body
    )
    transport.delete.side_effect = lambda path, ref: client.delete(
        contract.resource(client, *route(path), str(ref))
    )
    driver.sync_reservations(subnet)
    driver.sync_reservations(subnet)
    transport.create.assert_called_once()
    fields = {"subnet": external["uuid"], "target_ipv4": address["address"]}
    with pytest.raises(exceptions.ConflictError):
        contract.create(client, ("network", "ports"), **fields)
    client.delete(contract.resource(client, *ADDRESSES, address["uuid"]))
    driver.sync_reservations(subnet)
    assert (
        contract.create(client, ("network", "ports"), **fields)["ipv4"]
        == address["address"]
    )
    assert (
        client.get(contract.resource(client, *ADDRESSES, foreign["uuid"])).json()
        == foreign
    )


def test_catalog_insert_serializes_with_provider_allocations(reserved):
    from exordos_core.cloud import locking
    from exordos_core.network import contracts
    from exordos_core.user_api.network.dm import models as catalog

    subnet, _ = reserved
    network = models.Network.objects.get_one(
        filters={"uuid": filters.EQ(subnet.network)}
    )
    connection = network.driver_spec["connection"]
    with contracts.atomic_session(models.Network._get_engine()) as session:
        catalog.Address(subnet=subnet.uuid, project_id=subnet.project_id).insert(
            session=session
        )
        with locking.provider_lock(connection, blocking=False) as acquired:
            assert not acquired
    with locking.provider_lock(connection, blocking=False) as acquired:
        assert acquired


def test_remote_routes_repair_drift_and_converge(client, reserved):
    subnet, _ = reserved
    net = contract.create(client, ("network", "networks"), cidr=str(subnet.cidr))
    hypervisor = placement.local(client)
    driver = object.__new__(remote.CoreNetworkDriver)
    driver.network = types.SimpleNamespace(owner_network=None)
    driver._network = lambda: net
    transport = mock.Mock()
    driver.cloud = core.CoreDriver(
        core.CoreConfig(
            uuid.uuid4(),
            "https://provider.example",
            uuid.UUID(int=0),
            (uuid.UUID(hypervisor["uuid"]),),
            {"username": "operator", "password": "test"},
        ),
        client=transport,
    )
    path = ("network", "subnets")
    uri = contract.resource(
        client, *path, str(driver.cloud.resource_id("subnet", subnet.uuid))
    )
    transport.get.side_effect = lambda path, ref: client.get(uri).json()
    transport.create.side_effect = lambda url, body: contract.create(
        client, path, **body
    )
    transport.update.side_effect = lambda url, ref, **data: client.put(
        uri, json=data
    ).json()
    routes = [{"to": "10.5.0.0/16", "via": "10.244.0.2"}]
    subnet.routers = [
        {"to": netaddr.IPNetwork("10.5.0.0/16"), "via": netaddr.IPAddress("10.244.0.2")}
    ]
    driver.create_subnet(subnet)
    assert client.get(uri).json()["routers"] == routes
    client.put(uri, json={"routers": []})
    driver.refresh_generated(subnet)
    driver.refresh_generated(subnet)
    assert client.get(uri).json()["routers"] == routes
    transport.update.assert_called_once()
    for desired in ([], None):
        subnet.routers = desired
        driver.refresh_generated(subnet)
        assert client.get(uri).json().get("routers") == desired
        transport.update.reset_mock()
        driver.refresh_generated(subnet)
        transport.update.assert_not_called()


def test_stable_network_wakes_on_reservation_delete(client, reserved, monkeypatch):
    from exordos_core.cloud import polling

    clock = mock.Mock(return_value=0)
    monkeypatch.setattr(polling, "time", types.SimpleNamespace(monotonic=clock))
    subnet, address = reserved
    worker = service.NetworkService()
    driver = mock.MagicMock()
    driver.list_subnets.return_value = [subnet]
    driver.list_ports.return_value = []
    monkeypatch.setattr(models.Network, "load_driver", lambda network: driver)
    monkeypatch.setattr(worker, "_get_new_hw_ports", lambda subnets: [])
    worker._iteration()
    worker._iteration()
    assert driver.list_subnets.call_count == 1
    client.delete(contract.resource(client, *ADDRESSES, address["uuid"]))
    driver.sync_reservations.side_effect = [TimeoutError, None]
    worker._iteration()
    worker._iteration()
    assert driver.list_subnets.call_count == 2
    clock.return_value += 6
    worker._iteration()
    worker._iteration()
    assert driver.list_subnets.call_count == 3


def test_stable_network_wakes_on_policy_change_and_drift_deadline(client, reserved, monkeypatch):
    from exordos_core.cloud import polling

    subnet, _ = reserved
    worker = service.NetworkService()
    driver = mock.MagicMock()
    driver.list_subnets.return_value = [subnet]
    driver.list_ports.return_value = []
    clock = mock.Mock(return_value=0)
    monkeypatch.setattr(polling, "time", types.SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(models.Network, "load_driver", lambda network: driver)
    monkeypatch.setattr(worker, "_get_new_hw_ports", lambda subnets: [])
    port = contract.create(client, ("network", "ports"), subnet=str(subnet.uuid))
    group = contract.create(client, ("network", "catalog", "security_groups"))
    contract.create(
        client, ("network", "port_security_groups"),
        port=port["uuid"], security_group=group["uuid"],
    )
    worker._iteration()
    clock.return_value = 299
    worker._iteration()
    assert driver.list_subnets.call_count == 1
    clock.return_value = 300
    worker._iteration()
    assert driver.list_subnets.call_count == 2
    rule = contract.create(
        client, ("network", "catalog", "security_group_rules"),
        security_group=group["uuid"], direction="ingress", protocol="tcp", port=22,
    )
    worker._iteration()
    worker._iteration()
    assert driver.list_subnets.call_count == 3
    client.delete(contract.resource(client, "network", "catalog", "security_group_rules", rule["uuid"]))
    worker._iteration()
    assert driver.list_subnets.call_count == 4
