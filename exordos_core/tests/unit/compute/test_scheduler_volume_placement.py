#    Copyright 2026 Genesis Corporation.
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

import contextlib
import time
import types
from unittest import mock
import uuid as sys_uuid

from gcl_sdk.agents.universal.drivers import pool as ua_pool
from gcl_sdk.infra import constants as ic
import pytest

from exordos_core.compute.builders import pool as pool_builder
from exordos_core.compute.dm import models
from exordos_core.compute.scheduler import service
from exordos_core.compute.scheduler.driver import base
from exordos_core.storage.dm import models as storage_models
from exordos_core.storage.scheduler import select as storage_select

pytestmark = pytest.mark.usefixtures("enable_rawstor")


def _storage_pool(name, tier, ephemeral, capacity_usable, capacity_provisioned=0):
    return ua_pool.ThinStoragePool(
        name=name,
        pool_type="dir",
        tier=tier,
        ephemeral=ephemeral,
        capacity_usable=capacity_usable,
        capacity_provisioned=capacity_provisioned,
    )


def _machine_pool_bundle(storage_pools, volumes):
    machine_pool = models.MachinePool(
        uuid=sys_uuid.uuid4(),
        name="pool1",
        driver_spec=ua_pool.ExordosLocalHyperDriverSpec(
            connection_uri="test:///default", node=sys_uuid.uuid4()
        ),
        storage_pools=storage_pools,
    )
    return base.MachinePoolBundle(pool=machine_pool, volumes=volumes)


def _machine_volume(image, size, tier, ephemeral, storage_pool):
    return models.MachineVolume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        size=size,
        image=image,
        tier=tier,
        ephemeral=ephemeral,
        storage_pool=storage_pool,
    )


def _requested_volume(image, size, tier, ephemeral):
    return models.Volume(
        uuid=sys_uuid.uuid4(),
        project_id=sys_uuid.uuid4(),
        size=size,
        image=image,
        tier=tier,
        ephemeral=ephemeral,
    )


def _storage_cluster(
    name, tier, ephemeral, capacity_usable, endpoint="mds://core:7776/"
):
    from gcl_sdk.agents.universal.drivers import pool as pool_base

    cluster = storage_models.StorageCluster(
        uuid=sys_uuid.uuid4(),
        name=name,
        driver_spec=pool_base.RawstorStorageClusterDriverSpec(
            endpoint=endpoint,
        ),
        status=ua_pool.MachinePoolStatus.ACTIVE.value,
        agent=sys_uuid.uuid4(),
        storage_pools=[_storage_pool(name, tier, ephemeral, capacity_usable)],
        capacity_info={
            "reported_at": time.time(),
            "objects": {},
            "nodes": [
                {
                    "uuid": str(sys_uuid.uuid4()),
                    "failure_domain_path": "server1",
                    "available": capacity_usable << 30,
                }
            ],
        },
    )
    cluster.storage_pools[0].driver_spec = ua_pool.rawstor_specs.RawstorPoolDriverSpec(
        mirrors=1
    )
    cluster.save = lambda: None
    return cluster


@pytest.fixture(autouse=True)
def no_storage_clusters(monkeypatch):
    """By default there are no StorageClusters - placement only ever
    considers the pool's own local storage_pools, same as before
    two-tier scheduling was introduced. Tests that care about clusters
    override this explicitly.
    """
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [])
    for model in (
        storage_select.ua_models.TargetResource,
        storage_select.ua_models.Resource,
    ):
        monkeypatch.setattr(
            model, "objects", mock.MagicMock(get_all=mock.MagicMock(return_value=[]))
        )
    monkeypatch.setattr(
        models.MachineVolume,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
    )


@pytest.fixture
def scheduler(monkeypatch):
    monkeypatch.setattr(
        service.sql_utils, "savepoint", lambda **kwargs: contextlib.nullcontext()
    )
    return service.SchedulerService(
        pool_filters=[],
        pool_weighters=[],
        machine_filters=[],
        machine_weighters=[],
    )


class TestPlaceVolumeIntoPoolFallback:
    """A full exact-tier candidate must not block reuse of a different,
    still-fitting candidate.
    """

    def test_falls_back_to_a_fitting_candidate_when_the_exact_match_is_full(
        self, scheduler
    ):
        warm_pool = _storage_pool(
            "warm-pool",
            ic.DiskTier.WARM.value,
            False,
            capacity_usable=10,
            capacity_provisioned=10,
        )
        cold_pool = _storage_pool(
            "cold-pool",
            ic.DiskTier.COLD.value,
            False,
            capacity_usable=20,
            capacity_provisioned=19,
        )

        warm_volume = _machine_volume(
            "img1", 10, ic.DiskTier.WARM.value, False, "warm-pool"
        )
        cold_volume = _machine_volume(
            "img1", 19, ic.DiskTier.COLD.value, False, "cold-pool"
        )

        pool = _machine_pool_bundle([warm_pool, cold_pool], [warm_volume, cold_volume])
        requested = _requested_volume("img1", 20, ic.DiskTier.WARM.value, False)

        # The exact (warm) match has no room for the resize and no pool
        # has 20GiB free for a brand new volume either - reuse must fall
        # through to the cold volume instead of raising.
        result = scheduler._place_volume_into_pool(requested, pool)

        assert result.uuid == cold_volume.uuid
        assert cold_pool.available == 0
        assert warm_volume in pool.volumes

    def test_raises_when_the_project_predates_the_fix(self, scheduler):
        """Sanity check: with no fallback candidate at all, scheduling
        genuinely has nowhere to go and must still raise.
        """
        warm_pool = _storage_pool(
            "warm-pool",
            ic.DiskTier.WARM.value,
            False,
            capacity_usable=10,
            capacity_provisioned=10,
        )
        warm_volume = _machine_volume(
            "img1", 10, ic.DiskTier.WARM.value, False, "warm-pool"
        )
        pool = _machine_pool_bundle([warm_pool], [warm_volume])
        requested = _requested_volume("img1", 20, ic.DiskTier.WARM.value, False)

        with pytest.raises(ValueError, match="No storage pool"):
            scheduler._place_volume_into_pool(requested, pool)


