#    Copyright 2025 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import types
from unittest import mock
import uuid

from gcl_sdk.agents.universal.drivers import pool as ua_pool
import pytest

from exordos_core.compute.builders import pool as builder
from exordos_core.compute.pool.dm import models
from exordos_core.tests.unit.compute import (
    test_scheduler_volume_placement as placement_tests,
)


@pytest.mark.parametrize("size", [12, 30])
def test_resize_charges_only_the_pinned_pool(size):
    service = builder.PoolBuilderService(uuid.uuid4(), mock.Mock())
    pinned = ua_pool.ThinStoragePool(
        pool_type="dir", name="pinned", capacity_usable=20, capacity_provisioned=10
    )
    other = ua_pool.ThinStoragePool(pool_type="dir", name="other", capacity_usable=1000)
    volume = types.SimpleNamespace(
        uuid=uuid.uuid4(),
        size=size,
        tier="WARM",
        ephemeral=True,
        storage_pool="pinned",
        storage_backend="local",
        pool=types.SimpleNamespace(storage_pools=[pinned, other]),
        status="ACTIVE",
        node_volume=mock.Mock(),
        save=mock.Mock(),
    )
    actual = types.SimpleNamespace(size=10)
    fits = size - actual.size <= pinned.available
    with mock.patch.object(
        models.MachineVolume, "from_ua_resource", return_value=actual
    ):
        assert service._can_update_volume(volume, mock.Mock()) is fits
    assert volume.storage_pool == "pinned"
    assert other.capacity_provisioned == 0
    if fits:
        assert pinned.capacity_provisioned == 10 + size - actual.size
    else:
        assert pinned.capacity_provisioned == 10
        assert volume.status == "ERROR"


pytestmark = pytest.mark.usefixtures("enable_rawstor")


def test_resize_rejects_duplicate_pool_names():
    service = builder.PoolBuilderService(uuid.uuid4(), mock.Mock())
    pools = [
        ua_pool.ThinStoragePool(pool_type="dir", name="duplicate", capacity_usable=size)
        for size in (10, 100)
    ]
    volume = types.SimpleNamespace(
        uuid=uuid.uuid4(),
        tier="WARM",
        ephemeral=True,
        storage_pool="duplicate",
        storage_backend="local",
    )
    assert (
        service._select_storage_pool(
            types.SimpleNamespace(storage_pools=pools), volume, 1
        )
        is None
    )
    assert all(pool.capacity_provisioned == 0 for pool in pools)


@pytest.fixture(autouse=True)
def no_storage_clusters(monkeypatch):
    from exordos_core.storage.scheduler import select

    monkeypatch.setattr(select, "_active_clusters", lambda: [])


@pytest.mark.parametrize(
    "actual_size,target_size,available,observed_size",
    [(0, 5, 9, 0), (4, 8, 5, 4), (4, 8, 0, 8), (4, 8, 1, 7)],
)
@pytest.mark.parametrize("other_size,allowed", [(0, True), (5, False)])
def test_builder_does_not_charge_own_cluster_reservation_twice(
    other_size, allowed, actual_size, target_size, available, observed_size
):
    import time

    from gcl_sdk.agents.universal.drivers import rawstor_specs

    from exordos_core.storage.scheduler import select

    service = builder.PoolBuilderService(uuid.uuid4(), mock.Mock())
    storage_pool = ua_pool.ThinStoragePool(
        uuid=uuid.uuid4(),
        name="persistent",
        pool_type="rawstor",
        tier="COLD",
        ephemeral=False,
        driver_spec=rawstor_specs.RawstorPoolDriverSpec(
            mirrors=2, failure_domain="server"
        ),
    )
    cluster = types.SimpleNamespace(
        status="ACTIVE",
        uuid=uuid.uuid4(),
        storage_pools=[storage_pool],
        capacity_info={
            "reported_at": time.time(),
            "objects": {},
            "nodes": [
                {
                    "uuid": str(uuid.uuid4()),
                    "available": available << 30,
                    "weight": 100,
                    "failure_domain_path": domain,
                }
                for domain in ("one", "two")
            ],
        },
    )
    volume = types.SimpleNamespace(
        uuid=uuid.uuid4(),
        size=target_size,
        tier="COLD",
        ephemeral=False,
        storage_pool=str(storage_pool.uuid),
        storage_backend="rawstor",
        storage_location=None,
        pool=types.SimpleNamespace(
            storage_pools=[],
            driver_spec=ua_pool.ExordosLocalHyperDriverSpec(
                connection_uri="test:///default", node=uuid.uuid4()
            ),
        ),
    )
    cluster.capacity_info["objects"][str(volume.uuid)] = observed_size << 30
    if observed_size == target_size:
        allowed = True
    reservations = [volume]
    if other_size:
        reservations.append(
            types.SimpleNamespace(
                uuid=uuid.uuid4(),
                size=other_size,
                storage_pool=str(storage_pool.uuid),
                storage_backend="rawstor",
                storage_location=None,
                pool=None,
            )
        )
    with (
        mock.patch.object(select, "_active_clusters", return_value=[cluster]),
        mock.patch.object(select, "_registered_cluster", return_value=cluster),
        mock.patch.object(
            select.compute_models.MachineVolume,
            "objects",
            mock.Mock(get_all=mock.Mock(return_value=reservations)),
        ),
    ):
        assert (
            service._has_enough_space_in_pool(
                volume.pool, volume, types.SimpleNamespace(size=actual_size)
            )
            is allowed
        )
        if allowed:
            assert (
                service._select_storage_pool(
                    volume.pool, volume, target_size - actual_size
                )[1]
                is cluster
            )
        # New placements must still account for this volume's reservation.
        assert select.select_storage_pool_with_clusters([], "COLD", False, 5) is None


