#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

from unittest import mock
import uuid

from gcl_sdk.agents.universal.drivers import pool as sdk_pool
from gcl_sdk.agents.universal.drivers import rawstor_specs
import pytest

from exordos_core.compute.pool.dm import models as compute
from exordos_core.storage import placement
from exordos_core.storage.dm import models as storage


@pytest.fixture(autouse=True)
def no_storage_lookups(monkeypatch):
    """Serializing a volume must never read storage models."""
    forbidden = mock.MagicMock(
        get_one=mock.MagicMock(side_effect=AssertionError("unexpected lookup")),
        get_all=mock.MagicMock(side_effect=AssertionError("unexpected lookup")),
    )
    monkeypatch.setattr(storage.StoragePool, "objects", forbidden)
    monkeypatch.setattr(storage.StorageCluster, "objects", forbidden)


def _cluster(endpoint="mds://core:7776/", mirrors=2, failure_domain="server"):
    cluster = storage.StorageCluster(
        name="cluster",
        driver_spec=sdk_pool.RawstorStorageClusterDriverSpec(endpoint=endpoint),
        storage_pools=[sdk_pool.ThinStoragePool(name="persistent", pool_type="dir")],
    )
    cluster.storage_pools[0].driver_spec = rawstor_specs.RawstorPoolDriverSpec(
        mirrors=mirrors, failure_domain=failure_domain
    )
    return cluster, cluster.storage_pools[0]


def _volume(**kwargs):
    return compute.MachineVolume(project_id=uuid.uuid4(), name="v", size=10, **kwargs)


def test_cluster_placement_pins_location_and_policy():
    cluster, pool = _cluster()
    volume = _volume()
    placement.pin_storage(volume, pool, cluster)

    assert volume.storage_backend == "rawstor"
    assert volume.storage_pool == str(pool.uuid)
    resource = volume.to_ua_resource()
    assert resource.value["storage_location"] == "mds://core:7776/"
    assert resource.value["storage_policy"] == {
        "pool_uuid": str(pool.uuid),
        "mirrors": 2,
        "failure_domain": "server",
    }


def test_pinned_values_do_not_follow_later_storage_changes():
    cluster, pool = _cluster()
    volume = _volume()
    placement.pin_storage(volume, pool, cluster)
    before = volume.to_ua_resource()

    pool.driver_spec.mirrors = 3
    cluster.driver_spec.endpoint = "mds://other-core:7778/"
    after = volume.to_ua_resource()

    assert after.value["storage_location"] == before.value["storage_location"]
    assert after.value["storage_policy"] == before.value["storage_policy"]
    assert after.hash == before.hash


def test_pinned_values_are_part_of_the_target_hash():
    cluster, pool = _cluster()
    volume = _volume()
    placement.pin_storage(volume, pool, cluster)
    before = volume.to_ua_resource()

    volume.storage_location = "mds://other-core:7778/"
    assert volume.to_ua_resource().hash != before.hash


def test_local_placement_has_no_location_or_policy():
    pool = sdk_pool.ThinStoragePool(name="default", pool_type="dir")
    volume = _volume()
    placement.pin_storage(volume, pool, None)

    assert volume.storage_backend == "local"
    assert volume.storage_pool == "default"
    resource = volume.to_ua_resource()
    assert resource.value["storage_location"] is None
    assert resource.value["storage_policy"] == {}


def test_existing_assignment_name_is_kept():
    cluster, pool = _cluster()
    volume = _volume(storage_pool=str(pool.uuid), storage_backend="rawstor")
    placement.pin_storage(volume, pool, cluster)
    assert volume.storage_pool == str(pool.uuid)


def test_new_local_uuid_collision_does_not_change_a_pinned_remote_volume():
    cluster, remote = _cluster()
    owner = compute.Pool(
        driver_spec=sdk_pool.ExordosLocalHyperDriverSpec(
            connection_uri="test:///default", node=uuid.uuid4()
        )
    )
    volume = _volume(pool=owner)
    placement.pin_storage(volume, remote, cluster)
    before = volume.to_ua_resource()

    owner.storage_pools = [
        sdk_pool.ThinStoragePool(name=str(remote.uuid), pool_type="dir")
    ]
    after = volume.to_ua_resource()

    assert after.value["storage_location"] == before.value["storage_location"]
    assert after.value["storage_policy"] == before.value["storage_policy"]
    assert volume.dump_to_simple_view()["storage_backend"] == "rawstor"