class TestPlaceVolumeIntoPoolActualTier:
    """Reuse candidates must be classified by the tier of the pool they
    actually live on, not the tier they were originally requested with.
    """

    def test_prefers_the_volume_actually_on_the_matching_pool(self, scheduler):
        hot_pool = _storage_pool(
            "hot-pool", ic.DiskTier.HOT.value, False, capacity_usable=100
        )
        cold_pool = _storage_pool(
            "cold-pool", ic.DiskTier.COLD.value, False, capacity_usable=100
        )

        # Recorded as "hot" (the original request) but a soft-match
        # fallback actually placed it on cold-pool.
        misplaced = _machine_volume(
            "img1", 10, ic.DiskTier.HOT.value, False, "cold-pool"
        )
        # Recorded as "cold" but actually sitting on hot-pool.
        genuine = _machine_volume("img1", 10, ic.DiskTier.COLD.value, False, "hot-pool")

        pool = _machine_pool_bundle([hot_pool, cold_pool], [misplaced, genuine])
        requested = _requested_volume("img1", 10, ic.DiskTier.HOT.value, False)

        result = scheduler._place_volume_into_pool(requested, pool)

        assert result.uuid == genuine.uuid


class TestPlaceVolumeIntoPoolBrokenCandidates:
    """A reuse candidate whose actual storage pool can't be determined
    (predates storage_pool tracking, or was pinned to a pool that no
    longer exists) is skipped rather than guessed at - a scheduled
    volume always knows where it lives, so this should be rare, and
    reusing the wrong one would silently misaccount capacity.
    """

    def test_skips_a_candidate_whose_pool_no_longer_exists(self, scheduler):
        # "ghost-pool" was renamed/removed after this volume was pinned
        # to it - _find_storage_pool_by_name can no longer resolve it.
        good_pool = _storage_pool(
            "good-pool", ic.DiskTier.WARM.value, False, capacity_usable=100
        )
        stale_volume = _machine_volume(
            "img1", 10, ic.DiskTier.WARM.value, False, "ghost-pool"
        )
        good_volume = _machine_volume(
            "img1", 10, ic.DiskTier.WARM.value, False, "good-pool"
        )

        pool = _machine_pool_bundle([good_pool], [stale_volume, good_volume])
        requested = _requested_volume("img1", 10, ic.DiskTier.WARM.value, False)

        # Must not raise despite the first candidate's pool being
        # unresolvable - it must be skipped in favor of the next one.
        result = scheduler._place_volume_into_pool(requested, pool)

        assert result.uuid == good_volume.uuid
        assert result.storage_pool == "good-pool"

    def test_legacy_volume_with_no_pinned_pool_is_not_reused(self, scheduler):
        # Can't tell which pool a legacy (pre-migration) volume with
        # storage_pool unset actually lives on - rather than guessing
        # via a fresh soft match, skip it and create a new volume.
        only_pool = _storage_pool(
            "only-pool", ic.DiskTier.WARM.value, False, capacity_usable=100
        )
        legacy_volume = models.MachineVolume(
            uuid=sys_uuid.uuid4(),
            project_id=sys_uuid.uuid4(),
            size=10,
            image="img1",
            tier=ic.DiskTier.WARM.value,
            ephemeral=False,
            storage_pool=None,
        )

        pool = _machine_pool_bundle([only_pool], [legacy_volume])
        requested = _requested_volume("img1", 10, ic.DiskTier.WARM.value, False)

        result = scheduler._place_volume_into_pool(requested, pool)

        assert result.uuid != legacy_volume.uuid
        assert result.storage_pool == "only-pool"
        # The legacy volume is left alone, not consumed.
        assert legacy_volume in pool.volumes


@pytest.mark.parametrize("ephemeral", [True, False])
def test_reuse_never_crosses_ephemeral_policy(scheduler, ephemeral):
    wrong = _storage_pool("wrong", ic.DiskTier.WARM.value, not ephemeral, 100)
    matching = _storage_pool("matching", ic.DiskTier.COLD.value, ephemeral, 100)
    idle = _machine_volume("img1", 10, ic.DiskTier.WARM.value, not ephemeral, "wrong")
    pool = _machine_pool_bundle([wrong, matching], [idle])
    request = _requested_volume("img1", 10, ic.DiskTier.WARM.value, ephemeral)
    result = scheduler._place_volume_into_pool(request, pool)
    assert result.uuid == request.uuid
    assert result.storage_pool == "matching"
    assert pool.volumes == [idle]


