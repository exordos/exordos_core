# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0

import uuid

from bazooka import exceptions
import pytest
from restalchemy.dm import filters

from exordos_core.common import config
from exordos_core.compute import constants as nc
from exordos_core.compute.dm import models as compute
from exordos_core.compute.node_set.dm import models as sets
from exordos_core.tests.functional.restapi.network import test_default_network
from exordos_core.tests.functional.restapi.network import test_sdn_contract_api
from exordos_core.user_api.network.dm import models as catalog


@pytest.fixture
def client(user_api_client, auth_user_admin, user_api):
    yield user_api_client(auth_user_admin)
    user_api._restore_seed_snapshot()


def stored(model, uid):
    return model.objects.get_one_or_none(filters={"uuid": filters.EQ(uid)})


@pytest.mark.parametrize("published", [False, True])
def test_node_deletes_its_port_and_automatic_fip(client, published):
    test_default_network.pool(client, default_floating_pool=True)
    node = test_default_network.guest(client, uuid.uuid4(), default_network={"auto_floating_ip": True})
    port = test_sdn_contract_api.node_ports(client, node)[0]
    address = catalog.Address.objects.get_one(
        filters={"port": filters.EQ(port["uuid"])}
    )
    if published:
        address.claim_publication(uuid.UUID(port["uuid"]))
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", node["uuid"]))
    assert stored(compute.Port, port["uuid"]) is None
    address = stored(catalog.Address, address.uuid)
    assert address is None


def test_detached_port_outlives_its_former_owner(client):
    node = test_default_network.guest(client, uuid.uuid4())
    uid = test_sdn_contract_api.node_ports(client, node)[0]["uuid"]
    client.put(test_sdn_contract_api.resource(client, "network", "ports", uid), json={"node": None})
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", node["uuid"]))
    assert stored(compute.Port, uid).owner_node is None


def test_independent_port_outlives_node(client):
    project = uuid.uuid4()
    node = test_default_network.guest(client, project, default_network={})
    port = test_sdn_contract_api.create(
        client, ("network", "ports"), project_id=str(project), node=node["uuid"]
    )
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", node["uuid"]))
    saved = stored(compute.Port, port["uuid"])
    assert saved is not None and saved.node is None and saved.owner_node is None


@pytest.mark.parametrize("published", [False, True])
def test_independent_fip_outlives_owned_port(client, published):
    public = test_default_network.pool(client)
    project = uuid.uuid4()
    node = test_default_network.guest(client, project)
    port = test_sdn_contract_api.node_ports(client, node)[0]
    fip = test_sdn_contract_api.create(
        client,
        ("network", "catalog", "addresses"),
        project_id=str(project),
        kind="floating",
        subnet=public["uuid"],
        port=port["uuid"],
    )
    address = stored(catalog.Address, fip["uuid"])
    if published:
        address.claim_publication(uuid.UUID(port["uuid"]))
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", node["uuid"]))
    assert stored(compute.Port, port["uuid"]) is None
    saved = stored(catalog.Address, address.uuid)
    assert saved is not None and saved.port is None
    assert saved.owner_port is None and saved.association is None


def test_nodeset_deletes_replica_ports_and_fips(client):
    test_default_network.pool(client, default_floating_pool=True)
    body = test_sdn_contract_api.create(
        client,
        ("compute", "sets"),
        project_id=str(uuid.uuid4()),
        cores=1,
        ram=1024,
        replicas=2,
        disk_spec={"kind": "root_disk", "image": "ubuntu_24.04"},
        default_network={"auto_floating_ip": True},
    )
    node_set = stored(sets.NodeSet, body["uuid"])
    nodes = node_set.gen_nodes(project_id=nc.NODE_SET_PROJECT)
    for node in nodes:
        node.insert()
    ports = [test_sdn_contract_api.node_ports(client, node)[0]["uuid"] for node in nodes]
    fips = [
        catalog.Address.objects.get_one(filters={"port": filters.EQ(uid)}).uuid
        for uid in ports
    ]
    client.delete(test_sdn_contract_api.resource(client, "compute", "sets", body["uuid"]))
    assert all(stored(compute.Node, node.uuid) is None for node in nodes)
    assert all(stored(compute.Port, uid) is None for uid in ports)
    assert all(stored(catalog.Address, uid) is None for uid in fips)


