#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License").

from contextlib import contextmanager
import sys
import types
from unittest import mock
import uuid

from gcl_sdk.agents.universal.drivers import pool
import pytest
from restalchemy.storage import exceptions as storage_exc

from exordos_core.user_api.storage.api import controllers as api


@pytest.fixture(autouse=True)
def rawstor_bindings(monkeypatch):
    # These tests exercise API decisions, not the optional native bindings.
    bindings = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "rawstor", bindings)
    return bindings


@pytest.fixture(autouse=True)
def isolated_tls_transport(monkeypatch, rawstor_bindings):
    from gcl_sdk.agents.universal.drivers import rawstor_tls
    import rawstor

    from exordos_core.storage import tls

    @contextmanager
    def client(_):
        yield rawstor

    monkeypatch.setattr(tls, "credential", lambda *args: {})
    monkeypatch.setattr(rawstor_tls, "temporary_bindings", client)


@pytest.mark.parametrize(
    "host",
    [
        "bad%host",
        "bad_host",
        "-bad.example",
        "bad-.example",
        "host..example",
        "host.example..",
        "999.1.1.1",
        "127.1",
        "0177.0.0.1",
        "0x7f000001",
        "0x7f.1",
        "a" * 64 + ".example",
        ".".join(["a" * 63] * 4),
        "имя.example",
    ],
)
def test_malformed_hostname_is_rejected(host):
    with pytest.raises(api.InvalidRawstorEndpoint):
        api._validate_endpoint(f"mds://{host}:7776/", "mds")


@pytest.mark.parametrize(
    "host",
    [
        "host",
        "Host.Example.",
        "123.example",
        "xn--e1afmkfd.xn--p1ai",
        "a" * 63 + ".example",
        "10.100.0.2",
    ],
)
def test_valid_hostname_or_ipv4_is_accepted(host):
    api._validate_endpoint(f"ost://{host}:7777/", "ost")


@pytest.mark.parametrize(
    "agent", ["not-a-uuid", [], {}, True, 123, 10000000000000000000000000000000]
)
def test_bad_agent_is_rejected_before_registration_lookup(agent):
    controller = api.StorageNodesController.__new__(api.StorageNodesController)
    data = {
        "agent": agent,
        "driver_spec": {
            "kind": "rawstor",
            "endpoint": "ost://host:7777",
            "location": "file:///data/ost",
            "bind_address": "host:7777",
            "failure_domain_path": "host",
        },
    }
    with mock.patch.object(api.ua_models.UniversalAgent, "objects") as registrations:
        with pytest.raises(api.InvalidRawstorEndpoint, match="valid UUID"):
            controller.validate_member(data, types.SimpleNamespace(uuid=uuid.uuid4()))
    registrations.get_one.assert_not_called()


@pytest.mark.parametrize("source", ["sql", "target", "actual"])
def test_uuid_named_local_pool_does_not_block_remote_pool_deletion(source):
    identifier, owner = uuid.uuid4(), uuid.uuid4()
    compute_pool = types.SimpleNamespace(
        storage_pools=[pool.ThinStoragePool(name=str(identifier), pool_type="dir")]
    )
    value = {
        "storage_pool": str(identifier),
        "pool": str(owner),
        "storage_location": None,
    }
    with (
        mock.patch.object(
            api.compute_models.MachineVolume,
            "objects",
            mock.MagicMock(
                get_all=mock.MagicMock(
                    return_value=[
                        types.SimpleNamespace(
                            storage_pool=str(identifier),
                            pool=owner,
                            storage_backend=None,
                        )
                    ]
                    if source == "sql"
                    else []
                )
            ),
        ),
        mock.patch.object(
            api.compute_models.MachinePool,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[compute_pool])),
        ) as owners,
        mock.patch.object(
            api.ua_models.TargetResource,
            "objects",
            mock.MagicMock(
                get_all=mock.MagicMock(
                    return_value=[types.SimpleNamespace(value=value)]
                    if source == "target"
                    else []
                )
            ),
        ),
        mock.patch.object(
            api.ua_models.Resource,
            "objects",
            mock.MagicMock(
                get_all=mock.MagicMock(
                    return_value=[types.SimpleNamespace(value=value)]
                    if source == "actual"
                    else []
                )
            ),
        ),
    ):
        api._require_no_disks(types.SimpleNamespace(uuid=uuid.uuid4()), identifier)
    owners.get_all.assert_called_once()


