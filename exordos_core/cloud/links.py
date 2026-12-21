# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

import contextlib
import functools
import ipaddress
import logging
import uuid

from gcl_looper.services import basic
from gcl_sdk.agents.universal.dm import models as ua
from gcl_sdk.cloud import openvpn
from gcl_sdk.cloud.drivers import openstack
from restalchemy.dm import filters
from restalchemy.dm import models as dm
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.storage import exceptions
from restalchemy.storage.sql import orm

from exordos_core.cloud import local
from exordos_core.cloud import locking
from exordos_core.cloud import models
from exordos_core.cloud import polling
from exordos_core.common import exceptions as common_exceptions
from exordos_core.common.dm import models as dm_models
from exordos_core.compute.dm import models as compute
from exordos_core.network import contracts

LOG = logging.getLogger(__name__)
KIND = "cloud_net_link"


class CloudLinkEndpoint(dm.ModelWithUUID, orm.SQLStorableWithJSONFieldsMixin):
    """Retain subnet ownership until provider and peer cleanup has finished."""

    __tablename__ = "cloud_link_endpoints"
    __jsonfields__ = ["definition"]
    link = properties.property(types.UUID(), required=True)
    subnet = properties.property(types.UUID(), required=True)
    connection = properties.property(types.AllowNone(types.UUID()), default=None)
    definition = properties.property(types.Dict(), required=True)


def endpoints_for_subnet(subnet, session=None):
    return CloudLinkEndpoint.objects.get_all(
        filters={"subnet": filters.EQ(subnet)}, session=session
    )


def _tunnel_blocks(allocated, cidrs):
    # A gateway belongs to one link. Retain the blocks of peers still draining.
    used = {e["tunnel_cidr"] for e in allocated.values()}
    prefixes = [ipaddress.IPv4Network(cidr) for cidr in cidrs.values()]
    for block in ipaddress.IPv4Network("100.127.0.0/16").subnets(new_prefix=24):
        if str(block) not in used and not any(block.overlaps(p) for p in prefixes):
            yield block


