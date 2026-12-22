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


import sys
import types
import typing as tp
import urllib.parse as urlparse
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import evpn_records
from restalchemy.dm import filters as dm_filters
from restalchemy.storage import exceptions as ra_storage_exc

from exordos_core.compute.dm import models
from exordos_core.network.driver.evpn import common
from exordos_core.network.evpn.dm import models as evpn_models


class _NetworkFunctionsMixin:
    """Seeds and compiles per-host DHCP, DNS, and proxy network function slices."""

    # --- network functions ------------------------------------------------

    def _host_services(
        self, port: models.Port, subnet: models.Subnet, seed: bool = True
    ) -> tp.List[dict]:
        """Descriptors of the functions serving this port.

        DHCP belongs to the subnet, DNS and proxy to the network. Only
        DHCP and DNS need stored objects. The subnet's
        ``dhcp`` flag supplies the default; Port's ``dhcp``/``dns`` toggles
        override whether a function is attached.
        """

        def wanted(kind: str) -> bool:
            explicit = getattr(port, kind, None)
            if isinstance(explicit, bool):
                return explicit
            return subnet.dhcp if kind == "dhcp" else True

        services = []
        for nf in self._service_nfs(subnet, seed=seed):
            if not wanted(nf.kind):
                continue
            # Function settings ride in the evpn_nf slice. Intercept selectors
            # affect guest flows and therefore belong to the port target.
            descriptor = {"kind": nf.kind}
            if nf.kind in {"dns", "proxy"}:
                gateway = evpn_records.default_gateway(
                    self._dhcp_record(subnet)["routers"]
                )
                destinations = [urlparse.urlsplit(common.DEFAULT_NETBOOT_URL).hostname]
                if gateway and str(gateway) not in destinations:
                    destinations.append(str(gateway))
                descriptor["config"] = {"destinations": destinations}
            if nf.kind == "proxy":
                # Exception: door ports are per-guest intercept flows, so
                # they must be in the port's hash or a new door would never
                # be delivered. Costs a re-apply when the doors change.
                descriptor["config"]["ports"] = common._proxy_service_ports(
                    subnet.network
                )
            services.append(descriptor)
        return services

    def _service_nfs(self, subnet: models.Subnet, seed: bool = True) -> tp.List[tp.Any]:
        """The subnet's and network's service functions, in a stable order."""
        from exordos_core.user_api.network.dm import network_function as nf_dm

        if seed:
            self._seed_service_nfs(subnet)
        reconcile = common._RECONCILE_READS.get()
        cache = (
            reconcile.setdefault("nf-rows", {})
            if seed
            and reconcile is not None
            and reconcile.get("seeded-subnet") == subnet.uuid
            else None
        )
        found = {}
        for owner, uuid in (
            ("owner_subnet", subnet.uuid),
            ("owner_network", subnet.network),
        ):

            def read(owner=owner, uuid=uuid):
                return nf_dm.NetworkFunction.objects.get_all(
                    filters={owner: dm_filters.EQ(uuid)}
                )

            rows = (
                common._cached_read(cache, (owner, str(uuid)), read)
                if seed
                else common._comparison_read(("nf", owner, str(uuid)), read)
            )
            for nf in rows:
                found.setdefault(nf.kind, nf)
        if subnet.network is not None and "proxy" not in found:
            found["proxy"] = types.SimpleNamespace(
                uuid=sys_uuid.uuid5(common.NF_SLICE_NS, f"{subnet.network}:proxy"),
                kind="proxy",
                owner_subnet=None,
                owner_network=subnet.network,
                render_config=lambda defaults: dict(defaults),
            )
        return [found[kind] for kind in ("dhcp", "dns", "proxy") if kind in found]

    def refresh_generated(self, subnet: models.Subnet) -> None:
        """Seed services and refresh host slices even when no port changes."""
        self._seed_service_nfs(subnet)
        agents = {
            res.agent
            for res in self._list_resources(
                evpn_models.EvpnPort.get_resource_kind(), subnet.uuid
            )
            if res.agent is not None
        }
        if not agents:
            return
        nfs = self._service_nfs(subnet)
        for agent in agents:
            try:
                if common._RECONCILE_READS.get() is not None:
                    self._ensure_host(agent)
                self._ensure_host_nfs(agent, subnet, nfs=nfs)
            except Exception:
                common.LOG.exception(
                    "Could not refresh the function slices of %s on %s",
                    subnet.uuid,
                    agent,
                )

    def _nf_defaults(self, subnet: models.Subnet) -> dict:
        """Compute service defaults for this compilation, without storing them."""

        def prepare():
            return {
                "dhcp": {"filename": common.DEFAULT_NETBOOT_URL},
                "dns": {
                    "forwarders": self._configured_or_core(
                        common.CONF.evpn.dns_forwarders
                    ),
                    "zone_suffix": common.CONF.evpn.dns_zone_suffix,
                    # The platform's name and the doors' domains resolve to
                    # the serving hypervisor, the only one a guest can reach.
                    "platform_names": [common.CONF.boot_api.gc_host]
                    + sys.modules[__package__]._proxy_service_domains(subnet.network),
                },
                "proxy": {
                    "forwards": sys.modules[__package__]._default_proxy_forwards(
                        subnet
                    ),
                    "ports": common._platform_ports(),
                    "apis": list(common.CONF.evpn.proxy_apis),
                    "services": sys.modules[__package__]._proxy_services(
                        subnet.network
                    ),
                },
            }

        return common._cached_read(
            common._RECONCILE_READS.get(), ("nf-defaults", str(subnet.uuid)), prepare
        )

    def _seed_service_nfs(self, subnet: models.Subnet) -> None:
        """Seed owned service rows with empty caller overrides."""
        from exordos_core.user_api.network.dm import network_function as nf_dm

        cache = common._RECONCILE_READS.get()
        if cache is not None:
            if cache.get("seeded-subnet") == subnet.uuid:
                return
            cache.pop("seeded-subnet", None)
            cache.pop("nf-rows", None)

        complete = True
        for kind, owner_field, owner_uuid in (
            ("dhcp", "owner_subnet", subnet.uuid),
            ("dns", "owner_network", subnet.network),
        ):
            if owner_uuid is None:
                continue
            nf = nf_dm.NetworkFunction.objects.get_one_or_none(
                filters={
                    "kind": dm_filters.EQ(kind),
                    owner_field: dm_filters.EQ(owner_uuid),
                }
            )
            if nf is not None:
                continue
            try:
                nf_dm.NetworkFunction(
                    uuid=sys_uuid.uuid4(),
                    name="%s-%s" % (kind, owner_uuid),
                    project_id=subnet.project_id,
                    kind=kind,
                    **{owner_field: owner_uuid},
                ).insert()
                common.LOG.info("Seeded the %s function of %s", kind, owner_uuid)
            except Exception:
                # Another compile pass may have seeded it a moment ago; the
                # next iteration reads whichever won.
                common.LOG.exception(
                    "Could not seed the %s function of %s", kind, owner_uuid
                )
                complete = False
        if complete and cache is not None:
            cache["seeded-subnet"] = subnet.uuid

    def _dns_records(self):
        def read():
            subnets = models.Subnet.objects.get_all(
                filters={"network": dm_filters.EQ(self._network.uuid)}
            )
            if not subnets:
                return []
            ports = models.Port.objects.get_all(
                filters={
                    "subnet": dm_filters.In([subnet.uuid for subnet in subnets]),
                    "node": dm_filters.IsNot(None),
                }
            )
            ports = [
                port
                for port in ports
                if port.node is not None and port.ipv4 and port.dns is not False
            ]
            node_ids = {port.node for port in ports if not port.name}
            nodes = (
                {
                    node.uuid: node
                    for node in models.Node.objects.get_all(
                        filters={"uuid": dm_filters.In(list(node_ids))}
                    )
                }
                if node_ids
                else {}
            )
            records = []
            for port in ports:
                name = self._guest_name(port, nodes)
                if name:
                    records.append({"name": name, "ipv4": str(port.ipv4)})
            return sorted(records, key=lambda record: (record["name"], record["ipv4"]))

        return common._cached_read(
            common._RECONCILE_READS.get(),
            ("dns-records", str(self._network.uuid)),
            read,
        )

    def _ensure_host_nfs(
        self,
        node_uuid: sys_uuid.UUID,
        subnet: models.Subnet,
        nfs: tp.Optional[tp.List[tp.Any]] = None,
    ) -> None:
        """Deliver this subnet's functions to a host, one slice each.

        A slice (uuid5 of function and host) carries the function's config,
        so editing a function moves only slices, never port hashes.
        ``nfs`` lets a caller visiting several hosts read them once.
        """
        for nf in self._service_nfs(subnet) if nfs is None else nfs:
            slice_uuid = sys_uuid.uuid5(
                common.NF_SLICE_NS, "%s:%s" % (nf.uuid, node_uuid)
            )
            config = nf.render_config(self._nf_defaults(subnet).get(nf.kind, {}))
            if nf.kind == "dhcp":
                config["_subnet_uuid"] = str(subnet.uuid)
            if nf.kind == "dns":
                config["records"] = self._dns_records()
            compiled = evpn_models.EvpnNf(
                uuid=slice_uuid,
                kind=nf.kind,
                vni=self._vni,
                config=config,
                agent_uuid=node_uuid,
            )
            cache = common._RECONCILE_READS.get()
            if cache is not None:
                targets = cache.setdefault("nf-targets", {})
                if nf.kind == "proxy" and slice_uuid in targets:
                    previous, _ = targets[slice_uuid]
                    forwards = set(previous.config.get("forwards", ()))
                    forwards.update(config.get("forwards", ()))
                    # More specific paths must precede the Boot catch-all.
                    compiled.config["forwards"] = sorted(
                        forwards, key=lambda rule: (-len(rule.partition("=")[0]), rule)
                    )
                targets[slice_uuid] = (compiled, subnet.uuid)
                continue
            written = self._write_resource(compiled, master=subnet.uuid)
            if written:
                common.LOG.info(
                    "%s the %s slice of %s on node %s",
                    written,
                    nf.kind,
                    nf.uuid,
                    node_uuid,
                )

    def _collect_host_nfs(
        self, node_uuid: sys_uuid.UUID, subnet: models.Subnet
    ) -> None:
        """Drop function slices from a host that lost its guests.

        A slice makes the host serve the VNI, so a stale one keeps the
        network there. Subnet-owned slices go with the host's last port on
        the subnet; network-owned ones with its last port on the network.
        """
        # Not `list_subnets`: that runs the loop's maintenance pass.
        subnets = {
            str(res.value["uuid"])
            for res in self._list_resources(common.SUBNET_KIND, self._network.uuid)
        }
        serving = {
            str(res.master)
            for res in ua_models.TargetResource.objects.get_all(
                filters={
                    "kind": dm_filters.EQ(evpn_models.EvpnPort.get_resource_kind()),
                    "agent": dm_filters.EQ(node_uuid),
                }
            )
        } & subnets
        # Include the synthetic proxy without seeding rows on the delete path.
        for nf in self._service_nfs(subnet, seed=False):
            if nf.owner_subnet is not None:
                if str(subnet.uuid) in serving:
                    continue
            elif serving:
                continue
            slice_uuid = sys_uuid.uuid5(
                common.NF_SLICE_NS, "%s:%s" % (nf.uuid, node_uuid)
            )
            cache = common._RECONCILE_READS.get()
            if cache is not None:
                cache.get("nf-targets", {}).pop(slice_uuid, None)
            try:
                self._get_resource(
                    evpn_models.EvpnNf.get_resource_kind(), slice_uuid
                ).delete()
                common.LOG.info(
                    "Collected the %s slice of %s on node %s",
                    nf.kind,
                    nf.uuid,
                    node_uuid,
                )
            except ra_storage_exc.RecordNotFound:
                pass
