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


import ipaddress
import sys
import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.dm import filters as dm_filters
from restalchemy.storage import exceptions as ra_storage_exc

from exordos_core.common import constants as c
from exordos_core.compute import constants as nc
from exordos_core.network.driver.evpn import common
from exordos_core.network.evpn.dm import models as evpn_models


class _HostFabricMixin:
    """Manages per-hypervisor EVPN host targets, route reflectors, and statuses."""

    def _refresh_published_hosts(self) -> None:
        """Refresh every host's published-address list.

        A floating address is bound on one host but must be reachable from
        all. Writes only on a hash difference.
        """
        hosts = ua_models.TargetResource.objects.get_all(
            filters={
                "kind": dm_filters.EQ(evpn_models.EvpnHost.get_resource_kind()),
            }
        )
        if not hosts:
            return
        published = sys.modules[__package__]._published_addresses()
        for host in hosts:
            try:
                self._write_host(host.uuid, published)
            except Exception:
                common.LOG.exception(
                    "Cannot refresh the evpn_host resource %s", host.uuid
                )

    def _ensure_host(self, node_uuid: sys_uuid.UUID) -> None:
        """Create or refresh the node's evpn_host resource."""
        cache = common._RECONCILE_READS.get()
        if cache is not None:
            cache.setdefault("hosts", set()).add(node_uuid)
            return
        self._write_host(node_uuid, sys.modules[__package__]._published_addresses())

    def _write_host(
        self, node_uuid: sys_uuid.UUID, published: tp.Optional[list]
    ) -> None:
        if published is None:
            try:
                current = self._get_resource(
                    evpn_models.EvpnHost.get_resource_kind(), node_uuid
                )
                published = current.value.get("published_addresses", [])
            except ra_storage_exc.RecordNotFound:
                published = []
        policy = {}
        for name in ("flat_prefixes", "protected_prefixes"):
            policy[name] = sorted(
                {
                    str(ipaddress.IPv4Network(str(prefix).strip(), strict=False))
                    for prefix in getattr(common.CONF.evpn, name)
                }
            )
        host = evpn_models.EvpnHost(
            uuid=node_uuid,
            as_number=common.CONF.evpn.as_number,
            rr_addresses=self._configured_or_core(common.CONF.evpn.rr_addresses),
            published_addresses=published or [],
            **policy,
            agent_uuid=node_uuid,
        )
        written = self._write_resource(host)
        if written:
            common.LOG.info("%s evpn_host resource for node %s", written, node_uuid)

    def _collect_host(self, node_uuid: sys_uuid.UUID) -> None:
        """Drop the node's evpn_host once its last evpn_port is gone."""
        leftovers = ua_models.TargetResource.objects.get_all(
            filters={
                "kind": dm_filters.EQ(evpn_models.EvpnPort.get_resource_kind()),
                "agent": dm_filters.EQ(node_uuid),
            }
        )
        if leftovers:
            return
        cache = common._RECONCILE_READS.get()
        if cache is not None:
            cache.get("hosts", set()).discard(node_uuid)
        try:
            self._get_resource(
                evpn_models.EvpnHost.get_resource_kind(),
                node_uuid,
            ).delete()
            common.LOG.info("Collected evpn_host resource for node %s", node_uuid)
        except ra_storage_exc.RecordNotFound:
            pass

    # --- the agent this installation's overlay needs ------------------------

    #: One attempt per process: the config file is the operator's too, and
    #: retrying each loop would fight a deliberate removal with agent restarts.
    _agent_wiring_attempted = False

    def _ensure_agent_offers_overlay(self) -> None:
        """Make the node's agent offer the overlay capabilities.

        Lets an overlay be enabled without re-bootstrapping: writes the
        agent config (idempotent) and restarts the agent unit, not this one.
        The helper lives in `bootstrap.defaults`: importing
        `cmd/bootstrap.py` registers CLI options and raises
        `ArgsAlreadyParsedError` in a running service.
        """
        if type(self)._agent_wiring_attempted:
            return
        type(self)._agent_wiring_attempted = True
        try:
            from exordos_core.bootstrap import defaults as bootstrap_defaults

            bootstrap_defaults._ensure_ua_config_current(with_overlay=True)
        except Exception:
            common.LOG.exception(
                "Cannot offer the overlay capabilities on this node's agent; "
                "an overlay created now has no data plane until the core is "
                "next bootstrapped"
            )

    # --- route reflector ---------------------------------------------------

    def _derived_rr(self) -> tp.Optional[tp.Tuple[sys_uuid.UUID, str, str]]:
        """The route reflector on the core node, read from the database.

        Lets an overlay created on a running installation work without the
        bootstrap drop-in, which is read only at startup. `[evpn]` options
        still win: a nested realm's RR address is not derivable locally.
        Returns (agent uuid, address, peer prefix), or None until the core
        node has an address.
        """
        if self._derived_rr_memo is None:
            self._derived_rr_memo = self._read_core_node_rr()
        return self._derived_rr_memo

    @staticmethod
    def _core_ip_address() -> tp.Optional[str]:
        """The core's pinned address, as the bootstrap recorded it.

        The core node's port holds an IPAM address nothing listens on.
        None on installations bootstrapped before the value existed.
        """
        value = sys.modules[__package__].vs_models.Value.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(c.VALUE_CORE_IP_ADDRESS_UUID)}
        )
        return str(value.value) if value is not None and value.value else None

    def _read_core_node_rr(self) -> tp.Optional[tp.Tuple[sys_uuid.UUID, str, str]]:
        try:
            node = sys.modules[__package__].models.Node.objects.get_one_or_none(
                filters={"node_set": dm_filters.EQ(c.CORE_SET_UUID)}
            )
            if node is None:
                return None
            core_ip = self._core_ip_address()
            for port in sys.modules[__package__].models.Port.objects.get_all(
                filters={"node": dm_filters.EQ(node.uuid)}
            ):
                if port.ipv4 is None:
                    continue
                subnet = sys.modules[__package__].models.Subnet.objects.get_one_or_none(
                    filters={"uuid": dm_filters.EQ(port.subnet)}
                )
                if subnet is None:
                    continue
                network = sys.modules[
                    __package__
                ].models.Network.objects.get_one_or_none(
                    filters={"uuid": dm_filters.EQ(subnet.network)}
                )
                # The RR peers over the underlay, not an overlay.
                if network is None or nc.is_overlay(network.driver_spec):
                    continue
                return node.uuid, core_ip or str(port.ipv4), str(subnet.cidr)
        except Exception:
            # Unknown is not a reason to write; the next loop asks again.
            common.LOG.exception(
                "Cannot tell where this installation's route reflector is"
            )
        return None

    def _configured_or_core(self, configured: tp.List[str]) -> tp.List[str]:
        """An `[evpn]` address list, else the core's address.

        Used for the RR addresses a hypervisor's gobgpd peers with and for
        the host-local resolver's upstreams: both live on the core.
        """
        if configured:
            return list(configured)
        derived = self._derived_rr()
        return [derived[1]] if derived else []

    def _ensure_rr(self) -> None:
        """Maintain the bgp_rr resource for the configured RR agent."""
        derived = self._derived_rr()
        if common.CONF.evpn.rr_agent:
            rr_uuid = sys_uuid.UUID(common.CONF.evpn.rr_agent)
            peer_prefixes = list(common.CONF.evpn.rr_peer_prefixes)
        elif derived is not None:
            rr_uuid, _address, prefix = derived
            peer_prefixes = [prefix]
        else:
            return
        rr = evpn_models.BgpRr(
            uuid=rr_uuid,
            as_number=common.CONF.evpn.as_number,
            peer_prefixes=peer_prefixes,
            agent_uuid=rr_uuid,
        )
        written = self._write_resource(rr)
        if written:
            common.LOG.info("%s bgp_rr resource for agent %s", written, rr_uuid)

    # --- status ------------------------------------------------------------

    #: Kinds with no builder service, so this driver actualizes their status.
    OWNED_KINDS = (
        evpn_models.EvpnPort.get_resource_kind(),
        evpn_models.EvpnHost.get_resource_kind(),
        evpn_models.EvpnNf.get_resource_kind(),
        evpn_models.BgpRr.get_resource_kind(),
    )

    def _actualize_statuses(self) -> None:
        """Copy the agent-reported status onto the target rows of OWNED_KINDS.

        Same rule as the builders' `_actualize_resource_hash_status`: take
        ACTIVE only when hashes match (else it answers an older target);
        take any other status unconditionally. Two queries, writes on change.
        """
        actual = {
            (res.kind, res.uuid): res
            for res in ua_models.Resource.objects.get_all(
                filters={"kind": dm_filters.In(list(self.OWNED_KINDS))}
            )
        }
        host_statuses = {}
        for target in ua_models.TargetResource.objects.get_all(
            filters={"kind": dm_filters.In(list(self.OWNED_KINDS))}
        ):
            res = actual.get((target.kind, target.uuid))
            from exordos_core.network.contracts import applied_by_owner

            if res is not None and not applied_by_owner(
                target, res, require_hash=False
            ):
                res = None
            if target.kind == "evpn_host":
                host_statuses[target.uuid] = (
                    res.status
                    if res is not None
                    and (res.status != common.ACTIVE_STATUS or res.hash == target.hash)
                    else "IN_PROGRESS"
                )
            if res is None:
                continue
            status = target.status
            if (res.status == common.ACTIVE_STATUS and target.hash == res.hash) or (
                res.status != common.ACTIVE_STATUS and target.status != res.status
            ):
                status = res.status
            if status == target.status and target.full_hash == res.full_hash:
                continue
            target.status = status
            target.full_hash = res.full_hash
            target.update()
            common.LOG.debug(
                "Actualized %s %s to %s", target.kind, target.uuid, target.status
            )

        self._actualize_hypervisor_nodes(host_statuses)

    def _actualize_hypervisor_nodes(self, statuses: dict[sys_uuid.UUID, str]) -> None:
        """Host identities have no machine; their EVPN stack supplies status."""
        if not statuses:
            return
        hypervisors = {
            pool.hypervisor_node
            for pool in sys.modules[__package__].models.MachinePool.objects.get_all()
            if pool.hypervisor_node in statuses
        }
        if not hypervisors:
            return
        # Provisioned HW workloads retain their machine's lifecycle.
        hypervisors -= {
            machine.node
            for machine in sys.modules[__package__].models.Machine.objects.get_all(
                filters={"node": dm_filters.In(hypervisors)}
            )
        }
        if not hypervisors:
            return
        for node in sys.modules[__package__].models.Node.objects.get_all(
            filters={
                "uuid": dm_filters.In(hypervisors),
                "node_type": dm_filters.EQ("HW"),
            }
        ):
            status = statuses[node.uuid]
            if status not in ("ACTIVE", "IN_PROGRESS", "ERROR"):
                status = "IN_PROGRESS"
            if node.status != status:
                node.status = status
                # Remove only the scheduler's obsolete diagnostic.
                if node.description == "No suitable HW machines found":
                    node.description = ""
                node.save()