class CloudNetworkLink(
    dm_models.ModelWithFullAsset, orm.SQLStorableWithJSONFieldsMixin, ua.ResourceMixin
):
    __tablename__ = "cloud_network_links"
    __jsonfields__ = ["endpoints", "transport", "secrets", "state", "recovery"]
    owner_network = properties.property(types.AllowNone(types.UUID()), default=None)
    endpoints = properties.property(types.TypedList(types.Dict()), required=True)
    transport = properties.property(
        types.Dict(),
        default=lambda: {"driver": "openvpn", "protocol": "tcp", "port": 443},
    )
    mtu = properties.property(
        types.Integer(min_value=1280, max_value=1500), default=1380
    )
    secrets = properties.property(types.Dict(), default=dict)
    state = properties.property(types.Dict(), default=dict)
    recovery = properties.property(types.Dict(), default=dict)
    status = properties.property(
        types.Enum(["NEW", "IN_PROGRESS", "ACTIVE", "DELETING", "ERROR"]), default="NEW"
    )

    def _validate(self, session):
        from exordos_core.network import routed

        native = routed.native_subnets(self, session)
        transport = {
            "driver": "openvpn",
            "protocol": "tcp",
            "port": 443,
            **self.transport,
        }
        if (
            set(transport) != {"driver", "protocol", "port"}
            or transport["driver"] != "openvpn"
            or transport["protocol"] not in {"tcp", "udp"}
            or type(transport["port"]) is not int
            or not 1 <= transport["port"] <= 65535
        ):
            raise common_exceptions.ValidateException(err="Unsupported cloud link transport")
        self.transport = transport
        if len(self.endpoints) < 2:
            raise common_exceptions.ValidateException(err="A cloud link requires at least 2 endpoints")
        seen, local_nodes, prefixes, definitions = set(), set(), [], []
        allocated = [
            ipaddress.IPv4Network(e["tunnel_cidr"])
            for e in self.secrets.get("endpoints", {}).values()
        ]

        for endpoint in self.endpoints:
            try:
                subnet_id = uuid.UUID(endpoint["subnet"])
            except (KeyError, TypeError, ValueError) as error:
                raise common_exceptions.ValidateException(
                    err="An endpoint requires a subnet UUID"
                ) from error
            subnet = compute.Subnet.objects.get_one(
                filters={
                    "uuid": filters.EQ(subnet_id),
                    "project_id": filters.EQ(self.project_id),
                },
                session=session,
            )
            network = compute.Network.objects.get_one(
                filters={"uuid": filters.EQ(subnet.network)}, session=session
            )
            network = routed.provider_network(network, subnet)
            try:
                prefix = ipaddress.IPv4Network(str(subnet.cidr))
            except ValueError as error:
                raise common_exceptions.ValidateException(
                    err="Cloud links require IPv4 subnets"
                ) from error
            if (
                subnet_id in seen
                or not prefix.prefixlen
                or any(prefix.overlaps(p) for p in prefixes + allocated)
            ):
                raise common_exceptions.ValidateException(
                    err="Link endpoints must have distinct, non-overlapping IPv4 subnets"
                )
            seen.add(subnet_id)
            prefixes.append(prefix)
            config = dict(endpoint, subnet=str(subnet_id))
            role = config.get("role", "auto")
            if role not in openvpn.ROLES:
                raise common_exceptions.ValidateException(
                    err="Endpoint role must be auto, server or client"
                )
            try:
                for previous, _, definition in definitions:
                    if frozenset((str(subnet_id), str(previous))) in native:
                        continue
                    openvpn.serves(
                        subnet_id, previous, role, definition.get("role", "auto")
                    )
            except ValueError as error:
                raise common_exceptions.ValidateException(err=str(error)) from error
            if role == "auto":
                config.pop("role", None)
            if network.driver_spec.get("driver") == "cloud":
                connection = models.connection(
                    network.driver_spec["connection"], self.project_id, session
                )
                core_provider = connection.driver_spec.KIND == "core"
                transport_field = (
                    "external_subnet" if core_provider else "external_network"
                )
                try:
                    allowed = {
                        "subnet",
                        "gateway_image",
                        transport_field,
                        "gateway_cores",
                        "gateway_ram",
                        "role",
                    }
                    if core_provider:
                        allowed.add("gateway_disk")
                    if set(config) - allowed:
                        raise ValueError("Unknown cloud endpoint option")
                    if (
                        not isinstance(config["gateway_image"], str)
                        or not config["gateway_image"].strip()
                    ):
                        raise ValueError("Gateway image is required")
                    config[transport_field] = str(uuid.UUID(config[transport_field]))
                    resources = [("gateway_cores", 1, 1), ("gateway_ram", 1024, 512)]
                    if core_provider:
                        resources.append(("gateway_disk", 8, 1))
                    for field, default, minimum in resources:
                        config.setdefault(field, default)
                        if type(config[field]) is not int or config[field] < minimum:
                            raise ValueError("Invalid gateway resources")
                except (KeyError, TypeError, ValueError) as error:
                    raise common_exceptions.ValidateException(err=str(error)) from error
                connection = models.connection(
                    network.driver_spec["connection"], self.project_id, session
                )
                connection_id = connection.uuid
            elif "external_subnet" in config:
                try:
                    if set(config) - {
                        "subnet",
                        "external_subnet",
                        "gateway_image",
                        "gateway_cores",
                        "gateway_ram",
                        "gateway_disk",
                        "role",
                    }:
                        raise ValueError("Unknown local gateway option")
                    if network.driver_spec.get("driver") != "ovs_evpn":
                        raise ValueError("Managed local gateways require an SDN subnet")
                    if (
                        not isinstance(config["gateway_image"], str)
                        or not config["gateway_image"].strip()
                    ):
                        raise ValueError("Gateway image is required")
                    external = compute.Subnet.objects.get_one(
                        filters={
                            "uuid": filters.EQ(uuid.UUID(config["external_subnet"])),
                            "project_id": filters.EQ(self.project_id),
                        },
                        session=session,
                    )
                    external_network = compute.Network.objects.get_one(
                        filters={"uuid": filters.EQ(external.network)},
                        session=session,
                    )
                    if external_network.driver_spec.get("driver") != "flat_bridge":
                        raise ValueError("Local gateway external subnet must be flat")
                    if not external.placeable or external.next_server is not None:
                        raise ValueError("Gateway external subnet must be placeable")
                    if prefix.overlaps(ipaddress.IPv4Network(str(external.cidr))):
                        raise ValueError("Gateway private and external subnets overlap")
                    config["external_subnet"] = str(external.uuid)
                    for field, default, minimum in [
                        ("gateway_cores", 1, 1),
                        ("gateway_ram", 1024, 512),
                        ("gateway_disk", 8, 1),
                    ]:
                        config.setdefault(field, default)
                        if type(config[field]) is not int or config[field] < minimum:
                            raise ValueError("Invalid gateway resources")
                except (KeyError, TypeError, ValueError) as error:
                    raise common_exceptions.ValidateException(err=str(error)) from error
                connection_id = None
            else:
                try:
                    if (
                        set(config) - {"subnet", "agent", "endpoint", "role"}
                        or "agent" not in config
                        or (role != "client" and "endpoint" not in config)
                    ):
                        raise ValueError(
                            "A local endpoint requires subnet and agent; auto/server also require a public endpoint"
                        )
                    config["agent"] = str(uuid.UUID(config["agent"]))
                    if "endpoint" in config:
                        config["endpoint"] = str(
                            ipaddress.IPv4Address(config["endpoint"])
                        )
                    agent = ua.UniversalAgent.objects.get_one(
                        filters={"uuid": filters.EQ(config["agent"])}, session=session
                    )
                    if KIND not in agent.capabilities.get("capabilities", []):
                        raise ValueError(
                            "Local gateway agent must advertise cloud_net_link"
                        )
                    compute.Node.objects.get_one(
                        filters={
                            "uuid": filters.EQ(agent.node),
                            "project_id": filters.EQ(self.project_id),
                        },
                        session=session,
                    )
                    if agent.node in local_nodes:
                        raise ValueError(
                            "A local host can serve only one link endpoint"
                        )
                    local_nodes.add(agent.node)
                    for binding in CloudLinkEndpoint.objects.get_all(session=session):
                        if (
                            binding.connection is not None
                            or binding.subnet == subnet_id
                        ):
                            continue
                        if local.managed(binding):
                            other_node = binding.uuid
                        else:
                            other = ua.UniversalAgent.objects.get_one_or_none(
                                filters={
                                    "uuid": filters.EQ(binding.definition["agent"])
                                },
                                session=session,
                            )
                            other_node = other.node if other is not None else None
                        if other_node == agent.node:
                            raise ValueError(
                                "A local host already serves another link endpoint"
                            )
                except (TypeError, ValueError) as error:
                    raise common_exceptions.ValidateException(err=str(error)) from error
                connection_id = None
            owned = endpoints_for_subnet(subnet.uuid, session)
            if any(e.link != self.uuid for e in owned):
                raise exceptions.ConflictRecords(
                    model="CloudNetworkLink", msg="Subnet belongs to another cloud link"
                )
            definitions.append((subnet_id, connection_id, config))
        return definitions

    def _sync_bindings(self, definitions, session, *, previous_subnets=frozenset()):
        for subnet_id, connection, definition in definitions:
            existing = endpoints_for_subnet(subnet_id, session)
            if existing:
                if subnet_id not in previous_subnets:
                    raise exceptions.ConflictRecords(
                        model="CloudNetworkLink", msg="Endpoint cleanup is in progress"
                    )
                if existing[0].definition != definition:
                    raise exceptions.ConflictRecords(
                        model="CloudNetworkLink",
                        msg="Change gateway placement by removing and reattaching the endpoint",
                    )
            else:
                CloudLinkEndpoint(
                    link=self.uuid,
                    subnet=subnet_id,
                    connection=connection,
                    definition=definition,
                ).insert(session=session)
        self.endpoints = [definition for _, _, definition in definitions]

    def insert(self, session=None):
        with contracts.atomic_session(self._get_engine(), session) as current:
            current.execute("SELECT pg_advisory_xact_lock(1129074520, 0)")
            definitions = self._validate(current)
            self.endpoints = [d for _, _, d in definitions]
            result = super().insert(session=current)
            self._sync_bindings(definitions, current)
            return result

    def update(self, session=None, force=False):
        with contracts.atomic_session(self._get_engine(), session) as current:
            current.execute("SELECT pg_advisory_xact_lock(1129074520, 0)")
            stored = self.objects.get_one(
                filters={"uuid": filters.EQ(self.uuid)}, session=current
            )
            if stored.status == "DELETING":
                raise exceptions.ConflictRecords(
                    model="CloudNetworkLink", msg="Link cleanup is in progress"
                )
            if (
                self.project_id != stored.project_id
                or self.transport != stored.transport
                or self.mtu != stored.mtu
            ):
                raise exceptions.ConflictRecords(
                    model="CloudNetworkLink",
                    msg="Link transport and project are immutable",
                )
            self.state, self.secrets, self.recovery = (
                stored.state,
                stored.secrets,
                stored.recovery,
            )
            self._sync_bindings(
                self._validate(current),
                current,
                previous_subnets={
                    uuid.UUID(endpoint["subnet"]) for endpoint in stored.endpoints
                },
            )
            self.status = (
                "IN_PROGRESS" if self.endpoints != stored.endpoints else stored.status
            )
            return super().update(session=current, force=force)

    def delete(self, session=None, **kwargs):
        with contracts.atomic_session(self._get_engine(), session) as current:
            current.execute("SELECT pg_advisory_xact_lock(1129074520, 0)")
            stored = self.objects.get_one(
                filters={"uuid": filters.EQ(self.uuid)}, session=current
            )
            stored.status = "DELETING"
            orm.SQLStorableMixin.update(stored, session=current)

    def request_recovery(self, subnet):
        with contracts.atomic_session(self._get_engine(), None) as current:
            current.execute("SELECT pg_advisory_xact_lock(1129074520, 0)")
            stored = self.objects.get_one(
                filters={"uuid": filters.EQ(self.uuid)}, session=current
            )
            if stored.status == "DELETING":
                raise exceptions.ConflictRecords(
                    model="CloudNetworkLink", msg="Link cleanup is in progress"
                )
            endpoint = CloudLinkEndpoint.objects.get_one(
                filters={"link": filters.EQ(self.uuid), "subnet": filters.EQ(subnet)},
                session=current,
            )
            server = stored.state.get(str(endpoint.uuid), {}).get("server_id")
            if endpoint.connection is None or not server:
                raise common_exceptions.ValidateException(
                    err="Only a provisioned cloud gateway can be recovered"
                )
            stored.recovery = {**stored.recovery, str(endpoint.uuid): server}
            stored.status = "IN_PROGRESS"
            orm.SQLStorableMixin.update(stored, session=current)
            return stored

    def complete_recovery(self, endpoint, old_server):
        with contracts.atomic_session(self._get_engine(), None) as current:
            current.execute("SELECT pg_advisory_xact_lock(1129074520, 0)")
            stored = self.objects.get_one(
                filters={"uuid": filters.EQ(self.uuid)}, session=current
            )
            if stored.recovery.get(str(endpoint)) == old_server:
                stored.recovery = {
                    key: value
                    for key, value in stored.recovery.items()
                    if key != str(endpoint)
                }
                orm.SQLStorableMixin.update(stored, session=current)
            self.recovery = stored.recovery

    def observed(self, **fields):
        with contracts.atomic_session(self._get_engine(), None) as current:
            current.execute("SELECT pg_advisory_xact_lock(1129074520, 0)")
            stored = self.objects.get_one(
                filters={"uuid": filters.EQ(self.uuid)}, session=current
            )
            changed = False
            for name, value in fields.items():
                if name == "status" and stored.status == "DELETING":
                    continue
                if name == "status" and (
                    stored.endpoints != self.endpoints
                    or (value == "ACTIVE" and stored.recovery)
                ):
                    value = "IN_PROGRESS"
                if getattr(stored, name) != value:
                    setattr(stored, name, value)
                    changed = True
            if changed:
                orm.SQLStorableMixin.update(stored, session=current)
            for name in fields:
                setattr(self, name, getattr(stored, name))