def test_failed_disk_placement_restores_capacity_and_reuse_candidates(scheduler):
    storage = _storage_pool("local", ic.DiskTier.WARM.value, True, 5, 1)
    idle = _machine_volume("img1", 1, ic.DiskTier.WARM.value, True, "local")
    pool = _machine_pool_bundle([storage], [idle])
    first = _requested_volume("img1", 4, ic.DiskTier.WARM.value, True)
    second = _requested_volume(None, 10, ic.DiskTier.WARM.value, True)
    node = base.NodeBundle(None, [first, second])
    with pytest.raises(ValueError, match="No storage pool"):
        scheduler._allocate_node_volumes(node, pool)
    assert storage.capacity_provisioned == 1
    assert pool.volumes == [idle]
    assert idle.node_volume is None
    assert scheduler._allocate_node_volumes(base.NodeBundle(None, [first]), pool) == [
        idle
    ]


def test_scheduler_tries_next_compute_pool_after_disk_failure(scheduler, monkeypatch):

    first = _machine_pool_bundle(
        [_storage_pool("first", ic.DiskTier.WARM.value, True, 10)], []
    )
    second = _machine_pool_bundle(
        [_storage_pool("second", ic.DiskTier.WARM.value, False, 10)], []
    )
    node = base.NodeBundle(types.SimpleNamespace(uuid=sys_uuid.uuid4()), [])
    attempted = []

    def place(node, pool):
        attempted.append(pool)
        if pool is first:
            raise ValueError("No durable storage")

    monkeypatch.setattr(scheduler, "_place_node_into_pool", place)
    scheduler._schedule_on_pools([node], [first, second])
    assert attempted == [first, second]


def test_idle_machine_selection_skips_pool_without_requested_disk_policy(
    scheduler, monkeypatch
):

    unsuitable = _machine_pool_bundle([_storage_pool("cache", "WARM", True, 100)], [])
    suitable = _machine_pool_bundle([_storage_pool("durable", "WARM", False, 10)], [])
    machines = [
        base.MachineBundle(
            types.SimpleNamespace(
                uuid=sys_uuid.uuid4(),
                pool=p.pool.uuid,
                machine_type="VM",
                save=mock.Mock(),
            ),
            [],
        )
        for p in (unsuitable, suitable)
    ]
    node = base.NodeBundle(
        types.SimpleNamespace(
            uuid=sys_uuid.uuid4(),
            node_type=ua_pool.NodeType.VM,
            target_power_state=ua_pool.PowerState.ON.value,
            save=mock.Mock(),
        ),
        [_requested_volume(None, 10, "WARM", False)],
    )
    monkeypatch.setattr(scheduler, "_get_unscheduled_nodes", lambda: [node])
    monkeypatch.setattr(scheduler, "_get_idle_machines", lambda: machines)
    assert scheduler._schedule_on_existing_machines([unsuitable, suitable]) == []
    machines[0].machine.save.assert_not_called()
    machines[1].machine.save.assert_called_once()
    assert suitable.pool.storage_pools[0].capacity_provisioned == 10


def test_idle_machine_is_not_assigned_when_reservation_fails(scheduler, monkeypatch):

    pool = _machine_pool_bundle([_storage_pool("local", "WARM", True, 10)], [])
    machine = base.MachineBundle(
        types.SimpleNamespace(
            uuid=sys_uuid.uuid4(),
            pool=pool.pool.uuid,
            machine_type="VM",
            save=mock.Mock(),
        ),
        [],
    )
    node = base.NodeBundle(
        types.SimpleNamespace(
            uuid=sys_uuid.uuid4(),
            node_type=ua_pool.NodeType.VM,
            target_power_state=ua_pool.PowerState.ON.value,
            save=mock.Mock(),
        ),
        [],
    )
    monkeypatch.setattr(scheduler, "_get_unscheduled_nodes", lambda: [node])
    monkeypatch.setattr(scheduler, "_get_idle_machines", lambda: [machine])
    check = mock.Mock(side_effect=[True, False])
    monkeypatch.setattr(scheduler, "_machine_has_disk_capacity", check)
    assert scheduler._schedule_on_existing_machines([pool]) == []
    node.node.save.assert_not_called()
    machine.machine.save.assert_not_called()
    assert check.call_args.kwargs["reserve"] is True


def test_idle_machine_preflight_checks_total_disk_capacity_without_allocating(
    scheduler,
):

    pool = _machine_pool_bundle([_storage_pool("local", "WARM", True, 10)], [])
    node = base.NodeBundle(
        types.SimpleNamespace(uuid=sys_uuid.uuid4()),
        [
            _requested_volume(None, 6, "WARM", True),
            _requested_volume(None, 6, "WARM", True),
        ],
    )
    machine = base.MachineBundle(types.SimpleNamespace(pool=pool.pool.uuid), [])
    assert not scheduler._machine_has_disk_capacity(
        node, machine, {pool.pool.uuid: pool}
    )
    assert pool.pool.storage_pools[0].capacity_provisioned == 0