def test_port_detach_releases_owner_and_allows_adoption(client):
    project = uuid.uuid4()
    first, second = test_default_network.guest(client, project), test_default_network.guest(client, project, default_network={})
    uid = test_sdn_contract_api.node_ports(client, first)[0]["uuid"]
    url = test_sdn_contract_api.resource(client, "network", "ports", uid)
    assert client.put(url, json={"node": None}).json().get("owner_node") is None
    client.put(url, json={"node": second["uuid"], "owner_node": second["uuid"]})
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", first["uuid"]))
    assert stored(compute.Port, uid).owner_node == uuid.UUID(second["uuid"])
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", second["uuid"]))
    assert stored(compute.Port, uid) is None


def test_fip_detach_releases_owner_and_allows_adoption(client):
    test_default_network.pool(client, default_floating_pool=True)
    project = uuid.uuid4()
    node = test_default_network.guest(client, project, default_network={"auto_floating_ip": True})
    port = test_sdn_contract_api.node_ports(client, node)[0]
    address = catalog.Address.objects.get_one(
        filters={"port": filters.EQ(port["uuid"])}
    )
    other = test_sdn_contract_api.create(client, ("network", "ports"), project_id=str(project))
    url = test_sdn_contract_api.resource(client, "network", "catalog", "addresses", str(address.uuid))
    assert client.put(url, json={"port": None}).json().get("owner_port") is None
    client.put(url, json={"port": other["uuid"], "owner_port": other["uuid"]})
    client.delete(test_sdn_contract_api.resource(client, "network", "ports", port["uuid"]))
    assert stored(catalog.Address, address.uuid).owner_port == uuid.UUID(other["uuid"])
    client.delete(test_sdn_contract_api.resource(client, "network", "ports", other["uuid"]))
    assert stored(catalog.Address, address.uuid) is None


def test_ownership_can_be_released_without_detaching(client):
    project = uuid.uuid4()
    node = test_default_network.guest(client, project)
    port = test_sdn_contract_api.node_ports(client, node)[0]
    url = test_sdn_contract_api.resource(client, "network", "ports", port["uuid"])
    released = client.put(url, json={"owner_node": None}).json()
    assert released["node"] == node["uuid"] and released.get("owner_node") is None
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", node["uuid"]))
    assert stored(compute.Port, port["uuid"]) is not None


def test_fip_ownership_can_be_released_without_unbinding(client):
    test_default_network.pool(client, default_floating_pool=True)
    node = test_default_network.guest(client, uuid.uuid4(), default_network={"auto_floating_ip": True})
    port = test_sdn_contract_api.node_ports(client, node)[0]
    address = catalog.Address.objects.get_one(
        filters={"port": filters.EQ(port["uuid"])}
    )
    client.put(
        test_sdn_contract_api.resource(client, "network", "catalog", "addresses", str(address.uuid)),
        json={"owner_port": None},
    )
    client.delete(test_sdn_contract_api.resource(client, "compute", "nodes", node["uuid"]))
    assert stored(catalog.Address, address.uuid).owner_port is None
    assert stored(catalog.Address, address.uuid).port is None


def test_adopting_port_requires_node_update_permission(
    client, user_api_client, auth_test1_user
):
    node = test_default_network.guest(client, uuid.UUID(int=0), default_network={})
    port = test_sdn_contract_api.create(client, ("network", "ports"), node=node["uuid"])
    limited = user_api_client(auth_test1_user, permissions=["network.port.update"])
    url = test_sdn_contract_api.resource(limited, "network", "ports", port["uuid"])
    with pytest.raises(exceptions.ForbiddenError):
        limited.put(url, json={"owner_node": node["uuid"]})