@pytest.mark.parametrize(
    "local_exists,location", [(False, None), (True, "mds://core:7776/")]
)
def test_remote_or_uncertain_resource_still_blocks_deletion(local_exists, location):
    identifier, owner = uuid.uuid4(), uuid.uuid4()
    compute_pool = types.SimpleNamespace(
        storage_pools=[pool.ThinStoragePool(name=str(identifier), pool_type="dir")]
    )
    with mock.patch.object(
        api.compute_models.MachinePool,
        "objects",
        mock.MagicMock(
            get_all=mock.MagicMock(return_value=[compute_pool] if local_exists else [])
        ),
    ):
        assert api.placement.references_remote_pool(
            {
                "pool": str(owner),
                "storage_pool": str(identifier),
                "storage_location": location,
            },
            [str(identifier)],
            {},
        )


@pytest.mark.parametrize("status", ["NEW", "IN_PROGRESS", "ERROR", "ACTIVE"])
@pytest.mark.parametrize("unreachable", [False, True])
def test_missing_report_cannot_bypass_ost_emptiness_check(status, unreachable):
    member = types.SimpleNamespace(
        uuid=uuid.uuid4(),
        agent=uuid.uuid4(),
        status=status,
        driver_spec=types.SimpleNamespace(endpoint="ost://host:7777"),
    )
    with (
        mock.patch.object(api, "_require_no_disks"),
        mock.patch("rawstor.Location") as location,
    ):
        if unreachable:
            location.return_value.objects.side_effect = ConnectionError("offline")
        else:
            location.return_value.objects.return_value = iter([object()])
        with pytest.raises(storage_exc.ConflictRecords):
            api.StorageNodesController.validate_delete(
                member, types.SimpleNamespace(agent=uuid.uuid4())
            )
    location.return_value.objects.assert_called_once()


def test_empty_reachable_ost_can_be_deleted_without_old_report():
    member = types.SimpleNamespace(
        agent=uuid.uuid4(),
        status="ERROR",
        driver_spec=types.SimpleNamespace(endpoint="ost://host:7777"),
    )
    with (
        mock.patch.object(api, "_require_no_disks"),
        mock.patch("rawstor.Location") as location,
    ):
        location.return_value.objects.return_value = iter(())
        api.StorageNodesController.validate_delete(
            member, types.SimpleNamespace(agent=uuid.uuid4())
        )


