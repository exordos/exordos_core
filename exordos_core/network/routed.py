# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

"""Placement and connectivity for subnets spanning local and remote providers."""

import contextlib
import contextvars
import dataclasses
import ipaddress
import itertools
import logging
import uuid

import netaddr
from restalchemy.dm import filters
from restalchemy.storage import exceptions
from restalchemy.storage.sql import orm

from exordos_core.common import exceptions as common_exceptions
from exordos_core.network import contracts

LOG = logging.getLogger(__name__)


def parts(network, session=None):
    from exordos_core.compute.dm import models

    return models.Subnet.objects.get_all(
        filters={"network": filters.EQ(network.uuid)}, session=session
    )


def owner(*, subnet, session=None):
    from exordos_core.compute.dm import models

    return models.Subnet.objects.get_one_or_none(
        filters={"uuid": filters.EQ(subnet)}, session=session
    )


def has_connections(network, session=None):
    from exordos_core.compute.dm import models

    return bool(models.Subnet.objects.get_all(
        filters={"network": filters.EQ(network.uuid), "connection": filters.IsNot(None)},
        session=session, limit=1,
    ))


def requested_network(
    value, project_id, session=None, *, allow_foreign=False, allow_missing=False
):
    from exordos_core.compute.dm import models

    if not isinstance(value, dict) or not value.get("network"):
        return None
    objects = models.Network.objects
    lookup = objects.get_one_or_none if allow_missing else objects.get_one
    network = lookup(
        filters={"uuid": filters.EQ(value["network"])}, session=session
    )
    if network is None or not has_connections(network, session):
        return None
    if session is not None:
        lock(network, session)
        network = models.Network.objects.get_one(
            filters={"uuid": filters.EQ(network.uuid)}, session=session
        )
    target_project = value.get("project_id", project_id)
    if str(target_project) != str(project_id) and not allow_foreign:
        raise common_exceptions.ValidateException(err="logical network belongs to another project")
    if (
        str(network.project_id) != str(target_project)
        and network.access != "public"
        and not allow_foreign
    ):
        raise common_exceptions.ValidateException(err="logical network belongs to another project")
    if network.driver_state.get("deleting"):
        raise common_exceptions.ValidateException(err="logical network cleanup is in progress")
    if value.get("target_ipv4") is not None or value.get("auto_floating_ip"):
        raise common_exceptions.ValidateException(
            err="logical network placement requires automatic private addressing"
        )
    return network


def validate_gateway_options(value, cloud=False):
    from gcl_sdk.cloud import openvpn

    allowed = {"role", "gateway_image", "gateway_cores", "gateway_ram"}
    allowed |= (
        {"external_subnet", "gateway_disk"}
        if cloud == "core"
        else {"external_network"}
        if cloud
        else {"external_subnet", "gateway_disk", "agent", "endpoint"}
    )
    if not isinstance(value, dict) or set(value) - allowed:
        raise common_exceptions.ValidateException(err="Invalid network gateway options")
    if value.get("role", "auto") not in openvpn.ROLES:
        raise common_exceptions.ValidateException(err="Invalid gateway role")
    for key in ("external_network", "external_subnet", "agent"):
        if key in value:
            try:
                uuid.UUID(str(value[key]))
            except (TypeError, ValueError):
                raise common_exceptions.ValidateException(err="Invalid gateway resource UUID") from None
    for key, minimum in (
        ("gateway_cores", 1),
        ("gateway_ram", 512),
        ("gateway_disk", 1),
    ):
        if key in value and (type(value[key]) is not int or value[key] < minimum):
            raise common_exceptions.ValidateException(err="Invalid gateway resources")
    for key in ("gateway_image", "endpoint"):
        if key in value and (not isinstance(value[key], str) or not value[key].strip()):
            raise common_exceptions.ValidateException(err="Invalid gateway image or endpoint")


def lock(network, session):
    session.execute(
        "SELECT pg_advisory_xact_lock(1381258580, hashtext(%s))", (str(network.uuid),)
    )


