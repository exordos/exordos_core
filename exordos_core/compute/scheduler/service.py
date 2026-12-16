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

import contextlib
import copy
import logging
import random
import typing as tp
import uuid as sys_uuid

from gcl_looper.services import basic
from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool as ua_pool
from restalchemy.common import contexts
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import utils as sql_utils

from exordos_core.compute import constants as nc
from exordos_core.compute.dm import models
from exordos_core.compute.scheduler.driver import base
from exordos_core.storage import placement as storage_placement
from exordos_core.storage.scheduler import select as storage_select

LOG = logging.getLogger(__name__)
BUILDER_REBALANCE_RATE = 100
MACHINE_POOL_CAP = "pool"


class SchedulerService(basic.BasicService):
    def __init__(
        self,
        pool_filters: tp.List[base.MachinePoolAbstractFilter],
        pool_weighters: tp.List[base.MachinePoolAbstractWeighter],
        machine_filters: tp.List[base.MachineAbstractFilter],
        machine_weighters: tp.List[base.MachineAbstractWeighter],
        iter_min_period: int = 1,
        iter_pause: float = 0.1,
    ):
        super().__init__(iter_min_period, iter_pause)
        self._pool_filters = pool_filters
        self._pool_weighters = pool_weighters
        self._machine_filters = machine_filters
        self._machine_weighters = machine_weighters
        self._storage_reservations = {}
        self._idle_volume_allocations = {}
        self._placement_preview = False

    def _get_pool_builders(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.List[ua_models.UniversalAgent]:
        """Get all active builders."""
        return ua_models.UniversalAgent.objects.get_all(
            filters={
                "status": dm_filters.EQ(nc.BuilderStatus.ACTIVE.value),
                # TODO(akremenetsky): Add something like service type
                "name": dm_filters.Like("compute_pool_builder%"),
            },
            limit=limit,
        )

    def _get_in_update_machines(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.List[models.Machine]:
        """Get all in update machines."""
        return models.Machine.objects.get_all(
            filters={
                "pool": dm_filters.IsNot(None),
                "builder": dm_filters.Is(None),
                "build_status": dm_filters.EQ(nc.MachineBuildStatus.IN_BUILD.value),
            },
            limit=limit,
        )

    def _get_machines_for_nodes(
        self, nodes: tp.Collection[sys_uuid.UUID]
    ) -> tp.List[models.Machine]:
        """Get all machines for nodes."""
        return models.Machine.objects.get_all(
            filters={
                "node": dm_filters.In(nodes),
            },
        )

    def _get_unscheduled_nodes(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.Tuple[base.NodeBundle, ...]:
        unscheduled = models.UnscheduledNode.objects.get_all(limit=limit)

        if not unscheduled:
            return tuple()

        volumes = models.Volume.objects.get_all(
            filters={
                "node": dm_filters.In([u.uuid for u in unscheduled]),
            },
        )
        volume_map = {}
        for v in volumes:
            volume_map.setdefault(v.node, []).append(v)

        return tuple(
            base.NodeBundle(node=u.node, volumes=volume_map.get(u.uuid, []))
            for u in unscheduled
        )

    def _get_unscheduled_volumes(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.List[models.UnscheduledVolume]:
        """Get all unscheduled volumes."""
        return models.UnscheduledVolume.objects.get_all(limit=limit)

    def _get_idle_machines(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.Tuple[base.MachineBundle, ...]:
        idle = models.Machine.objects.get_all(
            filters={
                "node": dm_filters.Is(None),
                "status": dm_filters.EQ(ua_pool.MachineStatus.IDLE.value),
            },
            limit=limit,
        )

        if not idle:
            return tuple()

        volumes = models.MachineVolume.objects.get_all(
            filters={
                "machine": dm_filters.In([m.uuid for m in idle]),
            },
        )
        volume_map = {}
        for v in volumes:
            volume_map.setdefault(v.machine, []).append(v)

        return tuple(
            base.MachineBundle(machine=m, volumes=volume_map.get(m.uuid, []))
            for m in idle
        )

    def _get_unscheduled_pools(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.List[models.MachinePool]:
        """Get all unscheduled pools."""
        return models.MachinePool.objects.get_all(
            filters={"builder": dm_filters.Is(None)},
            limit=limit,
        )

    def _get_pools(
        self, limit: int = nc.DEF_SQL_LIMIT
    ) -> tp.List[base.MachinePoolBundle]:
        """Fetch pools and available volumes in the pools."""
        pools = models.MachinePool.objects.get_all(
            filters={
                "status": dm_filters.EQ(ua_pool.MachinePoolStatus.ACTIVE.value),
                "machine_type": dm_filters.EQ(ua_pool.NodeType.VM.value),
                "builder": dm_filters.IsNot(None),
            },
            limit=limit,
        )
        volumes = models.MachineVolume.objects.get_all(
            filters={
                "pool": dm_filters.In(p.uuid for p in pools),
                "machine": dm_filters.Is(None),
                "node_volume": dm_filters.Is(None),
            },
        )
        volume_map = {}
        for v in volumes:
            volume_map.setdefault(v.pool, []).append(v)

        return tuple(
            base.MachinePoolBundle(pool=p, volumes=volume_map.get(p.uuid, []))
            for p in pools
        )

    def _select_storage_pool(
        self,
        pool: base.MachinePoolBundle,
        volume: models.Volume,
        size: int | None = None,
    ) -> storage_select.PoolCandidate:
        """Select a storage pool for `volume`.

        `size` is passed separately (rather than using `volume.size`)
        since callers also use this for a resize's capacity delta.

        Local pools and active clusters are candidates. Tier is a soft
        preference and ephemeral must match.
        """
        size = volume.size if size is None else size
        names = [sp.name for sp in pool.pool.storage_pools]
        pools = [sp for sp in pool.pool.storage_pools if names.count(sp.name) == 1]
        result = storage_select.select_storage_pool_with_clusters(
            pools,
            volume.tier,
            volume.ephemeral,
            size,
            staged=self._storage_reservations,
            exclude_volume=volume.uuid,
            allow_remote=isinstance(
                pool.pool.driver_spec, ua_pool.ExordosLocalHyperDriverSpec
            ),
        )
        if result is not None:
            if self._placement_preview and result[1] is not None:
                return copy.deepcopy(result[0]), result[1]
            return result

        raise ValueError(
            f"No storage pool with {size}GiB free capacity in pool {pool.pool.uuid}"
        )

    def _find_storage_pool_by_name(
        self, pool: base.MachinePoolBundle, name: str, assigned_backend=None
    ) -> storage_select.PoolCandidate:
        result = storage_select.find_storage_pool_by_name_with_clusters(
            pool.pool.storage_pools, name, assigned_backend=assigned_backend
        )
        if result is None:
            raise ValueError(f"Unknown storage pool {name!r} in pool {pool.pool.uuid}")

        if self._placement_preview and result[1] is not None:
            return copy.deepcopy(result[0]), result[1]
        return result

    def _build_machine_volume(
        self, pool: base.MachinePoolBundle, volume: models.Volume
    ) -> models.MachineVolume:
        storage_pool, cluster = self._select_storage_pool(pool, volume)
        storage_pool.allocate_capacity(volume.size)
        if cluster is not None:
            self._storage_reservations.setdefault(str(cluster.uuid), {})[
                str(volume.uuid)
            ] = volume.size << 30

        pool_volume = models.MachineVolume(
            uuid=volume.uuid,
            name=str(volume.uuid),
            index=volume.index,
            size=volume.size,
            image=volume.image,
            boot=volume.boot,
            label=volume.label,
            device_type=volume.device_type,
            tier=volume.tier,
            ephemeral=volume.ephemeral,
            node_volume=volume.uuid,
            project_id=volume.project_id,
        )
        storage_placement.pin_storage(pool_volume, storage_pool, cluster)

        return pool_volume

    def _existing_storage_pool(
        self, pool: base.MachinePoolBundle, pool_volume: models.MachineVolume
    ) -> tp.Optional[storage_select.PoolCandidate]:
        """The storage pool `pool_volume` actually lives on, if known."""
        if not pool_volume.storage_pool:
            return None

        try:
            return self._find_storage_pool_by_name(
                pool,
                pool_volume.storage_pool,
                assigned_backend=pool_volume.storage_backend,
            )
        except ValueError:
            return None

    def _place_volume_into_pool(
        self, volume: models.Volume, pool: base.MachinePoolBundle
    ) -> models.MachineVolume:
        """Place a volume into a pool.

        The scheduling operation has been completed. A particular pool
        has been selected for the volume. Now we need to place the volume
        into the pool.
        """

        # Don't waste time on volumes without an image.
        # Create a new volume.
        if volume.image is None:
            return self._build_machine_volume(pool, volume)

        volumes = []
        for pool_volume in pool.volumes:
            # A RawStor object belongs to its original project and disk.
            if pool_volume.storage_backend == "rawstor":
                continue
            # We can take less than required size and resize it later
            # NOTE(akremenetsky): Need to think about target fileds for
            # volumes. Is the size is a target or actual field?
            if pool_volume.image != volume.image or pool_volume.size > volume.size:
                continue

            # A volume that's actually been scheduled always knows which
            # storage pool it lives on. If it doesn't (predates
            # storage_pool tracking) or that pool no longer exists
            # (renamed/removed), there's no way to tell where its data
            # actually is - skip it rather than guessing, and let a
            # fresh volume be created instead.
            existing = self._existing_storage_pool(pool, pool_volume)
            if existing is None or existing[1] is not None:
                continue
            actual_pool = existing[0]
            if actual_pool.ephemeral != volume.ephemeral:
                continue

            # Classify by the tier of the pool the volume is actually on,
            # not the tier it was originally requested with: a soft-match
            # fallback (see _select_storage_pool) can place a volume on a
            # pool with different tier/ephemeral than pool_volume.tier/
            # .ephemeral, which only ever record the original request.
            volumes.append((pool_volume, actual_pool))

        # Prefer the requested tier, then the smallest required growth.
        volumes.sort(
            key=lambda pair: (pair[1].tier != volume.tier, volume.size - pair[0].size)
        )
        for pool_volume, storage_pool in volumes:
            need_size = volume.size - pool_volume.size
            # Not enough space for the resize - try the next candidate
            # instead of giving up on reuse altogether.
            if need_size and storage_pool.available < need_size:
                continue

            # Allocate additional space for the volume
            storage_pool.allocate_capacity(need_size)

            # Remove the volume from the pool
            pool.volumes.remove(pool_volume)
            LOG.debug(
                "Found machine volume %s for node volume %s",
                pool_volume,
                volume,
            )

            pool_volume.node_volume = volume.uuid
            return pool_volume

        # No idle volume could be reused - create a new one.
        return self._build_machine_volume(pool, volume)

    def _allocate_node_volumes(
        self, node: base.NodeBundle, pool: base.MachinePoolBundle
    ) -> list[models.MachineVolume]:
        capacities = [(sp, sp.capacity_provisioned) for sp in pool.pool.storage_pools]
        idle_volumes = list(pool.volumes)
        owners = [(volume, volume.node_volume) for volume in idle_volumes]
        reservations = {
            cluster: dict(objects)
            for cluster, objects in self._storage_reservations.items()
        }
        try:
            return [
                self._place_volume_into_pool(volume, pool) for volume in node.volumes
            ]
        except Exception:
            self._storage_reservations = reservations
            for storage_pool, capacity in capacities:
                storage_pool.capacity_provisioned = capacity
            pool.volumes[:] = idle_volumes
            for volume, owner in owners:
                volume.node_volume = owner
            raise

    def _place_node_into_pool(
        self, node: base.NodeBundle, pool: base.MachinePoolBundle
    ) -> None:
        from exordos_core.network import routed
        from exordos_core.network.contracts import atomic_session

        if routed.candidate(node.node, pool.pool) is not None:
            with atomic_session(models.Node._get_engine()) as session:
                session.execute(
                    "SELECT uuid FROM nodes WHERE uuid=%s FOR UPDATE",
                    (str(node.node.uuid),),
                )
                routed.bind(node.node, pool.pool, session)
                return self._save_node_into_pool(node, pool)
        return self._save_node_into_pool(node, pool)

    def _save_node_into_pool(
        self, node: base.NodeBundle, pool: base.MachinePoolBundle
    ) -> None:
        """Place a node into a pool.

        The scheduling operation has been completed. A particular pool
        has been selected for the node. Now we need to place the node
        into the pool.
        """
        # Prepare the machine
        machine_uuid = node.node.uuid
        machine = models.Machine(
            uuid=machine_uuid,
            firmware_uuid=machine_uuid,
            name=node.node.name,
            cores=node.node.cores,
            ram=node.node.ram,
            node=node.node.uuid,
            project_id=node.node.project_id,
            machine_type=ua_pool.NodeType.VM.value,
            status=ua_pool.MachineStatus.SCHEDULED.value,
            target_power_state=node.node.target_power_state,
        )

        capacities = [(sp, sp.capacity_provisioned) for sp in pool.pool.storage_pools]
        idle_volumes = list(pool.volumes)
        volume_state = [
            (volume, volume.node_volume, volume.pool, volume.machine)
            for volume in idle_volumes
        ]
        reservations = copy.deepcopy(self._storage_reservations)
        try:
            volume_allocations = self._allocate_node_volumes(node, pool)
            with sql_utils.savepoint(name="new_machine_assignment"):
                machine.pool = pool.pool.uuid
                machine.save()
                for volume in volume_allocations:
                    volume.pool = pool.pool.uuid
                    volume.machine = machine_uuid
                    volume.save()
        except Exception:
            self._storage_reservations = reservations
            for storage_pool, capacity in capacities:
                storage_pool.capacity_provisioned = capacity
            pool.volumes[:] = idle_volumes
            for volume, owner, original_pool, original_machine in volume_state:
                volume.node_volume = owner
                volume.pool = original_pool
                volume.machine = original_machine
            raise

        LOG.info(
            "The machine %s scheduled to %s pool",
            machine.uuid,
            pool.pool.uuid,
        )

        # Actualize pool after scheduling machine to it.
        # We need consider the machine we just scheduled
        # for next machines in this cycle
        pool.pool.avail_cores -= machine.cores
        pool.pool.avail_ram -= machine.ram

    def _hypervisor_nodes(self) -> tp.Set[sys_uuid.UUID]:
        """Nodes that *are* a hypervisor rather than run on one.

        `register-agent` gives the host's agent a node for its identity; it is
        not a workload and would otherwise fail scheduling forever.
        """
        return {
            pool.hypervisor_node
            for pool in models.MachinePool.objects.get_all()
            if pool.hypervisor_node is not None
        }

    @staticmethod
    def _network_matches_pool(node, pool):
        from exordos_core.network import routed

        ports = models.Port.objects.get_all(filters={"node": dm_filters.EQ(node.uuid)})
        segment = routed.candidate(node, pool)
        if segment is False:
            return False
        if not ports and segment is not None:
            return True
        cloud = pool.is_cloud
        for port in ports:
            subnet = models.Subnet.objects.get_one(
                filters={"uuid": dm_filters.EQ(port.subnet)}
            )
            network = models.Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(subnet.network)}
            )
            if getattr(
                network, "owner_network", None
            ) is not None or network.driver_state.get("routed_segments"):
                segment = routed.owner(subnet=subnet.uuid)
                if (
                    segment is not None
                    and str(pool.uuid) not in segment.definition["hypervisors"]
                ):
                    return False
            spec = network.driver_spec
            if spec.get("driver") == "cloud":
                if not cloud or str(spec.get("connection")) != str(pool.uuid):
                    return False
            elif cloud:
                return False
        return bool(ports) if cloud else True

    def _machine_has_disk_capacity(self, node, machine, pools, reserve=False):
        if not node.volumes:
            return True
        pool = pools.get(machine.machine.pool)
        if pool is None:
            return False
        # Run the same placement algorithm on a copy: sum all allocations,
        # including reusable disks, without changing real capacity or ownership.
        candidate = copy.deepcopy(pool)
        preview = copy.copy(self)
        preview._placement_preview = True
        preview._storage_reservations = copy.deepcopy(self._storage_reservations)
        try:
            allocations = preview._allocate_node_volumes(node, candidate)
        except ValueError:
            return False
        if reserve:
            self._storage_reservations = preview._storage_reservations
            for original, planned in zip(
                pool.pool.storage_pools, candidate.pool.storage_pools, strict=False
            ):
                original.capacity_provisioned = planned.capacity_provisioned
            pool.volumes[:] = candidate.volumes
            self._idle_volume_allocations.update(
                {str(v.node_volume): v for v in allocations}
            )
        return True

    def _schedule_on_existing_machines(
        self, pools=None
    ) -> tp.Tuple[base.MachineBundle, ...]:
        from exordos_core.compute.scheduler.driver.filters.affinity import (
            DummySoftAntiAffinityFilter,
        )
        from exordos_core.network import routed
        from exordos_core.network.contracts import atomic_session

        hypervisors = self._hypervisor_nodes()
        unscheduled = tuple(
            u for u in self._get_unscheduled_nodes() if u.node.uuid not in hypervisors
        )

        # TODO(akremenetsky): Idle machines are limited by some number
        # in SQL query and it's maybe a problem if we have a lot of
        # idle machines. The fetched machines may be not suitable for
        # unscheduled nodes and we will create another machines.
        idle_machines = self._get_idle_machines()
        pools = {
            p.pool.uuid: p for p in (self._get_pools() if pools is None else pools)
        }

        idle_hws = [
            m
            for m in idle_machines
            if m.machine.machine_type == ua_pool.NodeType.HW.value
        ]
        idle_vms = [
            m
            for m in idle_machines
            if m.machine.machine_type == ua_pool.NodeType.VM.value
        ]
        vms = []

        for unscheduled_node in unscheduled:
            node: models.Node = unscheduled_node.node
            logical = (
                routed.requested_network(
                    node.properties.get_value("default_network"),
                    routed.placement_project(node),
                    allow_foreign=True,
                    allow_missing=True,
                )
                is not None
            )
            is_hw = node.node_type == ua_pool.NodeType.HW
            if is_hw:
                idle_machines = idle_hws
            else:
                idle_machines = idle_vms

            # Filtering. We filter out unsuitable machines. For instance,
            # machines that doesn't have enough cores or ram or some
            # placement constraints.
            for filter in self._machine_filters:
                idle_machines = filter.filter(unscheduled_node, idle_machines)

            idle_machines = [
                m
                for m in idle_machines
                if (
                    is_hw
                    or (
                        m.machine.pool in pools
                        and self._network_matches_pool(node, pools[m.machine.pool].pool)
                    )
                )
                and self._machine_has_disk_capacity(unscheduled_node, m, pools)
            ]
            if idle_machines and not is_hw:
                candidates = tuple(
                    p
                    for p in pools.values()
                    if self._network_matches_pool(node, p.pool)
                )
                for selector in self._pool_filters:
                    candidates = tuple(selector.filter(unscheduled_node, candidates))
                feasible = {p.pool.uuid: p for p in candidates}
                feasible.update(
                    {m.machine.pool: pools[m.machine.pool] for m in idle_machines}
                )
                eligible = {
                    p.pool.uuid
                    for p in DummySoftAntiAffinityFilter().filter(
                        unscheduled_node, list(feasible.values())
                    )
                }
                idle_machines = [m for m in idle_machines if m.machine.pool in eligible]

            # There are no available HW machines for this node
            # This means we unable to proceed scheduling process
            # for this node.
            if not idle_machines and node.node_type == ua_pool.NodeType.HW:
                LOG.warning(
                    "No HW machines found to schedule node %s",
                    node.uuid,
                )
                if node.status != nc.NodeStatus.ERROR:
                    node.status = nc.NodeStatus.ERROR.value
                    node.description = "No suitable HW machines found"
                    node.save()
                continue

            # There are no available VM machines for this node
            # but it's not a problem. A virtual machine will be
            # created later.
            if not idle_machines and node.node_type == ua_pool.NodeType.VM:
                LOG.debug(
                    "No idle VM machines found to schedule node %s",
                    node.uuid,
                )
                vms.append(unscheduled_node)
                continue

            # Weighting. We weight machines and choose the best one.
            # Accumulate weights from all weighters.
            # So that the best pool has the highest weight
            accumulated_weights = [0.0] * len(idle_machines)
            for weighter in self._machine_weighters:
                weights = weighter.weight(idle_machines)
                accumulated_weights = [
                    w0 + w1 for w0, w1 in zip(accumulated_weights, weights, strict=True)
                ]

            # Choose the best machine, it means the one with the highest weight
            index = accumulated_weights.index(max(accumulated_weights))
            machine_bundle = idle_machines[index]

            pool = pools.get(machine_bundle.machine.pool)
            reservations = copy.deepcopy(self._storage_reservations)
            allocations = dict(self._idle_volume_allocations)
            capacities = (
                [(sp, sp.capacity_provisioned) for sp in pool.pool.storage_pools]
                if pool is not None
                else []
            )
            idle_volumes = list(pool.volumes) if pool is not None else []
            old_node_status = getattr(node, "status", None)
            old_node_pool = getattr(node, "pool", None)
            old_machine = {
                field: getattr(machine_bundle.machine, field, None)
                for field in ("node", "status", "target_power_state")
            }
            try:
                if not self._machine_has_disk_capacity(
                    unscheduled_node, machine_bundle, pools, reserve=True
                ):
                    continue
                machine_bundle.machine.node = node.uuid
                machine_bundle.machine.status = ua_pool.MachineStatus.SCHEDULED.value
                machine_bundle.machine.target_power_state = node.target_power_state
                node.status = nc.NodeStatus.SCHEDULED.value
                with (
                    atomic_session(models.Node._get_engine())
                    if logical
                    else contextlib.nullcontext(),
                    sql_utils.savepoint(name="idle_machine_assignment") as session,
                ):
                    if logical:
                        session.execute(
                            "SELECT uuid FROM nodes WHERE uuid=%s FOR UPDATE",
                            (str(node.uuid),),
                        )
                        routed.bind(
                            node, pools[machine_bundle.machine.pool].pool, session
                        )
                        node.pool = machine_bundle.machine.pool
                    node.save()
                    machine_bundle.machine.save()
                LOG.info(
                    "The node %s scheduled to %s machine",
                    node.uuid,
                    machine_bundle.machine.uuid,
                )
            except Exception:
                self._storage_reservations = reservations
                self._idle_volume_allocations = allocations
                for storage_pool, capacity in capacities:
                    storage_pool.capacity_provisioned = capacity
                if pool is not None:
                    pool.volumes[:] = idle_volumes
                node.status = old_node_status
                if logical:
                    node.pool = old_node_pool
                for field, value in old_machine.items():
                    setattr(machine_bundle.machine, field, value)
                LOG.exception("Error scheduling node %s", node.uuid)
                continue

            # Actualize idle machines
            if node.node_type == ua_pool.NodeType.HW.value:
                idle_hws.remove(machine_bundle)
            else:
                idle_vms.remove(machine_bundle)

        return vms

    def _schedule_on_pools(
        self,
        nodes: tp.Collection[base.NodeBundle],
        pools: tp.Collection[base.MachinePoolBundle],
    ) -> None:
        if not nodes:
            LOG.debug("Nothing to schedule, no unscheduled nodes")
            return

        if not pools:
            _nodes = tuple(m.node.uuid for m in nodes)
            LOG.warning("No pools found to schedule nodes %s", _nodes)
            return

        # Save origin pools to filter them out for each machine
        origin_pools = pools

        for node in nodes:
            pools = tuple(
                p for p in origin_pools if self._network_matches_pool(node.node, p.pool)
            )

            # Filtering. We filter out unsuitable pools. For instance, pools
            # that doesn't have enough cores or ram or some placement
            # constraints.
            for filter in self._pool_filters:
                pools = filter.filter(node, pools)

            if not pools:
                LOG.warning("No pools found to schedule node %s", node.node.uuid)
                continue

            # Weighting. We weight pools and choose the best one.
            # For instance, most free pool is the best.

            # Accumulate weights from all weighters
            # So that the best pool has the highest weight
            accumulated_weights = [0.0] * len(pools)
            for weighter in self._pool_weighters:
                weights = weighter.weight(pools)
                accumulated_weights = [
                    w0 + w1 for w0, w1 in zip(accumulated_weights, weights, strict=True)
                ]

            # Try eligible pools in descending weight order. A pool can have
            # enough CPU/RAM while lacking the disk policy or capacity required.
            ranked = sorted(
                zip(accumulated_weights, pools, strict=True),
                key=lambda entry: entry[0],
                reverse=True,
            )
            for _, pool in ranked:
                try:
                    self._place_node_into_pool(node, pool)
                except Exception:
                    LOG.exception(
                        "Error placing node %s into pool %s",
                        node.node.uuid,
                        pool.pool.uuid,
                    )
                else:
                    break

    def _schedule_pools(self, pool_builders: tp.List[ua_models.UniversalAgent]) -> None:
        unsheduled = self._get_unscheduled_pools()
        if not unsheduled:
            LOG.debug("Nothing to schedule, no unscheduled pools")
            return

        # The simplest implementation is to schedule to a random machine agent
        if not pool_builders:
            pools = [pool.uuid for pool in unsheduled]
            LOG.warning("No pool builders found to schedule pools %s", pools)
            return

        machine_agents = ua_models.UniversalAgent.have_capabilities((MACHINE_POOL_CAP,))

        # TODO(akremenetsky): We need to rebalance pools among agents
        # and builders. Also we need to track died agents and builders.
        if not machine_agents:
            pools = [pool.uuid for pool in unsheduled]
            LOG.warning("No machine agents found to schedule pools %s", pools)
            return

        for pool in unsheduled:
            builder = random.choice(pool_builders)

            # TODO(akremenetsky): In the target architecture, pool scheduling
            # should be done through filters and weighters, similar to node
            # scheduling. For now, use a simple condition for specific kinds.
            # For exordos_local_hyper pools, only schedule on local agents
            # whose node matches the pool's driver_spec.node.
            # For other pools, exclude local agents (with local_pool capability)
            # since they are dedicated to local hypervisors.
            all_agents = machine_agents[MACHINE_POOL_CAP]
            if pool.is_cloud:
                available_agents = [
                    a for a in all_agents if "cloud_pool" in a.list_capabilities
                ]
            elif pool.driver_spec.KIND == "exordos_local_hyper":
                available_agents = [
                    a for a in all_agents if a.node == pool.driver_spec.node
                ]
            else:
                available_agents = [
                    a for a in all_agents if "local_pool" not in a.list_capabilities
                ]

            if not available_agents:
                LOG.warning(
                    "No suitable agents found to schedule pool %s (kind=%s)",
                    pool.uuid,
                    pool.driver_spec.KIND,
                )
                continue

            agent = random.choice(available_agents)

            try:
                pool.builder = builder.uuid
                pool.agent = agent.uuid
                pool.update()
                LOG.info(
                    "The pool %s scheduled to builder %s and agent %s",
                    pool.uuid,
                    builder.uuid,
                    agent.uuid,
                )
            except Exception:
                LOG.exception("Error scheduling pool %s", pool.uuid)

    def _schedule_volume_on_pools(self, pools: tp.List[base.MachinePoolBundle]) -> None:
        """Schedule volumes on pools."""
        unscheduled_volumes = self._get_unscheduled_volumes()
        if not unscheduled_volumes:
            LOG.debug("Nothing to schedule, no unscheduled volumes")
            return

        if not pools:
            LOG.warning("Unable to schedule volumes, no pools")
            return

        pools = {p.pool.uuid: p for p in pools}

        machines = self._get_machines_for_nodes(
            unscheduled.volume.node
            for unscheduled in unscheduled_volumes
            if unscheduled.volume.node is not None
        )
        node_map = {m.node: m for m in machines}

        for unscheduled in unscheduled_volumes:
            volume = unscheduled.volume

            # Unknown case, just skip it
            if volume.node is None:
                LOG.debug(
                    "Volume %s is not assigned to any node, skipping",
                    volume.uuid,
                )
                continue

            # Unknown node case, just skip it
            if volume.node not in node_map:
                LOG.error(
                    "Volume %s is assigned to unknown node %s",
                    volume.uuid,
                    volume.node,
                )
                continue

            try:
                pool = pools[node_map[volume.node].pool]
            except KeyError:
                LOG.error(
                    "Unable to find pool for volume %s assigned to node %s",
                    volume.uuid,
                    volume.node,
                )
                continue

            # Place the volume into the same pool as the machine.
            key = str(volume.uuid)
            allocations = self._idle_volume_allocations
            cached = allocations.get(key)
            reservations = copy.deepcopy(self._storage_reservations)
            capacities = [
                (sp, sp.capacity_provisioned) for sp in pool.pool.storage_pools
            ]
            idle_volumes = list(pool.volumes)
            reusable = idle_volumes if cached is None else [cached]
            volume_state = [
                (disk, disk.node_volume, disk.pool, disk.machine) for disk in reusable
            ]
            previous_pool = volume.pool
            try:
                with sql_utils.savepoint(name="volume_assignment"):
                    machine_volume = allocations.pop(key, None)
                    if machine_volume is None:
                        machine_volume = self._place_volume_into_pool(volume, pool)
                    machine_volume.pool = pool.pool.uuid
                    machine_volume.machine = node_map[volume.node].uuid
                    machine_volume.save()

                    volume.pool = pool.pool.uuid
                    volume.save()
            except Exception:
                self._storage_reservations = reservations
                for storage_pool, capacity in capacities:
                    storage_pool.capacity_provisioned = capacity
                pool.volumes[:] = idle_volumes
                for disk, owner, original_pool, original_machine in volume_state:
                    disk.node_volume = owner
                    disk.pool = original_pool
                    disk.machine = original_machine
                if cached is not None:
                    allocations[key] = cached
                volume.pool = previous_pool
                LOG.exception(
                    "Error placing volume %s into pool %s",
                    volume.uuid,
                    pool.pool.uuid,
                )
                continue

    def _iteration(self):
        with contexts.Context().session_manager():
            self._storage_reservations = {}
            self._idle_volume_allocations = {}
            pool_builders = self._get_pool_builders()
            pools = self._get_pools()

            if not pool_builders:
                LOG.error("No pool builders found!")
                return

            # Pools
            try:
                self._schedule_pools(pool_builders)
            except Exception:
                LOG.exception("Error scheduling pools:")

            # Nodes
            # The first step is to schedule nodes to existing machines
            # If there are no available machines for a node,
            # the nodes just return
            try:
                unscheduled_nodes = self._schedule_on_existing_machines(pools)
            except Exception:
                LOG.exception("Error scheduling nodes:")
                unscheduled_nodes = []

            # The second step is to schedule unscheduled nodes to pools.
            try:
                self._schedule_on_pools(unscheduled_nodes, pools)
            except Exception:
                LOG.exception("Error scheduling nodes:")

            # Volumes
            try:
                self._schedule_volume_on_pools(pools)
            except Exception:
                LOG.exception("Error scheduling volumes:")