@pytest.mark.parametrize("source", ["sql", "target", "actual"])
@pytest.mark.parametrize(
    "placement,expected",
    [("local", 0), ("remote", 3 << 30), ("missing", 3 << 30)],
)
def test_capacity_reserves_only_remote_or_uncertain_volumes(
    source, placement, expected
):
    from exordos_core.storage.scheduler import select

    identifier, owner, volume_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    value = {
        "storage_pool": str(identifier),
        "pool": str(owner) if placement != "missing" else None,
        "size": 3,
    }
    if placement == "remote" and source == "sql":
        value["storage_backend"] = "rawstor"
    if placement == "remote" and source != "sql":
        value["storage_location"] = "mds://core:7776/"
    local_names = [str(identifier)] if placement != "missing" else []
    compute_pool = types.SimpleNamespace(
        storage_pools=[
            pool.ThinStoragePool(name=n, pool_type="dir") for n in local_names
        ]
    )
    remote_pool = types.SimpleNamespace(
        uuid=identifier,
        driver_spec=types.SimpleNamespace(mirrors=1, failure_domain="ost"),
    )
    cluster = types.SimpleNamespace(
        uuid=uuid.uuid4(), storage_pools=[remote_pool], capacity_info={}
    )
    resource = types.SimpleNamespace(uuid=volume_id, value=value)
    volume = types.SimpleNamespace(uuid=volume_id, **{"storage_backend": None, **value})
    with (
        mock.patch.object(select, "_active_clusters", return_value=[cluster]),
        mock.patch.object(select.compute_models.MachinePool, "objects") as owners,
        mock.patch.object(select.compute_models.MachineVolume, "objects") as volumes,
        mock.patch.object(select.ua_models.TargetResource, "objects") as targets,
        mock.patch.object(select.ua_models.Resource, "objects") as actual,
        mock.patch.object(
            select.storage_capacity, "available_by_policy", return_value=10 << 30
        ) as capacity,
    ):
        owners.get_all.return_value = [compute_pool]
        volumes.get_all.return_value = [volume] if source == "sql" else []
        targets.get_all.return_value = [resource] if source == "target" else []
        actual.get_all.return_value = [resource] if source == "actual" else []
        select.collect_storage_pool_candidates([], require_fresh=False)
    assert capacity.call_args.args[2] == ([expected] if expected else [])


def test_object_job_keeps_its_capacity_reserved_after_the_disk_is_gone():
    from exordos_core.storage.scheduler import select

    identifier, volume_id = uuid.uuid4(), uuid.uuid4()
    job = types.SimpleNamespace(
        uuid=volume_id,
        kind="storage_volume",
        value={
            "storage_pool": str(identifier),
            "storage_location": "mds://core:7776/",
            "size": 3,
        },
    )
    remote_pool = types.SimpleNamespace(
        uuid=identifier,
        driver_spec=types.SimpleNamespace(mirrors=1, failure_domain="ost"),
    )
    cluster = types.SimpleNamespace(
        uuid=uuid.uuid4(), storage_pools=[remote_pool], capacity_info={}
    )
    with (
        mock.patch.object(select, "_active_clusters", return_value=[cluster]),
        mock.patch.object(select.compute_models.MachinePool, "objects") as owners,
        mock.patch.object(select.compute_models.MachineVolume, "objects") as volumes,
        mock.patch.object(select.ua_models.TargetResource, "objects") as targets,
        mock.patch.object(select.ua_models.Resource, "objects") as actual,
        mock.patch.object(
            select.storage_capacity, "available_by_policy", return_value=10 << 30
        ) as capacity,
    ):
        owners.get_all.return_value = []
        volumes.get_all.return_value = []
        # Only the object job is left: the SQL disk and its attachment are gone.
        targets.get_all.side_effect = lambda filters: (
            [job] if "storage_volume" in filters["kind"].value else []
        )
        actual.get_all.return_value = []
        select.collect_storage_pool_candidates([], require_fresh=False)
    assert capacity.call_args.args[2] == [3 << 30]


def test_core_storage_hosts_include_core_without_registered_agent(core_node):
    core = uuid.uuid4()
    core_node["uuid"] = core
    with mock.patch.object(api.ua_models.UniversalAgent, "objects") as registrations:
        registrations.get_all.return_value = []
        assert api._core_storage_hosts() == {core}


def test_core_ost_port_is_checked_without_registered_core_agent(core_node):
    core = uuid.uuid4()
    core_node["uuid"] = core
    with (
        mock.patch.object(api.ua_models.UniversalAgent, "objects") as registrations,
        mock.patch.object(api, "_mds_ports", return_value={7776}),
    ):
        registrations.get_all.return_value = []
        with pytest.raises(api.storage_exc.ConflictRecords):
            api._check_core_ost_port(types.SimpleNamespace(node=core), "10.0.0.2:7776")