@pytest.mark.parametrize("resizing", [False, True])
def test_admission_uses_one_capacity_snapshot(resizing):
    service = builder.PoolBuilderService(uuid.uuid4(), mock.Mock())
    pool = ua_pool.ThinStoragePool(pool_type="dir", name="local", capacity_usable=10)
    volume = types.SimpleNamespace(
        pool=mock.Mock(), size=2, storage_pool="local", storage_backend="local"
    )
    with mock.patch.object(
        service, "_select_storage_pool", side_effect=[(pool, None), None]
    ) as select:
        if resizing:
            with mock.patch.object(
                models.MachineVolume,
                "from_ua_resource",
                return_value=types.SimpleNamespace(size=1),
            ):
                assert service._can_update_volume(volume, mock.Mock())
        else:
            assert service._can_create_volume(volume)
    select.assert_called_once()
    assert pool.capacity_provisioned == (1 if resizing else 2)


@pytest.mark.parametrize("updating", [False, True])
def test_disabled_rawstor_preserves_assigned_volume(updating):
    service = builder.PoolBuilderService(uuid.uuid4(), mock.Mock())
    volume = mock.Mock(storage_backend="rawstor", index=0, size=8, status="IN_PROGRESS")
    volume.node_volume.status = "IN_PROGRESS"
    with (
        mock.patch.object(builder.features, "rawstor_enabled", return_value=False),
        mock.patch.object(service, "_select_storage_pool", return_value=None) as select,
        mock.patch.object(
            models.MachineVolume, "from_ua_resource", return_value=mock.Mock(size=4)
        ),
    ):
        if updating:
            assert not service._can_update_volume(volume, mock.Mock())
        else:
            assert not service._can_create_volume(volume)
        select.assert_not_called()

    volume.delete.assert_not_called()
    volume.machine.delete.assert_not_called()
    volume.save.assert_not_called()
    volume.node_volume.save.assert_not_called()
    assert volume.status == volume.node_volume.status == "IN_PROGRESS"


@pytest.mark.usefixtures("enable_rawstor")
@pytest.mark.parametrize("updating", [False, True])
@pytest.mark.parametrize("cluster_status", ["ACTIVE", "IN_PROGRESS", "DISABLED"])
def test_rawstor_assignment_waits_for_usable_capacity(updating, cluster_status):
    import time

    service = builder.PoolBuilderService(uuid.uuid4(), mock.Mock())
    cluster = placement_tests._storage_cluster(
        "remote", "COLD", False, capacity_usable=16
    )
    pool = cluster.storage_pools[0]
    volume = mock.Mock(
        uuid=uuid.uuid4(),
        storage_backend="rawstor",
        storage_pool=str(pool.uuid),
        index=0,
        size=8,
        status="IN_PROGRESS",
    )
    volume.pool.storage_pools = []
    volume.pool.driver_spec = mock.Mock(spec=ua_pool.ExordosLocalHyperDriverSpec)
    volume.node_volume.status = "IN_PROGRESS"
    report = cluster.capacity_info.copy()
    cluster.status = cluster_status
    if cluster_status == "DISABLED":
        # An MDS outage clears the reported inventory, not the SQL registration.
        cluster.storage_pools = []
        cluster.capacity_info = {}
    if cluster_status == "ACTIVE":
        cluster.capacity_info["reported_at"] = 0

    def reconcile():
        if updating:
            return service._can_update_volume(volume, mock.Mock())
        return service._can_create_volume(volume)

    with (
        mock.patch.object(
            builder.storage_select, "_registered_cluster", return_value=cluster
        ),
        mock.patch.object(
            builder.storage_select.compute_models.MachineVolume,
            "objects",
            mock.Mock(get_all=mock.Mock(return_value=[volume])),
        ),
        mock.patch.object(
            models.MachineVolume, "from_ua_resource", return_value=mock.Mock(size=4)
        ),
        mock.patch.object(builder.storage_models.Volume, "sync_disk") as sync_disk,
    ):
        assert not reconcile()
        sync_disk.assert_not_called()
        volume.delete.assert_not_called()
        volume.machine.delete.assert_not_called()
        volume.save.assert_not_called()
        volume.node_volume.save.assert_not_called()
        assert volume.status == volume.node_volume.status == "IN_PROGRESS"

        cluster.status = "ACTIVE"
        cluster.storage_pools = [pool]
        cluster.capacity_info = report
        cluster.capacity_info["reported_at"] = time.time()
        assert reconcile()
        if updating:
            # The growth is published only once it is admitted.
            sync_disk.assert_called_once_with(volume, admitted=True)