class TestPlaceVolumeIntoPoolWithClusters:
    """Local pools and active StorageClusters are equal candidates - the
    winner is whichever has more free capacity, not whichever is local.
    """

    def test_a_cluster_pool_wins_when_it_has_more_free_space(
        self, scheduler, monkeypatch
    ):
        small_local = _storage_pool(
            "small-local", ic.DiskTier.WARM.value, False, capacity_usable=20
        )
        big_cluster = _storage_cluster(
            "big-cluster", ic.DiskTier.WARM.value, False, capacity_usable=100
        )
        monkeypatch.setattr(storage_select, "_active_clusters", lambda: [big_cluster])

        pool = _machine_pool_bundle([small_local], [])
        requested = _requested_volume("img1", 10, ic.DiskTier.WARM.value, False)

        result = scheduler._place_volume_into_pool(requested, pool)

        assert result.storage_pool == str(big_cluster.storage_pools[0].uuid)
        assert result.storage_location == big_cluster.driver_spec.endpoint
        assert result.storage_policy["pool_uuid"] == result.storage_pool

    def test_a_local_pool_is_used_when_no_cluster_fits(self, scheduler, monkeypatch):
        local_pool = _storage_pool(
            "local", ic.DiskTier.WARM.value, False, capacity_usable=100
        )
        small_cluster = _storage_cluster(
            "small-cluster", ic.DiskTier.WARM.value, False, capacity_usable=5
        )
        monkeypatch.setattr(storage_select, "_active_clusters", lambda: [small_cluster])

        pool = _machine_pool_bundle([local_pool], [])
        requested = _requested_volume("img1", 10, ic.DiskTier.WARM.value, False)

        result = scheduler._place_volume_into_pool(requested, pool)

        assert result.storage_pool == "local"
        assert result.storage_location is None
        assert result.storage_policy == {}

    def test_only_a_cluster_is_available_and_no_local_pools_configured(
        self, scheduler, monkeypatch
    ):
        cluster = _storage_cluster(
            "only-cluster", ic.DiskTier.HOT.value, False, capacity_usable=50
        )
        monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])

        pool = _machine_pool_bundle([], [])
        requested = _requested_volume("img1", 10, ic.DiskTier.HOT.value, False)

        result = scheduler._place_volume_into_pool(requested, pool)

        assert result.storage_pool == str(cluster.storage_pools[0].uuid)
        assert result.storage_location == cluster.driver_spec.endpoint
        assert result.storage_policy == {
            "pool_uuid": result.storage_pool,
            "mirrors": 1,
            "failure_domain": cluster.storage_pools[0].driver_spec.failure_domain,
        }


def test_default_disk_selects_local_warm_pool_over_cold_rawstor(scheduler, monkeypatch):
    local = _storage_pool("local", ic.DiskTier.WARM.value, True, capacity_usable=100)
    remote = _storage_cluster(
        "rawstor", ic.DiskTier.COLD.value, True, capacity_usable=1000
    )
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [remote])
    volume = models.Volume(project_id=sys_uuid.uuid4(), size=10, image="img1")
    result = scheduler._place_volume_into_pool(
        volume, _machine_pool_bundle([local], [])
    )
    assert volume.tier == ic.DiskTier.WARM.value
    assert volume.ephemeral is True
    assert result.storage_pool == "local"


def test_failed_placement_restores_shared_rawstor_budget(scheduler, monkeypatch):
    cluster = _storage_cluster(
        "remote", ic.DiskTier.WARM.value, True, capacity_usable=6
    )
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    pool = _machine_pool_bundle([], [])
    previous = {"already-placed": 1 << 30}
    scheduler._storage_reservations = {str(cluster.uuid): dict(previous)}
    first = _requested_volume(None, 4, ic.DiskTier.WARM.value, True)
    second = _requested_volume(None, 3, ic.DiskTier.WARM.value, True)
    with pytest.raises(ValueError, match="No storage pool"):
        scheduler._allocate_node_volumes(base.NodeBundle(None, [first, second]), pool)
    assert scheduler._storage_reservations == {str(cluster.uuid): previous}
    [placed] = scheduler._allocate_node_volumes(base.NodeBundle(None, [first]), pool)
    assert placed.storage_pool == str(cluster.storage_pools[0].uuid)
    assert scheduler._storage_reservations == {
        str(cluster.uuid): {**previous, str(first.uuid): 4 << 30}
    }


def test_cluster_pool_names_need_not_be_unique_across_clusters(scheduler, monkeypatch):
    small = _storage_cluster(
        "same-name", ic.DiskTier.WARM.value, True, capacity_usable=5
    )
    big = _storage_cluster(
        "same-name", ic.DiskTier.WARM.value, True, capacity_usable=20
    )
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [small, big])
    request = _requested_volume(None, 10, ic.DiskTier.WARM.value, True)
    result = scheduler._place_volume_into_pool(request, _machine_pool_bundle([], []))
    assert result.storage_pool == str(big.storage_pools[0].uuid)


@pytest.mark.parametrize("sizes, fits", [([10], True), ([30, 30], False)])
def test_idle_machine_preflight_does_not_reserve_cluster_space(
    scheduler, monkeypatch, sizes, fits
):

    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=50)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    scheduler._storage_reservations = {str(cluster.uuid): {"previous": 1 << 30}}
    pool = _machine_pool_bundle([], [])
    node = base.NodeBundle(
        types.SimpleNamespace(uuid=sys_uuid.uuid4()),
        [_requested_volume(None, size, "COLD", False) for size in sizes],
    )
    machine = base.MachineBundle(types.SimpleNamespace(pool=pool.pool.uuid), [])
    assert (
        scheduler._machine_has_disk_capacity(node, machine, {pool.pool.uuid: pool})
        is fits
    )
    assert scheduler._storage_reservations == {str(cluster.uuid): {"previous": 1 << 30}}
    assert cluster.storage_pools[0].capacity_provisioned == 0