def validate_connectivity(value):
    policy = {"driver": "auto", "protocol": "tcp", "port": 443, "mtu": 1380, **value}
    if (
        set(policy) != {"driver", "protocol", "port", "mtu"}
        or policy["driver"] not in {"auto", "openvpn"}
        or policy["protocol"] not in {"tcp", "udp"}
        or type(policy["port"]) is not int
        or not 1 <= policy["port"] <= 65535
        or type(policy["mtu"]) is not int
        or not 1280 <= policy["mtu"] <= 1500
    ):
        raise common_exceptions.ValidateException(err="Invalid connectivity policy")


def placement(subnet, session):
    from exordos_core.cloud import models as cloud_models

    gateway = subnet.gateway
    kind = False
    if subnet.connection:
        session.execute(
            "SELECT pg_advisory_xact_lock(1129074517, hashtext(%s))",
            (str(subnet.connection),),
        )
        pool = cloud_models.connection(subnet.connection, subnet.project_id, session)
        kind = pool.driver_spec.KIND
        gateway = {**pool.network_defaults, **gateway}
    validate_gateway_options(gateway, kind)
    return gateway


def provider_id(network, connection):
    return uuid.uuid5(network, str(connection)) if connection else network


def provider_network(root, subnet):
    """Project a provider driver from the network and connection without a catalog row."""
    from exordos_core.compute.dm import models

    if not subnet.connection:
        return root
    spec = {"driver": "cloud", "connection": str(subnet.connection)}
    if external := subnet.gateway.get("external_network"):
        spec["external_network"] = external
    provider = models.Network(
        uuid=provider_id(root.uuid, subnet.connection),
        project_id=root.project_id,
        name=root.name,
        access=root.access,
        connectivity=root.connectivity,
        driver_spec=spec,
    )
    provider.root_uuid = root.uuid
    return provider


def current_provider(network):
    from exordos_core.compute.dm import models

    root_id = getattr(network, "root_uuid", None)
    root = models.Network.objects.get_one(
        filters={"uuid": filters.EQ(root_id or network.uuid)}
    )
    if root_id is None:
        return root
    for part in parts(root):
        if str(part.connection) == network.driver_spec["connection"] and part.status != "DELETING":
            return provider_network(root, part)
    return None


@dataclasses.dataclass(frozen=True)
class Site:
    subnet: uuid.UUID
    driver: dict
    gateway: dict
    router: uuid.UUID | None


def sites(root, members, session=None):
    if len(members) < 2:
        return []
    result = []
    for member in members:
        spec = provider_network(root, member).driver_spec
        domain = root.uuid if not member.connection else shared_router(root, member.connection)
        result.append(Site(member.uuid, spec, member.gateway, domain))
    return result


def topology(members):
    """Use native connectivity within a fabric and VPN between fabrics."""
    from gcl_sdk.cloud import openvpn

    native = set()
    endpoints = {}
    for left, right in itertools.combinations(members, 2):
        if left.router is not None and left.router == right.router:
            if left.driver.get("external_network") != right.driver.get("external_network"):
                raise common_exceptions.ValidateException(
                    err="Native subnets must use the same external network"
                )
            native.add(frozenset((str(left.subnet), str(right.subnet))))
            continue
        for site in (left, right):
            if site.subnet in endpoints:
                continue
            gateway = dict(site.gateway)
            if external := site.driver.get("external_network"):
                gateway.setdefault("external_network", external)
            if site.driver["driver"] == "cloud":
                if not gateway.get("gateway_image") or not (
                    gateway.get("external_network") or gateway.get("external_subnet")
                ):
                    raise common_exceptions.ValidateException(
                        err="Cloud connectivity requires a gateway image and external network"
                    )
            elif not gateway.get("agent") and not (
                gateway.get("gateway_image") and gateway.get("external_subnet")
            ):
                raise common_exceptions.ValidateException(
                    err="Local connectivity requires a gateway image and transport subnet"
                )
            endpoints[site.subnet] = {"subnet": str(site.subnet), **gateway}
        try:
            openvpn.serves(left.subnet, right.subnet, left.gateway.get("role", "auto"), right.gateway.get("role", "auto"))
        except ValueError as error:
            raise common_exceptions.ValidateException(err=str(error)) from None
    return list(endpoints.values()), native