def test_nodeset_reports_fip_and_manages_replica_ownership(client):
    from unittest import mock

    from exordos_core.compute.builders import node_set as builders_node_set

    test_default_network.pool(client, default_floating_pool=True)
    body = test_sdn_contract_api.create(
        client,
        ("compute", "sets"),
        project_id=str(uuid.uuid4()),
        cores=1,
        ram=1024,
        replicas=1,
        disk_spec={"kind": "root_disk", "image": "ubuntu_24.04"},
        default_network={"auto_floating_ip": True},
    )
    node_set = stored(sets.NodeSet, body["uuid"])
    node = node_set.gen_nodes(project_id=nc.NODE_SET_PROJECT)[0]
    node.insert()
    port = test_sdn_contract_api.node_ports(client, node)[0]
    address = catalog.Address.objects.get_one(
        filters={"port": filters.EQ(port["uuid"])}
    )
    service = object.__new__(builders_node_set.NodeSetBuilderService)
    service._project_id = nc.NODE_SET_PROJECT
    infra = mock.Mock(infra_objects=[(node, node)])
    service.actualize_infra(node_set, infra)
    node_set.update()
    response = client.get(test_sdn_contract_api.resource(client, "compute", "sets", body["uuid"])).json()
    assert response["nodes"][str(node.uuid)] == {
        "ipv4": port["ipv4"],
        "floating_ip": address.address,
    }
    with pytest.raises(exceptions.BadRequestError):
        client.put(
            test_sdn_contract_api.resource(client, "network", "ports", port["uuid"]), json={"node": None}
        )
    with pytest.raises(exceptions.BadRequestError):
        client.put(
            test_sdn_contract_api.resource(client, "network", "ports", port["uuid"]),
            json={"owner_node": None},
        )
    with pytest.raises(exceptions.BadRequestError):
        client.delete(test_sdn_contract_api.resource(client, "network", "ports", port["uuid"]))
    with pytest.raises(exceptions.BadRequestError):
        client.put(
            test_sdn_contract_api.resource(client, "network", "catalog", "addresses", str(address.uuid)),
            json={"owner_port": None},
        )
    previous_update = stored(sets.NodeSet, body["uuid"]).updated_at
    address.port = None
    address.update()
    assert stored(sets.NodeSet, body["uuid"]).updated_at > previous_update
    service.actualize_infra(node_set, infra)
    assert node_set.nodes[str(node.uuid)] == {"ipv4": port["ipv4"]}
    with pytest.raises(exceptions.BadRequestError):
        test_sdn_contract_api.create(
            client,
            ("network", "catalog", "addresses"),
            project_id=body["project_id"],
            kind="floating",
            subnet=str(address.subnet),
            port=port["uuid"],
        )
    address_url = test_sdn_contract_api.resource(client, "network", "catalog", "addresses", str(address.uuid))
    with pytest.raises(exceptions.BadRequestError):
        client.put(address_url, json={"port": port["uuid"]})
    address.port = uuid.UUID(port["uuid"])
    address.update()
    with pytest.raises(exceptions.BadRequestError):
        client.delete(address_url)


def test_node_ownership_does_not_make_an_address_pool_placeable(client):
    public = test_default_network.pool(client)
    with pytest.raises(exceptions.BadRequestError):
        test_default_network.guest(client, uuid.uuid4(), default_network={"subnet": public["uuid"]})