def test_idle_machine_reuse_preflight_does_not_save_cluster(scheduler, monkeypatch):

    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=50)
    cluster.save = mock.MagicMock()
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    pool = _machine_pool_bundle(
        [],
        [
            _machine_volume(
                "image", 5, "COLD", False, str(cluster.storage_pools[0].uuid)
            )
        ],
    )
    node = base.NodeBundle(
        types.SimpleNamespace(uuid=sys_uuid.uuid4()),
        [_requested_volume("image", 10, "COLD", False)],
    )
    machine = base.MachineBundle(types.SimpleNamespace(pool=pool.pool.uuid), [])
    assert scheduler._machine_has_disk_capacity(node, machine, {pool.pool.uuid: pool})
    cluster.save.assert_not_called()
    assert pool.volumes[0].node_volume is None
    assert cluster.storage_pools[0].capacity_provisioned == 0


def test_committed_idle_placement_reserves_remote_space(scheduler, monkeypatch):

    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=15)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    pool = _machine_pool_bundle([], [])
    machine = base.MachineBundle(types.SimpleNamespace(pool=pool.pool.uuid), [])

    def request():
        return base.NodeBundle(
            types.SimpleNamespace(uuid=sys_uuid.uuid4()),
            [_requested_volume(None, 10, "COLD", False)],
        )

    original = request()
    assert scheduler._machine_has_disk_capacity(
        original, machine, {pool.pool.uuid: pool}, reserve=True
    )
    scheduler._place_volume_into_pool(original.volumes[0], pool)
    assert not scheduler._machine_has_disk_capacity(
        request(), machine, {pool.pool.uuid: pool}
    )


def test_unprepared_hypervisor_cannot_receive_remote_disks(scheduler, monkeypatch):
    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=50)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    pool = _machine_pool_bundle([], [])
    pool.pool.driver_spec = ua_pool.DummyPoolDriverSpec()
    with pytest.raises(ValueError, match="No storage pool"):
        scheduler._place_volume_into_pool(
            _requested_volume(None, 1, "COLD", False), pool
        )


def test_assigned_pool_remains_resolvable_while_cluster_reconciles(monkeypatch):

    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=50)
    cluster.status = "IN_PROGRESS"
    cluster.capacity_info["reported_at"] = 0
    selected = cluster.storage_pools[0]
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [])
    monkeypatch.setattr(
        storage_models.StoragePool,
        "objects",
        mock.MagicMock(
            get_all=mock.MagicMock(
                return_value=[types.SimpleNamespace(cluster=cluster.uuid)]
            )
        ),
    )
    monkeypatch.setattr(
        storage_models.StorageCluster,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[cluster])),
    )
    assert (
        storage_select.find_storage_pool_by_name_with_clusters([], str(selected.uuid))[
            1
        ]
        is cluster
    )
    assert (
        storage_select.select_storage_pool_with_clusters([], "COLD", False, 1) is None
    )


def test_assigned_pool_growth_requires_fresh_capacity(monkeypatch):
    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=50)
    cluster.capacity_info["reported_at"] = 0
    selected = cluster.storage_pools[0]
    monkeypatch.setattr(storage_select, "_registered_cluster", lambda _: cluster)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    assert (
        storage_select.select_storage_pool_with_clusters(
            [], "COLD", False, 1, assigned_name=str(selected.uuid)
        )
        is None
    )
    assert (
        storage_select.select_storage_pool_with_clusters(
            [], "COLD", False, 0, assigned_name=str(selected.uuid)
        )[1]
        is cluster
    )


@pytest.mark.parametrize("status", ["IN_PROGRESS", "MAINTENANCE", "DISABLED"])
def test_fresh_inactive_assigned_cluster_cannot_grow(monkeypatch, status):
    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=50)
    cluster.status = status
    selected = cluster.storage_pools[0]
    monkeypatch.setattr(storage_select, "_registered_cluster", lambda _: cluster)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    assert (
        storage_select.select_storage_pool_with_clusters(
            [], "COLD", False, 1, assigned_name=str(selected.uuid)
        )
        is None
    )
    assert (
        storage_select.select_storage_pool_with_clusters(
            [], "COLD", False, 0, assigned_name=str(selected.uuid)
        )[1]
        is cluster
    )