def save_subnet(subnet, network, session):
    from exordos_core.compute.dm import models

    root = models.Network.objects.get_one(
        filters={"uuid": filters.EQ(network.uuid)}, session=session, locked=True
    )
    if root.driver_state.get("deleting"):
        raise exceptions.ConflictRecords(model="Network", msg="network cleanup is in progress")
    if subnet.project_id != root.project_id or root.driver_spec.get("driver") != "ovs_evpn":
        raise common_exceptions.ValidateException(err="Placement requires a project overlay network")
    if subnet.cidr is None or subnet.cidr.version != 4:
        raise common_exceptions.ValidateException(err="A subnet requires an IPv4 CIDR")
    if subnet.floating_pool or subnet.default_floating_pool or not subnet.placeable:
        raise common_exceptions.ValidateException(err="Placement requires a private workload subnet")
    current = parts(root, session)
    prefix = ipaddress.IPv4Network(str(subnet.cidr.cidr))
    for other in current:
        if other.floating_pool or not other.placeable:
            raise common_exceptions.ValidateException(err="Cannot connect an address pool")
        if prefix.overlaps(ipaddress.IPv4Network(str(other.cidr.cidr))):
            raise common_exceptions.ValidateException(err="Subnet CIDRs overlap")
    subnet.gateway = placement(subnet, session)
    if subnet.connection:
        subnet.status = "IN_PROGRESS"
        if subnet.routers is None and prefix.num_addresses > 2:
            subnet.routers = [{"to": netaddr.IPNetwork("0.0.0.0/0"), "via": netaddr.IPAddress(str(prefix.network_address + 1))}]
    subnet._validate_routes()
    topology(sites(root, [s for s in current if s.status != "DELETING"] + [subnet], session))
    return orm.SQLStorableMixin.insert(subnet, session=session)


def update_subnet(subnet, stored, session, force=False):
    from exordos_core.cloud import links
    from exordos_core.compute.dm import models

    root = models.Network.objects.get_one(
        filters={"uuid": filters.EQ(stored.network)}, session=session
    )
    lock(root, session)
    stored = models.Subnet.objects.get_one(
        filters={"uuid": filters.EQ(subnet.uuid)}, session=session, locked=True
    )
    if root.driver_state.get("deleting") or stored.status == "DELETING":
        raise exceptions.ConflictRecords(
            model="Subnet", msg="subnet cleanup is in progress"
        )
    for field in (
        "network",
        "cidr",
        "ip_range",
        "project_id",
        "connection",
    ):
        if getattr(subnet, field) != getattr(stored, field):
            raise exceptions.ConflictRecords(
                model="Subnet", msg=f"{field} is immutable"
            )
    subnet.status, subnet.error = stored.status, stored.error
    if subnet.routers != stored.routers or subnet.gateway != stored.gateway:
        local = provider_network(root, stored)
        subnet._validate_cloud_gateway_update(stored, local, session)
    if subnet.floating_pool or subnet.default_floating_pool or not subnet.placeable:
        raise common_exceptions.ValidateException(err="Placement requires a private workload subnet")
    if subnet.gateway != stored.gateway:
        if links.endpoints_for_subnet(subnet.uuid, session):
            raise exceptions.ConflictRecords(
                model="Subnet", msg="gateway placement is immutable while connected"
            )
        subnet.gateway = placement(subnet, session)
        if provider_network(root, subnet).driver_spec != local.driver_spec:
            raise exceptions.ConflictRecords(
                model="Subnet", msg="subnet provider placement is immutable"
            )
        members = [subnet if other.uuid == subnet.uuid else other
                   for other in parts(root, session) if other.status != "DELETING"]
        topology(sites(root, members, session))
    subnet._validate_routes()
    return orm.SQLStorableMixin.update(subnet, session=session, force=force)


