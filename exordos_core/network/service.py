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

import collections
import logging
import typing as tp
import uuid as sys_uuid

from gcl_looper.services import basic
from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.common import contexts
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import utils as sql_utils

from exordos_core.compute import constants as nc
from exordos_core.compute.dm import models
from exordos_core.network import ipam as net_ipam
from exordos_core.network.dm import models as net_models
from exordos_core.network.driver import base as net_base

LOG = logging.getLogger(__name__)


class NetworkService(basic.BasicService):
    def _get_new_hw_ports(
        self, subnets: tp.Iterable[net_models.Subnet]
    ) -> tp.List[net_models.Port]:
        ports = []
        nodes = net_models.HWNodeWithoutPorts.get_nodes()

        if not nodes:
            return ports

        # A bare-metal node has a row per addressed interface; each of its
        # ports takes the next device slot.
        subnets = [
            subnet for subnet in subnets
            if subnet.network.driver_spec.get("driver") == "flat_bridge"
        ]
        indexes = collections.Counter()

        # Prepare ports for HW nodes.
        # Need to detect the corresponding subnets
        for node in nodes:
            for subnet in subnets:
                if node.iface.ipv4 in subnet.cidr:
                    # Create ports for HW nodes
                    port = net_models.Port(
                        subnet=subnet,
                        mac=node.iface.mac,
                        project_id=subnet.project_id,
                        node=node.node,
                        machine=node.machine,
                        mask=subnet.cidr.netmask,
                        source=subnet.name,
                        index=indexes[node.node],
                        owner_node=getattr(node.node, "uuid", node.node),
                    )
                    indexes[node.node] += 1
                    ports.append(port)

        return ports

    def _get_subnet_map(
        self,
    ) -> tp.Dict[net_models.Subnet, tp.List[net_models.Port]]:
        # TODO(akremenetsky): Take all subnets so far.
        # This snippet will be reworked.
        subnets = net_models.Subnet.objects.get_all()
        ports = net_models.Port.objects.get_all(
            filters={
                "subnet": dm_filters.In([str(subnet.uuid) for subnet in subnets]),
            }
        )

        port_subnet_map = collections.defaultdict(list)
        for port in ports:
            port_subnet_map[port.subnet.uuid].append(port)

        # A subnet can be created without any ports. In this case
        # we create an empty list for this subnet so that the
        # actualization logic will work correctly.
        subnet_map = {}
        for subnet in subnets:
            if subnet.uuid in port_subnet_map:
                subnet_map[subnet] = port_subnet_map[subnet.uuid]
            else:
                subnet_map[subnet] = []

        return subnet_map

    def _build_network_map(
        self, subnet_map: tp.Dict[net_models.Subnet, tp.List[net_models.Port]]
    ) -> tp.DefaultDict[
        models.Network, tp.Dict[net_models.Subnet, tp.List[net_models.Port]]
    ]:
        network_map = collections.defaultdict(dict)

        # Every network, including those whose last subnet was deleted, so
        # the driver can clean up what the subnet left on the hypervisors.
        for network in models.Network.objects.get_all():
            network_map[network] = {}

        for subnet in subnet_map.keys():
            network_map[subnet.network][subnet] = subnet_map[subnet]

        return network_map

    def _actualize_network(
        self,
        driver: net_base.AbstractNetworkDriver,
        subnet_map: tp.Dict[net_models.Subnet, tp.List[net_models.Port]],
    ) -> None:
        actual_subnets = {s.uuid: s for s in driver.list_subnets()}
        target_subnets = {s.uuid: s for s in subnet_map.keys()}

        # Create subnets
        for uuid in target_subnets.keys() - actual_subnets.keys():
            subnet = target_subnets[uuid]
            try:
                driver.create_subnet_with_ports(
                    subnet.cast_to_base(),
                    (
                        p.cast_to_base()
                        for p in subnet_map[subnet]
                        if p.node is not None
                    ),
                )
            except Exception:
                LOG.exception("Error creating subnet %s", subnet.uuid)

        # Delete subnets
        for uuid in actual_subnets.keys() - target_subnets.keys():
            subnet = actual_subnets[uuid]
            try:
                driver.delete_subnet(subnet)
            except Exception:
                LOG.exception("Error deleting subnet %s", subnet.uuid)

        # Actualize subnets
        for uuid in actual_subnets.keys() & target_subnets.keys():
            target_subnet = target_subnets[uuid]
            actual_subnet = actual_subnets[uuid]
            target_ports = subnet_map[target_subnet]

            # Seed missing service rows even when port wiring is unchanged.
            try:
                driver.refresh_generated(target_subnet.cast_to_base())
            except Exception:
                LOG.exception(
                    "Error refreshing the generated objects of subnet %s", uuid
                )

            try:
                self._actualize_subnet(
                    driver,
                    actual_subnet,
                    target_subnet,
                    target_ports,
                )
            except Exception:
                LOG.exception("Error actualizing subnet %s", actual_subnet.uuid)

    def _actualize_subnet(
        self,
        driver: net_base.AbstractNetworkDriver,
        actual_subnet: models.Subnet,
        target_subnet: net_models.Subnet,
        target_ports: tp.List[net_models.Port],
    ) -> None:
        target_ports = {p.uuid: p for p in target_ports if p.node is not None}

        if (
            target_subnet.cidr != actual_subnet.cidr
            or target_subnet.next_server != actual_subnet.next_server
            or target_subnet.dhcp != actual_subnet.dhcp
            or target_subnet.dns_servers != actual_subnet.dns_servers
            or target_subnet.routers != actual_subnet.routers
            or target_subnet.ip_discovery_range != actual_subnet.ip_discovery_range
        ):
            try:
                subnet = driver.update_subnet_with_ports(
                    target_subnet.cast_to_base(),
                    (p.cast_to_base() for p in target_ports.values()),
                )
                target_subnet.cidr = subnet.cidr
                target_subnet.next_server = subnet.next_server
                target_subnet.cast_to_base().update(force=True)
            except Exception:
                LOG.exception("Error actualizing subnet %s", actual_subnet.uuid)
                return

        # Flat DHCP may already have published the leases with the options.
        actual_ports = {p.uuid: p for p in driver.list_ports(actual_subnet)}
        # Create ports
        ports = tuple(
            target_ports[u].cast_to_base()
            for u in target_ports.keys() - actual_ports.keys()
        )
        try:
            if ports:
                ports = driver.create_ports(ports)
        except Exception:
            LOG.exception("Error creating ports: %s", ports)
            ports = tuple()

        for p in ports:
            target_port = target_ports[p.uuid]
            target_port.status = p.status
            target_port.ipv4 = p.ipv4
            target_port.mask = p.mask
            target_port.mac = p.mac
            target_port.interface = p.interface

            try:
                target_port.update()
            except Exception:
                LOG.exception("Error creating port %s", target_port.uuid)

        # Delete ports
        ports = tuple(
            actual_ports[u] for u in actual_ports.keys() - target_ports.keys()
        )
        try:
            if ports:
                driver.delete_ports(ports)
        except Exception:
            LOG.exception("Error creating ports: %s", ports)
            ports = tuple()

        common_ports = actual_ports.keys() & target_ports.keys()
        with driver.compare_ports(
            target_subnet.cast_to_base(),
            (target_ports[u] for u in common_ports),
        ):
            stale_ports = {
                uuid
                for uuid in common_ports
                if target_ports[uuid].ipv4 != actual_ports[uuid].ipv4
                or target_ports[uuid].mask != actual_ports[uuid].mask
                or driver.port_is_stale(target_ports[uuid].cast_to_base())
            }

        # Actualize ports
        for uuid in common_ports:
            target_port = target_ports[uuid]
            actual_port = actual_ports[uuid]
            if uuid in stale_ports:
                try:
                    driver.update_port(target_port.cast_to_base())
                except Exception:
                    LOG.exception("Error actualizing port %s", actual_port.uuid)

            # Actualize status
            if (
                target_port.status != actual_port.status
                or target_port.ipv4 != actual_port.ipv4
                or target_port.mask != actual_port.mask
            ):
                target_port.status = actual_port.status
                target_port.ipv4 = actual_port.ipv4
                target_port.mask = actual_port.mask

                try:
                    target_port.update()
                except Exception:
                    LOG.exception(
                        "Unable to actualize status of port %s",
                        actual_port.uuid,
                    )

    def _collect_orphan_nf_targets(self, subnet_map) -> None:
        subnets = {subnet.uuid: subnet for subnet in subnet_map}
        serving_subnets = {
            (target.agent, target.master)
            for target in ua_models.TargetResource.objects.get_all(
                filters={"kind": dm_filters.EQ("evpn_port")}
            )
            if target.master in subnets
        }
        serving_networks = {
            (agent, subnets[subnet_uuid].network.uuid)
            for agent, subnet_uuid in serving_subnets
        }
        targets = ua_models.TargetResource.objects.get_all(
            filters={"kind": dm_filters.EQ("evpn_nf")}
        )
        if not targets:
            return
        from exordos_core.network.driver import evpn
        from exordos_core.user_api.network.dm import network_function as nf_dm

        functions = {
            (nf.kind, nf.owner_subnet if nf.kind == "dhcp" else nf.owner_network): nf.uuid
            for nf in nf_dm.NetworkFunction.objects.get_all()
        }
        for target in targets:
            subnet = subnets.get(target.master)
            if subnet is None:
                target.delete()
                continue
            kind = target.value["kind"]
            owner = subnet.uuid if kind == "dhcp" else subnet.network.uuid
            serving = serving_subnets if kind == "dhcp" else serving_networks
            function = functions.get((kind, owner))
            if kind == "proxy":
                function = sys_uuid.uuid5(evpn.NF_SLICE_NS, f"{owner}:proxy")
            if (
                (target.agent, owner) not in serving
                or function is None
                or target.uuid != sys_uuid.uuid5(evpn.NF_SLICE_NS, f"{function}:{target.agent}")
            ):
                target.delete()

    @staticmethod
    def _finish_flat_upgrade(session):
        pending = session.execute(
            """SELECT q.node, COALESCE(s.project_id, n.project_id) AS project_id,
                      n.default_network::jsonb->>'target_ipv4' AS target
               FROM net_pending_flat_nodes q JOIN nodes n ON n.uuid = q.node
               LEFT JOIN compute_sets s ON s.uuid = n.node_set
               FOR UPDATE OF q SKIP LOCKED"""
        ).fetchall()
        for row in pending:
            try:
                with sql_utils.savepoint():
                    NetworkService._finish_pending_node(row, session)
            except Exception:
                LOG.exception("Will retry flat port for %s", row["node"])

        # Old writers may also create nodes after the migration snapshot.
        # Repair existing attachments only, never recreate a detached port.
        late = session.execute(
            "SELECT DISTINCT node FROM compute_ports "
            "WHERE node IS NOT NULL AND index IS NULL"
        ).fetchall()
        for row in late:
            try:
                with sql_utils.savepoint():
                    NetworkService._repair_flat_indexes(row["node"], session)
            except Exception:
                LOG.exception("Will retry legacy port indexes for %s", row["node"])

    @staticmethod
    def _repair_flat_indexes(node, session):
        # Serialize with Port._assign_index. A legacy writer may have
        # completed provisioning since the migration took its snapshot.
        session.execute("SELECT uuid FROM nodes WHERE uuid = %s FOR UPDATE", (node,))
        session.execute(
            """UPDATE compute_ports p SET project_id = s.project_id
               FROM nodes n JOIN compute_sets s ON s.uuid = n.node_set
               WHERE p.node = %s AND p.node = n.uuid AND n.node_type = 'VM'
                 AND n.project_id = %s AND p.project_id = n.project_id""",
            (node, nc.NODE_SET_PROJECT),
        )
        ports = session.execute(
            "SELECT uuid, index FROM compute_ports WHERE node = %s "
            "ORDER BY created_at, uuid FOR UPDATE", (node,)
        ).fetchall()
        taken = {p["index"] for p in ports if p["index"] is not None}
        free = (i for i in range(len(ports)) if i not in taken)
        for port in ports:
            if port["index"] is None:
                session.execute(
                    "UPDATE compute_ports SET index = %s, owner_node = COALESCE(owner_node, node) "
                    "WHERE uuid = %s", (next(free), port["uuid"])
                )
        return bool(ports)

    @staticmethod
    def _finish_pending_node(row, session):
        from exordos_core.network import defaults

        node = row["node"]
        if not NetworkService._repair_flat_indexes(node, session):
            subnet = defaults.find_legacy_flat_subnet(row["project_id"], session)
            if subnet is None:
                candidates = session.execute(
                    """SELECT s.uuid FROM compute_subnets s
                       JOIN compute_networks n ON n.uuid = s.network
                       WHERE s.next_server IS NULL AND s.placeable
                         AND n.driver_spec->>'driver' = 'flat_bridge'"""
                ).fetchall()
                if len(candidates) != 1:
                    LOG.warning("No unique legacy flat subnet for %s", node)
                    return
                subnet_id = candidates[0]["uuid"]
            else:
                subnet_id = subnet.uuid
            models.Port.restore_from_simple_view(
                node=str(node),
                owner_node=str(node),
                index=0,
                project_id=str(row["project_id"]),
                subnet=str(subnet_id),
                target_ipv4=row["target"],
            ).insert(session=session)
        session.execute("DELETE FROM net_pending_flat_nodes WHERE node = %s", (node,))

    def _iteration(self) -> None:
        ipam = None

        try:
            with contexts.Context().session_manager() as session:
                self._finish_flat_upgrade(session)
        except Exception:
            LOG.exception("Will retry pending flat ports")
        with contexts.Context().session_manager():
            subnet_map = self._get_subnet_map()
            self._collect_orphan_nf_targets(subnet_map)
            new_hw_ports = self._get_new_hw_ports(subnet_map.keys())
            network_map = self._build_network_map(subnet_map)

            # There are new HW ports. Allocate IPs to them.
            for port in new_hw_ports:
                # Initialize ipam if needed
                if ipam is None:
                    ipam = net_ipam.Ipam(
                        subnet_map, net_ipam.ledger_reservations(subnet_map)
                    )
                try:
                    port.ipv4 = ipam.allocate_ip(port.subnet)
                    port.insert()
                    subnet_map[port.subnet].append(port)
                except Exception:
                    LOG.exception("Error allocating IP for machine %s", port.machine)

            # Actualize ports and subnets on the data plane
            driver_ready = {}
            for network, net_subnet_map in network_map.items():
                try:
                    driver = network.load_driver()
                    driver_type = type(driver)
                    if driver_type not in driver_ready:
                        driver_ready[driver_type] = False
                        driver.refresh_global()
                        driver_ready[driver_type] = True
                    if driver_ready[driver_type]:
                        with driver.reconcile():
                            self._actualize_network(driver, net_subnet_map)
                except Exception:
                    LOG.exception("Error actualizing network %s", network.uuid)