class CloudLinkService(basic.BasicService):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._polls = polling.PollSchedule()

    @staticmethod
    def _poll_stamp(link, bindings):
        ids = {e.uuid for e in bindings}
        targets = ua.TargetResource.fetch_by_uuids(ids, [KIND])
        actual = ua.Resource.fetch_by_uuids(ids, [KIND])
        if len(targets) != len(ids) or set(actual) != set(targets):
            return None
        if any(
            r.hash != targets[key].hash or r.value.get("status") != "ACTIVE"
            for key, r in actual.items()
        ):
            return None
        return (
            polling.fingerprint(
                (link.endpoints, link.transport, link.mtu, link.state, link.recovery)
            ),
            frozenset((key, t.hash, t.agent) for key, t in targets.items()),
        )

    @staticmethod
    def _bindings(link):
        return CloudLinkEndpoint.objects.get_all(
            filters={"link": filters.EQ(link.uuid)}
        )

    @staticmethod
    def _cidrs(endpoints):
        subnets = compute.Subnet.objects.get_all(
            filters={"uuid": filters.In([e.subnet for e in endpoints])}
        )
        prefixes = {s.uuid: str(s.cidr) for s in subnets}
        return {e.uuid: prefixes[e.subnet] for e in endpoints}

    @staticmethod
    def _material(link, endpoints, cidrs, native=frozenset()):
        secrets = link.secrets
        changed = False
        if not secrets:
            secrets = {"ca": openvpn.certificate(str(link.uuid)), "endpoints": {}}
            changed = True
        elif openvpn.expiring(secrets["ca"]["cert"]):
            # Keep the signing key so old and renewed trust stores both accept
            # leaf certificates while agents apply the update independently.
            secrets["ca"] = openvpn.certificate(
                str(link.uuid), private_key=secrets["ca"]["key"]
            )
            changed = True
        available = _tunnel_blocks(secrets["endpoints"], cidrs)
        for endpoint in endpoints:
            own = str(endpoint.uuid)
            if own in secrets["endpoints"]:
                entry = secrets["endpoints"][own]
                for role in ["server", "client"]:
                    if openvpn.expiring(entry[role]["cert"]):
                        entry[role] = openvpn.certificate(
                            endpoint.uuid.hex + "-" + role,
                            secrets["ca"],
                            server=role == "server",
                        )
                        changed = True
                continue
            tunnel = next(available, None)
            if tunnel is None:
                raise ValueError("No free OpenVPN tunnel subnet")
            secrets["endpoints"][own] = {
                "server": openvpn.certificate(
                    endpoint.uuid.hex + "-server", secrets["ca"], server=True
                ),
                "client": openvpn.certificate(
                    endpoint.uuid.hex + "-client", secrets["ca"]
                ),
                "tls_server_key": openvpn.tls_key(),
                "tls_clients": {},
                "tunnel_cidr": str(tunnel),
            }
            changed = True
        for endpoint in endpoints:
            own = secrets["endpoints"][str(endpoint.uuid)]
            for server in endpoints:
                if (
                    server.uuid == endpoint.uuid
                    or (
                        native
                        and frozenset((str(server.subnet), str(endpoint.subnet)))
                        in native
                    )
                    or not openvpn.serves(
                        server.uuid,
                        endpoint.uuid,
                        server.definition.get("role", "auto"),
                        endpoint.definition.get("role", "auto"),
                    )
                    or server.uuid.hex in own["tls_clients"]
                ):
                    continue
                own["tls_clients"][server.uuid.hex] = openvpn.tls_key(
                    secrets["endpoints"][str(server.uuid)]["tls_server_key"]
                )
                changed = True
        if changed:
            link.observed(secrets=secrets, status="IN_PROGRESS")
        return secrets

    @staticmethod
    def _gateway(connection):
        if connection is None:
            return local
        from gcl_sdk.cloud.drivers import core

        from exordos_core.cloud import core_links
        from exordos_core.cloud import openstack_links

        cloud = models.provider(models.connection(connection))
        if isinstance(cloud, core.CoreDriver):
            return core_links.CoreGateway(cloud)
        return openstack_links.OpenStackGateway(cloud)

    @staticmethod
    def _target(endpoint, bundle, agent, generation):
        target = ua.TargetResource.objects.get_one_or_none(
            filters={"uuid": filters.EQ(endpoint.uuid), "kind": filters.EQ(KIND)}
        )
        value = {
            "uuid": str(endpoint.uuid),
            "configuration": bundle,
            "generation": generation,
        }
        if target is None:
            target = ua.TargetResource(
                uuid=endpoint.uuid, kind=KIND, agent=uuid.UUID(agent), value=value
            )
            target.calculate_hash()
            target.full_hash = target.hash
            target.insert()
        elif target.value != value or str(target.agent) != agent:
            target.value, target.agent = value, uuid.UUID(agent)
            target.calculate_hash()
            target.full_hash = target.hash
            target.update()
        return target

    @staticmethod
    def _remove(link, endpoint, gateway):
        for target in ua.TargetResource.objects.get_all(
            filters={"uuid": filters.EQ(endpoint.uuid), "kind": filters.EQ(KIND)}
        ):
            target.delete()
        actual = ua.Resource.objects.get_all(
            filters={"uuid": filters.EQ(endpoint.uuid), "kind": filters.EQ(KIND)}
        )
        if not gateway.remove(link, endpoint, actual):
            return False
        for obj in actual:
            obj.delete()
        endpoint.delete()
        return True

    def reconcile(self, link):
        from exordos_core.network import routed

        bindings = self._bindings(link)
        # Share clients only for this pass. Load removed sites before survivors.
        provider = functools.cache(self._gateway)
        if link.status == "DELETING":
            # Process every site even when an earlier one is still draining.
            removed = [self._remove(link, e, provider(e.connection)) for e in bindings]
            if all(removed):
                orm.SQLStorableMixin.delete(link)
            return
        wanted = {uuid.UUID(e["subnet"]) for e in link.endpoints}
        endpoints = sorted(
            [e for e in bindings if e.subnet in wanted], key=lambda e: e.uuid
        )
        removed = [e for e in bindings if e.subnet not in wanted]
        # Fence removed cloud sites even if an unavailable survivor cannot yet
        # acknowledge the new topology. Keep ownership until route cleanup.
        for endpoint in removed:
            provider(endpoint.connection).fence(endpoint)
        if len(endpoints) < 2:
            raise ValueError("Cloud link endpoints are missing")
        native = routed.native_subnets(link)
        cidrs = self._cidrs(endpoints)
        secrets = self._material(link, endpoints, cidrs, native)
        state = {
            str(e.uuid): provider(e.connection).reserve(
                link, e, [cidrs[p.uuid] for p in endpoints if p.uuid != e.uuid]
            )
            for e in endpoints
        }
        state.update(
            {
                str(e.uuid): link.state[str(e.uuid)]
                for e in removed
                if str(e.uuid) in link.state
            }
        )
        for key, value in state.items():
            previous = link.state.get(key, {})
            for field in ("server_id", "machine_id"):
                if field in previous:
                    value[field] = previous[field]
        # All public endpoints exist before the first gateway VM is created.
        link.observed(
            state=state,
            **({"status": "IN_PROGRESS"} if link.status in {"NEW", "ERROR"} else {}),
        )
        ready = True
        for endpoint in endpoints:
            own = dict(
                secrets["endpoints"][str(endpoint.uuid)],
                role=endpoint.definition.get("role", "auto"),
                cidr=cidrs[endpoint.uuid],
                gateway_ip=state[str(endpoint.uuid)].get("gateway_ip"),
            )
            peers = [
                {
                    "id": str(p.uuid),
                    "role": p.definition.get("role", "auto"),
                    "cidr": cidrs[p.uuid],
                    "endpoint": state[str(p.uuid)]["endpoint"],
                }
                for p in endpoints
                if p.uuid != endpoint.uuid
                and frozenset((str(p.subnet), str(endpoint.subnet))) not in native
            ]
            bundle = openvpn.render(
                endpoint.uuid,
                own,
                peers,
                secrets["ca"]["cert"],
                link.transport["protocol"],
                link.transport["port"],
                link.mtu,
            )
            current = state[str(endpoint.uuid)]
            gateway = provider(endpoint.connection)
            booted = gateway.boot(link, endpoint, current, bundle)
            gateway.routes(endpoint, current, [p["cidr"] for p in peers])
            target = self._target(
                endpoint,
                bundle,
                current["agent"],
                current.get("server_id", current.get("machine_id", str(endpoint.uuid))),
            )
            actual = ua.Resource.objects.get_one_or_none(
                filters={"uuid": filters.EQ(endpoint.uuid), "kind": filters.EQ(KIND)}
            )
            ready &= bool(
                booted
                and actual
                and actual.hash == target.hash
                and actual.value.get("status") == "ACTIVE"
            )
        # Withdraw removed peers before deleting their gateways. Disconnected
        # survivors retain their bindings until they apply the new configuration.
        if ready:
            for endpoint in removed:
                if self._remove(link, endpoint, provider(endpoint.connection)):
                    secrets["endpoints"].pop(str(endpoint.uuid), None)
                    state.pop(str(endpoint.uuid), None)
                else:
                    ready = False
        link.observed(
            state=state, secrets=secrets, status="ACTIVE" if ready else "IN_PROGRESS"
        )

    @openstack.network_inventory()
    def _iteration(self):
        with locking.provider_lock("cloud-network-links", blocking=False) as acquired:
            if not acquired:
                return
            links = CloudNetworkLink.objects.get_all()
            self._polls.retain(link.uuid for link in links)
            for link in links:
                retry_stamp = None
                try:
                    bindings = self._bindings(link)
                    connections = sorted(
                        {e.connection for e in bindings if e.connection is not None}
                    )
                    stamp = None
                    if connections and link.status == "ACTIVE":
                        stamp = self._poll_stamp(link, bindings)
                    retry_stamp = (
                        polling.fingerprint((link.endpoints, link.transport, link.mtu)),
                        link.status == "DELETING",
                        frozenset(polling.connection_stamps(connections).items()),
                    )
                    if not self._polls.due(link.uuid, (retry_stamp, stamp)):
                        continue
                    with contextlib.ExitStack() as stack:
                        for connection in connections:
                            stack.enter_context(locking.provider_lock(connection))
                        current = CloudNetworkLink.objects.get_one(
                            filters={"uuid": filters.EQ(link.uuid)}
                        )
                        self.reconcile(current)
                        if current.status == "ACTIVE" and stamp is not None:
                            self._polls.settled(link.uuid, (retry_stamp, stamp))
                        else:
                            self._polls.succeeded(link.uuid)
                except Exception as error:
                    if retry_stamp is not None and connections:
                        # The observed ERROR status invalidates the stable stamp.
                        self._polls.failed(link.uuid, (retry_stamp, None), error)
                    LOG.exception(
                        "Unable to reconcile cloud network link %s", link.uuid
                    )
                    current = CloudNetworkLink.objects.get_one_or_none(
                        filters={"uuid": filters.EQ(link.uuid)}
                    )
                    if current is not None:
                        current.observed(status="ERROR")