def delete_subnet(subnet, session):
    from exordos_core.compute.dm import models

    root = models.Network.objects.get_one(
        filters={"uuid": filters.EQ(subnet.network)}, session=session
    )
    lock(root, session)
    if busy(subnet, session):
        raise exceptions.ConflictRecords(
            model="Subnet", msg="subnet has allocated resources"
        )
    subnet.status = "DELETING"
    return orm.SQLStorableMixin.update(subnet, session=session)


def busy(segment, session=None):
    from exordos_core.cloud import links
    from exordos_core.cloud import local as cloud_local
    from exordos_core.compute.dm import models
    from exordos_core.user_api.network.dm import models as catalog

    owned_links = {
        link.uuid
        for link in links.CloudNetworkLink.objects.get_all(
            filters={"owner_network": filters.EQ(segment.network)}, session=session
        )
    }
    endpoints = links.endpoints_for_subnet(segment.uuid, session)
    if any(endpoint.link not in owned_links for endpoint in endpoints):
        return True
    gateways = {e.uuid for e in endpoints if cloud_local.managed(e)}
    for model in (models.Node, models.NodeSet):
        if any(
            not (model is models.Node and item.uuid in gateways)
            and (
                str((item.properties.get_value("default_network") or {}).get("subnet"))
                == str(segment.uuid)
            )
            for item in model.objects.get_all(session=session)
        ):
            return True
    reservations = {endpoint.uuid for endpoint in endpoints}
    if any(
        address.uuid not in reservations or address.kind != "reservation"
        for address in catalog.Address.objects.get_all(
            filters={"subnet": filters.EQ(segment.uuid)}, session=session
        )
    ) or models.NodeSet.objects.get_all(
        filters={"network_subnet": filters.EQ(segment.uuid)}, session=session
    ):
        return True

    return any(
        p.node not in gateways and p.owner_node not in gateways
        for p in models.Port.objects.get_all(
            filters={"subnet": filters.EQ(segment.uuid)}, session=session
        )
    )


def delete_network(network, session=None):
    from exordos_core.compute.dm import models

    lock(network, session)
    for model in (models.Node, models.NodeSet):
        if any(
            str((item.properties.get_value("default_network") or {}).get("network"))
            == str(network.uuid)
            for item in model.objects.get_all(session=session)
        ):
            raise exceptions.ConflictRecords(
                model="Network", msg="network is referenced by nodes or node sets"
            )
    for segment in parts(network, session):
        if busy(segment, session):
            raise exceptions.ConflictRecords(
                model="Network", msg="network has allocated ports"
            )
        segment.status = "DELETING"
        orm.SQLStorableMixin.update(segment, session=session)
    network.driver_state = {**network.driver_state, "deleting": True}
    return orm.SQLStorableMixin.update(network, session=session)


def shared_router(root, connection):
    return uuid.uuid5(root.uuid, "router:" + str(connection))


def router_id(network, session=None):
    if network.driver_spec.get("driver") != "cloud" or not getattr(network, "root_uuid", None):
        return None
    return uuid.uuid5(network.root_uuid, "router:" + network.driver_spec["connection"])


_plans = contextvars.ContextVar("route_plans", default=None)


@contextlib.contextmanager
def route_plans():
    token = _plans.set({})
    try:
        yield
    finally:
        _plans.reset(token)


def _plan(root, members, session=None):
    # Recheck the inputs after taking the logical network lock. A concurrent
    # membership change must not be overwritten with a previous snapshot.
    inputs = sorted(sites(root, members, session), key=lambda site: site.subnet)
    plans = _plans.get()
    if plans is None:
        return topology(inputs)
    cached = plans.get(root.uuid)
    if cached is None or cached[0] != inputs:
        plans[root.uuid] = inputs, topology(inputs)
    return plans[root.uuid][1]


