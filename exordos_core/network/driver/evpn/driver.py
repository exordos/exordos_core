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
import sys
import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool as ua_pool
import netaddr
from restalchemy.dm import filters as dm_filters
from restalchemy.storage import exceptions as ra_storage_exc
from restalchemy.storage.sql import utils as sql_utils

from exordos_core.compute import constants as nc
from exordos_core.compute.dm import models
from exordos_core.network import ipam
from exordos_core.network import subnet as subnet_utils
from exordos_core.network.driver import base
from exordos_core.network.driver.evpn import common
from exordos_core.network.driver.evpn import fabric
from exordos_core.network.driver.evpn import nf
from exordos_core.network.driver.evpn import security
from exordos_core.network.evpn.dm import models as evpn_models


class OvsEvpnNetworkDriver(
    security._SecurityCompilationMixin,
    nf._NetworkFunctionsMixin,
    fabric._HostFabricMixin,
    base.AbstractNetworkDriver,
):
    """CP driver for EVPN/VXLAN overlay networks (design decision 9).

    It never touches hosts; its output and its actual state are the same
    universal-agent target resources:

    * ``evpn_port`` (per port, on the port's node agent) — evpn_connector
      client config plus the host-local DHCP record;
    * ``evpn_host`` (per node) — gobgpd session parameters;
    * ``evpn_subnet`` (unscheduled) — the driver's own actual-state marker.

    ofport is absent: the on-host driver resolves it.
    """

    def __init__(self, network: models.Network) -> None:
        spec = network.driver_spec
        if not nc.is_overlay(spec):
            raise common.InvalidEvpnDriverSpec(spec=spec)
        self._network = network
        #: Memoised derived RR; only a real answer is kept, so a driver built
        #: before the core node had an address asks again.
        self._derived_rr_memo: tp.Optional[tp.Tuple[sys_uuid.UUID, str, str]] = None
        self._network.reconcile_driver_state()

    def bind(self, network: models.Network) -> None:
        self._network = network
        self._network.reconcile_driver_state()

    # --- Allocated VNI/RT/MTU -------------------------------------------

    @property
    def _vni(self) -> int:
        return int(self._network.driver_state["vni"])

    @property
    def _rt(self) -> str:
        return self._network.driver_state["rt"]

    @property
    def _mtu(self) -> int:
        return int(self._network.driver_state["mtu"])

    # --- target resource storage helpers --------------------------------

    @staticmethod
    def _get_resource(kind: str, uuid: sys_uuid.UUID) -> ua_models.TargetResource:
        return common._comparison_read(
            ("resource", kind, str(uuid)),
            lambda: ua_models.TargetResource.objects.get_one(
                filters={"kind": dm_filters.EQ(kind), "uuid": dm_filters.EQ(uuid)}
            ),
        )

    @staticmethod
    def _list_resources(
        kind: str, master: sys_uuid.UUID
    ) -> tp.List[ua_models.TargetResource]:
        return ua_models.TargetResource.objects.get_all(
            filters={
                "kind": dm_filters.EQ(kind),
                "master": dm_filters.EQ(master),
            }
        )

    # --- subnets ---------------------------------------------------------

    def refresh_global(self) -> None:
        self._ensure_agent_offers_overlay()
        self._ensure_rr()
        self._actualize_statuses()
        self._refresh_published_hosts()

    def list_subnets(self) -> tp.Iterable[models.Subnet]:
        subnets = []
        for res in self._list_resources(common.SUBNET_KIND, self._network.uuid):
            subnets.append(models.Subnet.restore_from_simple_view(**res.value))
        return subnets

    def create_subnet(self, subnet: models.Subnet) -> models.Subnet:
        res = ua_models.TargetResource(
            uuid=subnet.uuid,
            kind=common.SUBNET_KIND,
            value=subnet.dump_to_simple_view(),
            master=self._network.uuid,
        )
        res.calculate_hash()
        res.full_hash = res.hash
        res.insert()
        return subnet

    def update_subnet(self, subnet: models.Subnet) -> models.Subnet:
        res = self._get_resource(common.SUBNET_KIND, subnet.uuid)
        res.value = subnet.dump_to_simple_view()
        res.calculate_hash()
        res.full_hash = res.hash
        res.update()
        return subnet

    def delete_subnet(self, subnet: models.Subnet) -> None:
        targets = list(
            self._list_resources(evpn_models.EvpnPort.get_resource_kind(), subnet.uuid)
        )
        hosts = {target.agent for target in targets if target.agent is not None}
        hosts.update(
            target.agent
            for target in self._list_resources(
                evpn_models.EvpnNf.get_resource_kind(), subnet.uuid
            )
            if target.agent is not None
        )
        for target in targets:
            target.delete()
        for host in hosts:
            self._collect_host_nfs(host, subnet)
            self._collect_host(host)
        try:
            self._get_resource(common.SUBNET_KIND, subnet.uuid).delete()
        except ra_storage_exc.RecordNotFound:
            pass

    # --- ports -----------------------------------------------------------

    @contextlib.contextmanager
    def reconcile(self):
        cache = {}
        token = common._RECONCILE_READS.set(cache)
        try:
            yield
        finally:
            try:
                hosts = cache.get("hosts", ())
                if hosts:
                    published = sys.modules[__package__]._published_addresses()
                    for host in hosts:
                        try:
                            with sql_utils.savepoint():
                                self._write_host(host, published)
                        except Exception:
                            common.LOG.exception("Could not refresh evpn_host %s", host)
                for compiled, master in cache.get("nf-targets", {}).values():
                    try:
                        with sql_utils.savepoint():
                            self._write_resource(compiled, master=master)
                    except Exception:
                        common.LOG.exception(
                            "Could not refresh NF slice %s", compiled.uuid
                        )
            finally:
                common._RECONCILE_READS.reset(token)

    @contextlib.contextmanager
    def compare_ports(self, subnet: models.Subnet, ports=()):
        cache = {("subnet", str(subnet.uuid)): subnet}
        reconcile = common._RECONCILE_READS.get()
        listed = (
            reconcile.pop(("port-targets", str(subnet.uuid)), None)
            if reconcile is not None
            else None
        )
        if listed is not None:
            cache.update(
                {("resource", "evpn_port", str(row.uuid)): row for row in listed}
            )
        ports = tuple(ports)
        from exordos_core.network import views
        from exordos_core.user_api.network.dm import security_group as sg_dm

        with sql_utils.savepoint():
            memberships = views.port_security_groups(ports)
            group_ids = {group for groups in memberships.values() for group in groups}
            groups = (
                {
                    group.uuid: group
                    for group in sg_dm.SecurityGroup.objects.get_all(
                        filters={"uuid": dm_filters.In([str(g) for g in group_ids])}
                    )
                }
                if group_ids
                else {}
            )
            cache.update(
                {
                    ("security-groups", str(p)): groups
                    for p, groups in memberships.items()
                }
            )
            cache.update({("security-group", str(g)): groups.get(g) for g in group_ids})
            cache.update(
                {
                    ("rules", str(g)): rules
                    for g, rules in views.security_group_rules(group_ids).items()
                }
            )
        node_ids = {
            getattr(p.node, "uuid", p.node)
            for p in ports
            if not p.name and p.node is not None
        }
        nodes = {p.node.uuid: p.node for p in ports if isinstance(p.node, models.Node)}
        missing = node_ids - nodes.keys()
        try:
            with sql_utils.savepoint():
                if missing:
                    nodes.update(
                        {
                            node.uuid: node
                            for node in models.Node.objects.get_all(
                                filters={
                                    "uuid": dm_filters.In(
                                        [str(uuid) for uuid in missing]
                                    )
                                }
                            )
                        }
                    )
                cache.update(
                    {("node", str(uuid)): nodes.get(uuid) for uuid in node_ids}
                )
        except Exception:
            common.LOG.exception(
                "Could not prefetch guest names; using individual reads"
            )
        if ports:
            try:
                with sql_utils.savepoint():
                    cache.update(self._comparison_addresses(ports))
            except Exception:
                common.LOG.exception(
                    "Could not prefetch FIP ledger; using individual reads"
                )
        cache["guests"] = {
            getattr(p.node, "uuid", p.node) for p in ports if p.node is not None
        }
        token = common._COMPARISON_READS.set(cache)
        try:
            yield
        finally:
            common._COMPARISON_READS.reset(token)

    def list_ports(self, subnet: models.Subnet) -> tp.Iterable[models.Port]:
        ports = []
        targets = self._list_resources(
            evpn_models.EvpnPort.get_resource_kind(), subnet.uuid
        )
        reconcile = common._RECONCILE_READS.get()
        if reconcile is not None:
            reconcile[("port-targets", str(subnet.uuid))] = targets
        for res in targets:
            value = res.value
            ipv4 = value.get("ipv4")
            ports.append(
                models.Port(
                    uuid=res.uuid,
                    subnet=subnet.uuid,
                    node=res.agent,
                    ipv4=netaddr.IPAddress(ipv4) if ipv4 else None,
                    mask=subnet.cidr.netmask,
                    mac=value.get("mac"),
                    project_id=subnet.project_id,
                    # An emitted evpn_port means the CP side is done; wiring
                    # state flows through the facts channel.
                    status=ua_pool.PortStatus.ACTIVE.value,
                )
            )
        return ports

    def _find_subnet(self, subnet_uuid: sys_uuid.UUID) -> models.Subnet:
        """The subnet row a port compiles against, not the marker.

        The ``evpn_subnet`` marker refreshes only on cidr/next_server
        changes, so it would freeze dhcp, resolvers and routes.
        """
        stored = common._comparison_read(
            ("subnet", str(subnet_uuid)),
            lambda: models.Subnet.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(subnet_uuid)}
            ),
        )
        if stored is not None:
            return stored
        res = self._get_resource(common.SUBNET_KIND, subnet_uuid)
        return models.Subnet.restore_from_simple_view(**res.value)

    def _dhcp_record(self, subnet: models.Subnet) -> dict:
        def read():
            return {
                "cidr": str(subnet.cidr),
                "_subnet_uuid": str(subnet.uuid),
                "routers": [
                    {"to": str(route["to"]), "via": str(route["via"])}
                    for route in subnet_utils.effective_routers(subnet)
                ],
                "dns_servers": list(subnet_utils.effective_dns_servers(subnet)),
                "mtu": self._mtu,
            }

        return dict(common._comparison_read(("dhcp", str(subnet.uuid)), read))

    def _allocate_ip(
        self, subnet: models.Subnet, target_ip: tp.Optional[netaddr.IPAddress]
    ) -> netaddr.IPAddress:
        pool = ipam.Ipam(
            {subnet: list(self.list_ports(subnet))},
            ipam.ledger_reservations([subnet]),
        )
        return pool.allocate_ip(subnet, target_ip=target_ip)

    def _build_evpn_port(
        self, port: models.Port, subnet: models.Subnet, publish: bool = True
    ) -> evpn_models.EvpnPort:
        """Compile a port into its target resource.

        ``publish`` seeds what the port compiles against (services and SG
        identities). The per-loop staleness check passes False and must not
        write; anything unseeded just shows up as a difference.
        """
        nfs = self._host_services(port, subnet, seed=publish)
        dhcp = self._dhcp_record(subnet)
        dhcp["default_route"] = port.index == 0
        # The host-local DNS responder serves <name>.<suffix> (+ PTR); the
        # suffix comes with the network's `dns` slice.
        name = self._guest_name(port)
        if name:
            dhcp["name"] = name
        security_rules = self._compile_security_rules(port, subnet, seed=publish)
        fips = self._compile_fips(port, claim=publish)
        return evpn_models.EvpnPort(
            uuid=port.uuid,
            mac=port.mac,
            ipv4=str(port.ipv4) if port.ipv4 else None,
            vni=self._vni,
            imp_rt=[self._rt],
            exp_rt=[self._rt],
            dhcp=dhcp,
            nfs=nfs,
            security_rules=security_rules,
            identity=self._compile_identity(port, subnet, seed=publish),
            node=port.node,
            fips=fips,
            # Anti-spoof, enforced by the agent on br-int.
            port_security=(
                port.port_security
                or self._network.access == "public"
                or subnet.shared_pool is True
                or port.project_id != self._network.project_id
            ),
            agent_uuid=port.node,
        )

    @staticmethod
    def _guest_agents(guests):
        machines = models.Machine.objects.get_all(
            filters={"node": dm_filters.In([str(node) for node in guests])}
        )
        placements = {m.node: m.pool for m in machines if m.pool is not None}
        if not placements:
            return {}
        agents = {
            pool.uuid: pool.hypervisor_node
            for pool in models.MachinePool.objects.get_all(
                filters={
                    "uuid": dm_filters.In(
                        [str(pool) for pool in set(placements.values())]
                    )
                }
            )
        }
        return {node: agents.get(pool) for node, pool in placements.items()}

    def _wiring_agent(self, node_uuid: sys_uuid.UUID) -> tp.Optional[sys_uuid.UUID]:
        """The hypervisor agent that wires the port (``hypervisor_node``).

        None defers to a later loop: the machine is not placed yet, or its
        pool names no hypervisor (set only by `exordos compute hypervisors
        init --sdn`). The guest's own agent cannot wire it: br-int is on
        the hypervisor.
        """
        cache = common._COMPARISON_READS.get()
        if cache is not None and node_uuid in cache["guests"]:
            agents = common._comparison_read(
                "agents", lambda: self._guest_agents(cache["guests"])
            )
            return agents.get(node_uuid)

        machine = models.Machine.objects.get_one_or_none(
            filters={"node": dm_filters.EQ(node_uuid)}
        )
        if machine is None or machine.pool is None:
            return None
        pool = models.MachinePool.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(machine.pool)}
        )
        if pool is not None and pool.hypervisor_node is not None:
            return pool.hypervisor_node
        common.LOG.error(
            "Pool %s names no hypervisor node, so the overlay port of guest %s "
            "has nobody to wire it; run `exordos compute hypervisors init "
            "--sdn --sdn-pool %s` on the host that serves this pool",
            machine.pool,
            node_uuid,
            machine.pool,
        )
        return None

    def create_port(self, port: models.Port) -> models.Port:
        if port.node is None:
            # Nothing to schedule yet; NetworkService retries next loop.
            common.LOG.warning("Port %s has no node, skipping", port.uuid)
            return port

        agent = self._wiring_agent(port.node)
        if agent is None:
            # Not placed yet (or no hypervisor); NetworkService retries.
            common.LOG.info(
                "Port %s: machine of node %s not placed yet, deferring",
                port.uuid,
                port.node,
            )
            return port

        subnet = self._find_subnet(port.subnet)
        if port.ipv4 is None:
            port.ipv4 = self._allocate_ip(subnet, port.target_ipv4)
        port.mask = subnet.cidr.netmask
        if port.mac is None:
            port.mac = models.Port.generate_mac()

        res = self._build_evpn_port(port, subnet).to_ua_resource(master=subnet.uuid)
        res.agent = agent
        res.insert()

        self._ensure_host(agent)
        self._ensure_host_nfs(agent, subnet)
        port.status = ua_pool.PortStatus.ACTIVE.value
        return port

    def update_port(self, port: models.Port) -> models.Port:
        subnet = self._find_subnet(port.subnet)
        res = self._get_resource(evpn_models.EvpnPort.get_resource_kind(), port.uuid)
        new_res = self._build_evpn_port(port, subnet).to_ua_resource(master=subnet.uuid)
        res.update_value(new_res)
        res.tracked_at = new_res.tracked_at
        old_agent = res.agent
        res.agent = self._wiring_agent(port.node) or old_agent
        res.update()
        if old_agent is not None and old_agent != res.agent:
            self._collect_host_nfs(old_agent, subnet)
            self._collect_host(old_agent)
        if res.agent is not None:
            # The port's functions may have just been switched on or off.
            self._ensure_host(res.agent)
            self._ensure_host_nfs(res.agent, subnet)
        return port

    def port_is_stale(self, port: models.Port) -> bool:
        """True when the port's compiled resource differs from the deployed one.

        Filtering, functions and addresses live in referenced objects whose
        edits leave the port's own fields untouched.
        """
        try:
            res = self._get_resource(
                evpn_models.EvpnPort.get_resource_kind(), port.uuid
            )
        except ra_storage_exc.RecordNotFound:
            return False
        try:
            subnet = self._find_subnet(port.subnet)
            agent = self._wiring_agent(port.node) if port.node is not None else None
            new_res = self._build_evpn_port(port, subnet, publish=False).to_ua_resource(
                master=subnet.uuid
            )
        except Exception:
            common.LOG.exception("Could not compile port %s for comparison", port.uuid)
            return False
        return res.hash != new_res.hash or (agent is not None and agent != res.agent)

    def delete_port(self, port: models.Port) -> None:
        try:
            target = self._get_resource("evpn_port", port.uuid)
        except ra_storage_exc.RecordNotFound:
            return
        agent = target.agent
        target.delete()
        if agent is not None:
            self._collect_host_nfs(agent, self._find_subnet(port.subnet))
            self._collect_host(agent)

    # --- per-node host resources -----------------------------------------

    def _write_resource(
        self,
        model: tp.Any,
        master: tp.Optional[sys_uuid.UUID] = None,
        update: bool = True,
    ) -> tp.Optional[str]:
        """Insert the model's target resource, or update it on a hash change.

        ``update`` False only inserts. Returns "Created" or "Updated" for
        what was written, None when nothing was.
        """
        new_res = model.to_ua_resource(master=master)
        new_res.agent = model.schedule_to_ua_agent()
        try:
            res = self._get_resource(model.get_resource_kind(), model.uuid)
        except ra_storage_exc.RecordNotFound:
            new_res.insert()
            return "Created"
        if update and res.hash != new_res.hash:
            res.update_value(new_res)
            res.tracked_at = new_res.tracked_at
            res.update()
            return "Updated"
        return None