def test_released_flat_port_can_be_reused_with_compatibility_disabled(client):
    project = uuid.uuid4()
    previous = test_default_network.legacy_flat_port(project)
    first = test_default_network.guest(client, project)
    second = test_default_network.guest(client, project, default_network={})
    foreign = test_default_network.guest(client, uuid.uuid4(), default_network={})
    uid = test_sdn_contract_api.node_ports(client, first)[0]["uuid"]
    url = test_sdn_contract_api.resource(client, "network", "ports", uid)
    config.CONF.set_override("legacy_flat_default", False, group="network")
    try:
        client.put(url, json={"owner_node": None})
        client.put(url, json={"node": None})
        client.put(url, json={"name": "retained-flat"})
        attached = client.put(url, json={"node": second["uuid"]}).json()
        assert attached["subnet"] == str(previous.subnet)
        assert attached["node"] == second["uuid"]
        assert attached.get("owner_node") is None
        client.put(url, json={"node": None})
        with pytest.raises(exceptions.BadRequestError):
            client.put(url, json={"node": foreign["uuid"]})
        assert stored(compute.Port, uid).node is None
        # The admin wildcard includes use_foreign_subnet for explicit placement.
        extra = test_sdn_contract_api.create(
            client,
            ("network", "ports"),
            project_id=str(project),
            subnet=str(previous.subnet),
            node=second["uuid"],
        )
        assert extra["subnet"] == str(previous.subnet)
    finally:
        config.CONF.clear_override("legacy_flat_default", group="network")


@pytest.mark.parametrize("change", ["detach", "release"])
def test_node_delete_can_race_with_primary_port_release(client, monkeypatch, change):
    from concurrent import futures as concurrent_futures
    import threading

    from restalchemy.storage.sql import orm

    node = test_default_network.guest(client, uuid.uuid4())
    port_id = test_sdn_contract_api.node_ports(client, node)[0]["uuid"]
    held, deleting = threading.Event(), threading.Event()
    operation = threading.local()
    original = orm.ObjectCollection.get_one

    def get_one(collection, *args, **kwargs):
        port_lock = collection.model_cls is compute.Port and kwargs.get("locked")
        if port_lock and getattr(operation, "name", None) == "delete":
            deleting.set()
        result = original(collection, *args, **kwargs)
        if port_lock and getattr(operation, "name", None) == "detach":
            held.set()
            assert deleting.wait(5)
        return result

    monkeypatch.setattr(orm.ObjectCollection, "get_one", get_one)

    def detach():
        operation.name = "detach"
        port = stored(compute.Port, port_id)
        if change == "detach":
            port.node = None
        else:
            port.owner_node = None
        port.update()

    def delete():
        operation.name = "delete"
        assert held.wait(5)
        stored(compute.Node, node["uuid"]).delete()

    with concurrent_futures.ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(detach), workers.submit(delete)]
        for future in futures:
            future.result(timeout=15)
    assert stored(compute.Node, node["uuid"]) is None
    assert stored(compute.Port, port_id).owner_node is None


def test_node_delete_can_race_with_fip_ownership_release(client, monkeypatch):
    from concurrent import futures as concurrent_futures
    import threading

    from restalchemy.storage.sql import orm

    test_default_network.pool(client, default_floating_pool=True)
    node = test_default_network.guest(client, uuid.uuid4(), default_network={"auto_floating_ip": True})
    port_id = test_sdn_contract_api.node_ports(client, node)[0]["uuid"]
    address = catalog.Address.objects.get_one(filters={"port": filters.EQ(port_id)})
    held, deleting = threading.Event(), threading.Event()
    operation = threading.local()
    original = orm.ObjectCollection.get_one

    def get_one(collection, *args, **kwargs):
        result = original(collection, *args, **kwargs)
        if kwargs.get("locked"):
            if (
                collection.model_cls is catalog.Address
                and getattr(operation, "name", None) == "release"
            ):
                held.set()
                assert deleting.wait(5)
            if (
                collection.model_cls is compute.Port
                and getattr(operation, "name", None) == "delete"
            ):
                deleting.set()
        return result

    monkeypatch.setattr(orm.ObjectCollection, "get_one", get_one)

    def release():
        operation.name = "release"
        released = stored(catalog.Address, address.uuid)
        released.owner_port = None
        released.update()

    def delete():
        operation.name = "delete"
        assert held.wait(5)
        stored(compute.Node, node["uuid"]).delete()

    with concurrent_futures.ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(release), workers.submit(delete)]
        for future in futures:
            future.result(timeout=15)
    assert stored(compute.Node, node["uuid"]) is None
    assert stored(compute.Port, port_id) is None
    assert stored(catalog.Address, address.uuid).owner_port is None
    assert stored(catalog.Address, address.uuid).port is None