def link_destinations(link, subnet):
    from exordos_core.compute.dm import models

    plans = _plans.get()
    wanted = frozenset(e["subnet"] for e in link.endpoints)
    key = (link.uuid, wanted)
    if plans is not None and key in plans:
        return plans[key].get(str(subnet), [])
    native = native_subnets(link)
    prefixes = {
        str(s.uuid): str(s.cidr)
        for s in models.Subnet.objects.get_all(filters={"uuid": filters.In(list(wanted))})
    }
    ordered = sorted(prefixes.items(), key=lambda item: item[1])
    routes = {
        src: [
            cidr for dst, cidr in ordered
            if dst != src and frozenset((src, dst)) not in native
        ]
        for src in wanted
    }
    if plans is not None:
        plans[key] = routes
    return routes.get(str(subnet), [])


def native_subnets(link, session=None):
    from exordos_core.compute.dm import models

    if not isinstance(getattr(link, "owner_network", None), uuid.UUID):
        return set()
    root = models.Network.objects.get_one(
        filters={"uuid": filters.EQ(link.owner_network)}, session=session
    )
    wanted = {e["subnet"] for e in link.endpoints}
    members = [s for s in parts(root, session) if str(s.uuid) in wanted]
    return _plan(root, members, session)[1]


def candidate(node, pool):
    from exordos_core.cloud import links
    from exordos_core.compute.dm import models

    network = requested_network(
        node.properties.get_value("default_network"),
        placement_project(node),
        allow_missing=True,
    )
    if network is None:
        return None
    ports = models.Port.objects.get_all(filters={"node": filters.EQ(node.uuid)})
    for segment in parts(network):
        if ports and any(p.subnet != segment.uuid for p in ports if p.index == 0):
            continue
        if segment.status != "ACTIVE" or not segment.placeable or segment.floating_pool:
            continue
        if (
            (segment.connection and pool.is_cloud and pool.uuid == segment.connection)
            or (
                not segment.connection and not pool.is_cloud
                and getattr(pool.driver_spec, "ovs", False)
            )
        ):
            link = links.CloudNetworkLink.objects.get_one_or_none(
                filters={"owner_network": filters.EQ(network.uuid)}
            )
            if link is not None and not _gateway_ready(segment, link):
                continue
            return segment
    return False


def bind(node, pool, session):
    from exordos_core.compute.dm import models
    from exordos_core.network import node_creation

    segment = candidate(node, pool)
    if segment is None:
        return
    if segment is False:
        raise common_exceptions.ValidateException(err="No active network segment on the selected site")
    session.execute(
        "SELECT pg_advisory_xact_lock(1381258580, hashtext(%s))",
        (str(segment.network),),
    )
    segment = candidate(node, pool)
    if segment is False:
        raise common_exceptions.ValidateException(err="Network segment is no longer available")
    if models.Port.objects.get_all(
        filters={"node": filters.EQ(node.uuid)}, session=session
    ):
        return
    value = dict(node.properties.get_value("default_network"))
    value.pop("network")
    value["subnet"] = str(segment.uuid)
    node_creation.create_default_port(
        node, value, workload_project(node, session), session, allow_foreign=True
    )


def workload_project(node, session=None):
    from exordos_core.compute import constants
    from exordos_core.compute.dm import models

    if node.node_set is not None and node.project_id == constants.NODE_SET_PROJECT:
        parent = models.NodeSet.objects.get_one(
            filters={"uuid": filters.EQ(node.node_set)}, session=session
        )
        return parent.project_id
    return node.project_id


def placement_project(node, session=None):
    return (node.properties.get_value("default_network") or {}).get(
        "project_id", workload_project(node, session)
    )