@pytest.mark.parametrize(
    "resource_model",
    [storage_select.ua_models.TargetResource, storage_select.ua_models.Resource],
)
def test_orphaned_volume_keeps_capacity_reserved(monkeypatch, resource_model):

    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=10)
    selected = cluster.storage_pools[0]
    volume_uuid = sys_uuid.uuid4()
    resource = types.SimpleNamespace(
        uuid=volume_uuid, value={"storage_pool": str(selected.uuid), "size": 8}
    )
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    monkeypatch.setattr(
        resource_model,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[resource])),
    )
    assert (
        storage_select.select_storage_pool_with_clusters([], "COLD", False, 3) is None
    )
    # SQL, desired, actual and staged entries describe the same allocation.
    monkeypatch.setattr(
        models.MachineVolume,
        "objects",
        mock.MagicMock(
            get_all=mock.MagicMock(
                return_value=[
                    types.SimpleNamespace(
                        uuid=volume_uuid,
                        size=8,
                        storage_pool=str(selected.uuid),
                        storage_backend="rawstor",
                        pool=None,
                    )
                ]
            )
        ),
    )
    other = (
        storage_select.ua_models.Resource
        if resource_model is storage_select.ua_models.TargetResource
        else storage_select.ua_models.TargetResource
    )
    monkeypatch.setattr(
        other,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[resource])),
    )
    assert (
        storage_select.select_storage_pool_with_clusters(
            [],
            "COLD",
            False,
            2,
            staged={str(cluster.uuid): {str(volume_uuid): 8 << 30}},
        )
        is not None
    )
    # Once inventory includes the object, do not debit it again.
    cluster.capacity_info["objects"][str(volume_uuid)] = 8 << 30
    assert (
        storage_select.select_storage_pool_with_clusters([], "COLD", False, 3)
        is not None
    )


def test_future_capacity_report_is_not_fresh(monkeypatch):

    monkeypatch.setattr(storage_select.time, "time", lambda: 1000)
    assert not storage_select.capacity_is_fresh(
        types.SimpleNamespace(capacity_info={"reported_at": 1001})
    )


def test_local_pool_lookup_does_not_scan_remote_ledger(monkeypatch):
    local = _storage_pool("local", "WARM", True, 10)
    query = mock.MagicMock(
        side_effect=AssertionError("must not query clusters for a local name")
    )
    monkeypatch.setattr(storage_select, "_active_clusters", query)
    assert storage_select.find_storage_pool_by_name_with_clusters([local], "local") == (
        local,
        None,
    )
    query.assert_not_called()


def test_resize_retains_unobserved_old_bytes(monkeypatch):

    cluster = _storage_cluster("shared", "COLD", False, capacity_usable=10)
    selected = cluster.storage_pools[0]
    identifier = sys_uuid.uuid4()
    monkeypatch.setattr(storage_select, "_registered_cluster", lambda _: cluster)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    monkeypatch.setattr(
        models.MachineVolume,
        "objects",
        mock.MagicMock(
            get_all=mock.MagicMock(
                return_value=[
                    types.SimpleNamespace(
                        uuid=identifier,
                        size=8,
                        storage_pool=str(selected.uuid),
                        storage_backend="rawstor",
                        pool=None,
                    ),
                    types.SimpleNamespace(
                        uuid=sys_uuid.uuid4(),
                        size=4,
                        storage_pool=str(selected.uuid),
                        storage_backend="rawstor",
                        pool=None,
                    ),
                ]
            )
        ),
    )
    for model in (
        storage_select.ua_models.TargetResource,
        storage_select.ua_models.Resource,
    ):
        monkeypatch.setattr(
            model, "objects", mock.MagicMock(get_all=mock.MagicMock(return_value=[]))
        )
    assert (
        storage_select.select_storage_pool_with_clusters(
            [],
            "COLD",
            False,
            2,
            assigned_name=str(selected.uuid),
            exclude_volume=identifier,
        )
        is None
    )


def test_idle_reservation_preserves_local_budget(scheduler):

    pool = _machine_pool_bundle([_storage_pool("local", "WARM", True, 10)], [])
    machine = base.MachineBundle(types.SimpleNamespace(pool=pool.pool.uuid), [])
    first = _requested_volume(None, 6, "WARM", True)
    second = _requested_volume(None, 6, "WARM", True)
    assert scheduler._machine_has_disk_capacity(
        base.NodeBundle(None, [first]), machine, {pool.pool.uuid: pool}, reserve=True
    )
    assert pool.pool.storage_pools[0].capacity_provisioned == 6
    assert str(first.uuid) in scheduler._idle_volume_allocations
    assert not scheduler._machine_has_disk_capacity(
        base.NodeBundle(None, [second]), machine, {pool.pool.uuid: pool}, reserve=True
    )
    assert pool.pool.storage_pools[0].capacity_provisioned == 6


@pytest.mark.parametrize("failed_save", ["node", "machine"])
@pytest.mark.parametrize("backend", ["local", "remote", "reusable"])
def test_idle_assignment_failure_restores_reservations_for_next_node(
    scheduler, monkeypatch, failed_save, backend
):

    local = _storage_pool("local", "WARM", True, 10)
    reusable = _machine_volume("image", 6, "WARM", True, "local")
    pool = _machine_pool_bundle(
        [local] if backend != "remote" else [],
        [reusable] if backend == "reusable" else [],
    )
    cluster = _storage_cluster("remote", "WARM", True, 10)
    monkeypatch.setattr(
        storage_select,
        "_active_clusters",
        lambda: [cluster] if backend == "remote" else [],
    )
    machine = base.MachineBundle(
        types.SimpleNamespace(
            uuid=sys_uuid.uuid4(),
            pool=pool.pool.uuid,
            machine_type="VM",
            node=None,
            status="ACTIVE",
            target_power_state="OFF",
            save=mock.Mock(),
        ),
        [],
    )
    nodes = [
        base.NodeBundle(
            types.SimpleNamespace(
                uuid=sys_uuid.uuid4(),
                node_type=ua_pool.NodeType.VM,
                status="NEW",
                target_power_state="ON",
                save=mock.Mock(),
            ),
            [_requested_volume("image", 6, "WARM", True)],
        )
        for _ in range(2)
    ]
    scheduler._storage_reservations = {"unrelated": {"disk": 100}}
    scheduler._idle_volume_allocations = {"existing": object()}
    if failed_save == "node":
        nodes[0].node.save.side_effect = RuntimeError("save failed")
    else:
        machine.machine.save.side_effect = [RuntimeError("save failed"), None]
    monkeypatch.setattr(scheduler, "_get_unscheduled_nodes", lambda: nodes)
    monkeypatch.setattr(scheduler, "_get_idle_machines", lambda: [machine])

    assert scheduler._schedule_on_existing_machines([pool]) == []

    assert nodes[0].node.status == "NEW"
    assert nodes[1].node.status == "SCHEDULED"
    assert machine.machine.node == nodes[1].node.uuid
    assert str(nodes[0].volumes[0].uuid) not in scheduler._idle_volume_allocations
    assert str(nodes[1].volumes[0].uuid) in scheduler._idle_volume_allocations
    assert scheduler._storage_reservations["unrelated"] == {"disk": 100}
    if backend == "remote":
        assert scheduler._storage_reservations[str(cluster.uuid)] == {
            str(nodes[1].volumes[0].uuid): 6 << 30
        }
    elif backend == "local":
        assert local.capacity_provisioned == 6
    else:
        assert reusable.node_volume is None


def test_existing_remote_volume_is_not_reused_after_local_name_collision(
    scheduler, monkeypatch
):
    cluster = _storage_cluster("remote", "WARM", True, 100)
    remote_pool = cluster.storage_pools[0]
    local = _storage_pool(str(remote_pool.uuid), "WARM", True, 100)
    volume = _machine_volume("image", 6, "WARM", True, str(remote_pool.uuid))
    volume.storage_backend = "rawstor"
    pool = _machine_pool_bundle([local], [volume])
    monkeypatch.setattr(storage_select, "_registered_cluster", lambda _: cluster)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    selected = scheduler._existing_storage_pool(pool, volume)
    assert selected[1] is cluster
    result = scheduler._place_volume_into_pool(
        _requested_volume("image", 6, "WARM", True), pool
    )
    assert result.uuid != volume.uuid
    assert volume in pool.volumes


def test_builder_keeps_remote_assignment_when_local_pool_name_collides(monkeypatch):

    cluster = _storage_cluster("remote", "COLD", False, 100)
    remote = cluster.storage_pools[0]
    local = _storage_pool(str(remote.uuid), "COLD", False, 100)
    pool = _machine_pool_bundle([local], [])
    volume = models.MachineVolume(
        project_id=sys_uuid.uuid4(),
        size=8,
        storage_pool=str(remote.uuid),
        storage_backend="rawstor",
    )
    monkeypatch.setattr(storage_select, "_registered_cluster", lambda _: cluster)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    builder = object.__new__(pool_builder.PoolBuilderService)
    assert builder._select_storage_pool(pool.pool, volume, 1)[1] is cluster
    volume.storage_backend = "local"
    assert builder._select_storage_pool(pool.pool, volume, 1) == (local, None)