def _cleanup_cloud(network):
    """Keep the DELETING allocation until both provider deletes succeed."""
    from gcl_sdk.cloud.drivers import openstack

    from exordos_core.cloud import links
    from exordos_core.cloud import locking
    from exordos_core.compute.dm import models

    cleaned = set()
    pending = models.Subnet.objects.get_all(
        filters={"network": filters.EQ(network.uuid), "status": filters.EQ("DELETING")}
    )
    for part in pending:
        if not part.connection:
            continue
        local = provider_network(network, part)
        try:
            # A pre-lock inventory miss cannot prove that deletion completed.
            with (
                locking.provider_lock(local.driver_spec["connection"]),
                openstack.network_inventory(),
            ):
                # Another worker may have finished while we waited.
                current = owner(subnet=part.uuid)
                if (
                    current is None
                    or current.status != "DELETING"
                    or current.network != network.uuid
                    or current.connection != part.connection
                    or links.endpoints_for_subnet(part.uuid)
                    or busy(current)
                ):
                    continue
                driver = local.load_driver()
                driver.delete_subnet(current)
                if not any(
                    other.connection == part.connection and other.uuid != part.uuid
                    and (other.status != "DELETING" or other.uuid not in cleaned)
                    for other in parts(network)
                ):
                    driver.delete_network()
                cleaned.add(part.uuid)
        except Exception:
            LOG.exception("Error cleaning up cloud subnet %s", part.uuid)
    return cleaned


def reconcile(network, *, observed=None, idle=frozenset()):
    from exordos_core.compute.dm import models

    cleaned = _cleanup_cloud(network)
    with contracts.atomic_session(network._get_engine()) as session:
        session.execute("SAVEPOINT routed_network")
        lock(network, session)
        current = models.Network.objects.get_one_or_none(
            filters={"uuid": filters.EQ(network.uuid)}, session=session
        )
        try:
            if current is not None:
                _reconcile(current, observed=observed, idle=idle, cleaned=cleaned)
        except Exception:
            session.execute("ROLLBACK TO SAVEPOINT routed_network")
            raise
        finally:
            session.execute("RELEASE SAVEPOINT routed_network")


def _sync_link(network, endpoints):
    from exordos_core.cloud import links

    policy = network.connectivity
    link_id = uuid.uuid5(network.uuid, "connectivity")
    link = links.CloudNetworkLink.objects.get_one_or_none(
        filters={"uuid": filters.EQ(link_id)}
    )
    if not endpoints:
        if link is not None and link.status != "DELETING":
            link.delete()
    elif link is None:
        link = links.CloudNetworkLink(
            uuid=link_id,
            owner_network=network.uuid,
            project_id=network.project_id,
            name=network.name,
            endpoints=endpoints,
            transport={
                "driver": "openvpn",
                "protocol": policy.get("protocol", "tcp"),
                "port": policy.get("port", 443),
            },
            mtu=policy.get("mtu", 1380),
        )
        link.insert()
    elif link.status != "DELETING" and {e["subnet"] for e in link.endpoints} != {
        e["subnet"] for e in endpoints
    }:
        link.endpoints = endpoints
        link.update()
    return link


def _observe(subnet, status, error=""):
    if (subnet.status, subnet.error) != (status, error):
        subnet.status, subnet.error = status, error
        orm.SQLStorableMixin.update(subnet)


def _retire(subnet, cleaned):
    from exordos_core.cloud import links
    from exordos_core.compute.dm import models

    if links.endpoints_for_subnet(subnet.uuid):
        return
    session = models.Network._get_engine()._get_session_from_storage()
    session.execute("SAVEPOINT routed_segment")
    try:
        if subnet.connection and subnet.uuid not in cleaned:
            _observe(subnet, "DELETING", "Subnet cleanup failed; retrying")
            return
        subnet.delete(_retire_routed=True)
    except Exception:
        session.execute("ROLLBACK TO SAVEPOINT routed_segment")
        LOG.exception("Error retiring subnet %s", subnet.uuid)
        _observe(owner(subnet=subnet.uuid), "DELETING", "Subnet cleanup failed; retrying")
    finally:
        session.execute("RELEASE SAVEPOINT routed_segment")


def _gateway_ready(subnet, link):
    from gcl_sdk.agents.universal.dm import models as ua

    from exordos_core.cloud import links

    if link.status != "ACTIVE" or link.recovery:
        return False
    endpoint = next(
        (e for e in links.endpoints_for_subnet(subnet.uuid) if e.link == link.uuid),
        None,
    )
    if endpoint is None:
        return False
    query = {"uuid": filters.EQ(endpoint.uuid), "kind": filters.EQ(links.KIND)}
    target = ua.TargetResource.objects.get_one_or_none(filters=query)
    actual = ua.Resource.objects.get_one_or_none(filters=query)
    state = link.state.get(str(endpoint.uuid), {})
    generation = state.get("server_id") if endpoint.connection else state.get(
        "machine_id", str(endpoint.uuid)
    )
    return bool(
        generation
        and target
        and target.value.get("generation") == generation
        and actual
        and target.hash == actual.hash
        and actual.value.get("status") == "ACTIVE"
    )


def _reconcile(network, *, observed, idle, cleaned=frozenset()):
    current = parts(network)
    deleting = network.driver_state.get("deleting", False)
    active = [s for s in current if s.status != "DELETING" and not deleting]
    endpoints, _ = _plan(network, active)
    link = _sync_link(network, endpoints)
    for subnet in current:
        if deleting or subnet.status == "DELETING":
            _retire(subnet, cleaned)
            continue
        if endpoints and not _gateway_ready(subnet, link):
            _observe(subnet, "IN_PROGRESS")
            continue
        key = provider_id(network.uuid, subnet.connection)
        if key in idle:
            ready = subnet.status == "ACTIVE"
        elif observed is not None and key in observed:
            ready = subnet.uuid in observed[key]
        else:
            # No complete inventory for this network (e.g. provider backoff).
            continue
        _observe(subnet, "ACTIVE" if ready else "IN_PROGRESS")
    if deleting and not parts(network) and link is None:
        network.delete()


def reconcile_all(networks=None, *, observed=None, idle=frozenset()):
    from exordos_core.compute.dm import models

    if networks is None:
        networks = models.Network.objects.get_all()
        connected = {s.network for s in models.Subnet.objects.get_all(
            filters={"connection": filters.IsNot(None)}
        )}
    else:
        connected = {getattr(item, "root_uuid", None) for item in networks}
    for network in networks:
        if getattr(network, "root_uuid", None):
            continue
        if network.uuid in connected or network.driver_state.get("deleting"):
            try:
                reconcile(network, observed=observed, idle=idle)
            except Exception:
                LOG.exception("Error reconciling logical network %s", network.uuid)
                for part in parts(network):
                    if part.status not in {"ACTIVE", "DELETING"}:
                        _observe(part, "ERROR", "Network connectivity reconciliation failed")


def expand_security_rules(port, rules):
    """Resolve logical-network group members to routable source addresses."""
    from exordos_core.compute.dm import models
    from exordos_core.user_api.network.dm import models as catalog

    rules = list(rules)
    groups = {r["remote_group_id"] for r in rules if r.get("remote_group_id")}
    segment = (
        owner(subnet=getattr(port.subnet, "uuid", port.subnet)) if groups else None
    )
    if segment is None:
        return rules
    root = models.Network.objects.get_one(filters={"uuid": filters.EQ(segment.network)})
    members = parts(root)
    if not any(item.connection for item in members):
        return rules
    subnets = {p.uuid for p in members}
    memberships = catalog.PortSecurityGroup.objects.get_all(
        filters={"security_group": filters.In(groups)}
    )
    ports = {
        p.uuid: p
        for p in models.Port.objects.get_all(
            filters={"uuid": filters.In(m.port for m in memberships)}
        )
    }
    addresses = {str(group): set() for group in groups}
    for member in memberships:
        peer = ports.get(member.port)
        if peer is not None and peer.subnet in subnets and peer.ipv4 is not None:
            addresses[str(member.security_group)].add(str(peer.ipv4) + "/32")
    result = []
    for rule in rules:
        group = rule.get("remote_group_id")
        if group:
            for address in sorted(addresses[str(group)]):
                result.append(
                    {
                        **{k: v for k, v in rule.items() if k != "remote_group_id"},
                        "remote_ip": address,
                    }
                )
        else:
            result.append(rule)
    return result