@pytest.mark.parametrize("failed_save", ["machine", "volume"])
@pytest.mark.parametrize("backend", ["local", "remote", "reusable"])
def test_new_vm_persistence_failure_restores_allocations(
    scheduler, monkeypatch, failed_save, backend
):

    local = _storage_pool("local", "WARM", True, 10, 4 if backend == "reusable" else 0)
    reusable = _machine_volume("image", 4, "WARM", True, "local")
    pool = _machine_pool_bundle(
        [local] if backend != "remote" else [],
        [reusable] if backend == "reusable" else [],
    )
    pool.pool.avail_cores, pool.pool.avail_ram = 8, 8192
    cluster = _storage_cluster("remote", "WARM", True, 10)
    monkeypatch.setattr(
        storage_select,
        "_active_clusters",
        lambda: [cluster] if backend == "remote" else [],
    )
    scheduler._storage_reservations = {str(cluster.uuid): {"existing": 1 << 30}}
    node = base.NodeBundle(
        types.SimpleNamespace(
            uuid=sys_uuid.uuid4(),
            name="vm",
            cores=1,
            ram=1024,
            project_id=sys_uuid.uuid4(),
            target_power_state="ON",
        ),
        [
            _requested_volume("image", 6, "WARM", True),
            _requested_volume(None, 1, "WARM", True),
        ],
    )
    machine_save = mock.Mock(
        side_effect=RuntimeError("machine save failed")
        if failed_save == "machine"
        else None
    )
    volume_save = mock.Mock(
        side_effect=[None, RuntimeError("volume save failed")]
        if failed_save == "volume"
        else None
    )
    monkeypatch.setattr(models.Machine, "save", machine_save)
    monkeypatch.setattr(models.MachineVolume, "save", volume_save)

    with pytest.raises(RuntimeError, match="save failed"):
        scheduler._place_node_into_pool(node, pool)

    assert not hasattr(node.node, "pool")
    assert pool.pool.avail_cores == 8 and pool.pool.avail_ram == 8192
    assert scheduler._storage_reservations == {str(cluster.uuid): {"existing": 1 << 30}}
    assert local.capacity_provisioned == (4 if backend == "reusable" else 0)
    assert pool.volumes == ([reusable] if backend == "reusable" else [])
    assert (
        reusable.node_volume is None
        and reusable.machine is None
        and reusable.pool is None
    )

    machine_save.side_effect = volume_save.side_effect = None
    scheduler._place_node_into_pool(node, pool)
    assert not hasattr(node.node, "pool")
    assert pool.pool.avail_cores == 7 and pool.pool.avail_ram == 7168
    if backend == "remote":
        assert (
            sum(scheduler._storage_reservations[str(cluster.uuid)].values()) == 8 << 30
        )
    else:
        assert local.capacity_provisioned == 7


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("failed_save", ["machine_volume", "volume"])
def test_failed_standalone_volume_assignment_restores_state(
    scheduler, monkeypatch, cached, failed_save
):

    storage_pool = _storage_pool("local", "COLD", False, 10)
    disk = _machine_volume("image", 2, "COLD", False, "local")
    pool = _machine_pool_bundle([storage_pool], [] if cached else [disk])
    request = _requested_volume("image", 4, "COLD", False)
    request.node = sys_uuid.uuid4()
    machine = types.SimpleNamespace(
        node=request.node, uuid=sys_uuid.uuid4(), pool=pool.pool.uuid
    )
    key = str(request.uuid)
    scheduler._idle_volume_allocations = {key: disk} if cached else {}
    scheduler._storage_reservations = {"existing": {"disk": 1}}

    def place(volume, bundle):
        bundle.volumes.remove(disk)
        storage_pool.allocate_capacity(2)
        scheduler._storage_reservations["new"] = {key: 4 << 30}
        disk.node_volume = volume.uuid
        return disk

    monkeypatch.setattr(scheduler, "_place_volume_into_pool", place)
    monkeypatch.setattr(
        scheduler,
        "_get_unscheduled_volumes",
        lambda: [types.SimpleNamespace(volume=request)],
    )
    monkeypatch.setattr(scheduler, "_get_machines_for_nodes", lambda nodes: [machine])
    before = (disk.node_volume, disk.pool, disk.machine, request.pool)
    fail = RuntimeError("save failed")
    disk_save = mock.MagicMock(
        side_effect=fail if failed_save == "machine_volume" else None
    )
    request_save = mock.MagicMock(side_effect=fail if failed_save == "volume" else None)
    monkeypatch.setattr(models.MachineVolume, "save", disk_save)
    monkeypatch.setattr(models.Volume, "save", request_save)

    scheduler._schedule_volume_on_pools([pool])

    disk_save.assert_called_once()
    assert request_save.call_count == (failed_save == "volume")
    assert (disk.node_volume, disk.pool, disk.machine, request.pool) == before
    assert pool.volumes == ([] if cached else [disk])
    assert storage_pool.capacity_provisioned == 0
    assert scheduler._storage_reservations == {"existing": {"disk": 1}}
    assert scheduler._idle_volume_allocations == ({key: disk} if cached else {})


def test_nil_project_can_select_rawstor(scheduler, monkeypatch):
    cluster = _storage_cluster("rawstor", "COLD", False, capacity_usable=100)
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: [cluster])
    bundle = _machine_pool_bundle([], [])
    volume = models.Volume(
        project_id=sys_uuid.UUID(int=0), size=8, tier="COLD", ephemeral=False
    )

    selected, owner = scheduler._select_storage_pool(bundle, volume)
    assert owner is cluster
    assert selected is cluster.storage_pools[0]


def test_assigned_budget_includes_siblings_without_scanning_other_clusters(monkeypatch):
    cluster = _storage_cluster("shared", "COLD", False, 10)
    selected = cluster.storage_pools[0]
    sibling = _storage_cluster("sibling", "COLD", False, 10).storage_pools[0]
    cluster.storage_pools = [selected, sibling]
    monkeypatch.setattr(storage_select, "_registered_cluster", lambda _: cluster)
    monkeypatch.setattr(
        storage_select, "_active_clusters", mock.Mock(side_effect=AssertionError)
    )
    storage_select.ua_models.Resource.objects.get_all.return_value = [
        types.SimpleNamespace(
            uuid=sys_uuid.uuid4(), value={"storage_pool": str(sibling.uuid), "size": 6}
        )
    ]
    candidates = storage_select.collect_storage_pool_candidates(
        [], assigned_name=str(selected.uuid)
    )
    assert candidates == [(selected, cluster)]
    assert selected.available == 4
    assert sibling.available == 10


def test_candidate_queries_batch_all_pools_once(monkeypatch):
    clusters = [_storage_cluster(name, "COLD", False, 10) for name in ("one", "two")]
    monkeypatch.setattr(storage_select, "_active_clusters", lambda: clusters)
    storage_select.collect_storage_pool_candidates([])
    ids = [str(c.storage_pools[0].uuid) for c in clusters]
    models.MachineVolume.objects.get_all.assert_called_once_with(
        filters={"storage_pool": storage_select.dm_filters.In(ids)}
    )
    for model in (
        storage_select.ua_models.TargetResource,
        storage_select.ua_models.Resource,
    ):
        model.objects.get_all.assert_called_once_with(
            filters=storage_select.storage_capacity.volume_resource_filter(ids)
        )
