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


import contextvars
import hashlib
import ipaddress
import logging
import re
import sys
import typing as tp
import urllib.parse as urlparse
import uuid as sys_uuid

from gcl_sdk.infra.dm import models as infra_models
from oslo_config import cfg
from restalchemy.dm import filters as dm_filters

from exordos_core.compute.dm import models
from exordos_core.network import exceptions
from exordos_core.repo.dm import models as repo_models

LOG = logging.getLogger(__name__)
_COMPARISON_READS = contextvars.ContextVar("evpn_comparison_reads", default=None)
_RECONCILE_READS = contextvars.ContextVar("evpn_reconcile_reads", default=None)


def _cached_read(cache, key, read):
    if cache is None:
        return read()
    if key not in cache:
        cache[key] = read()
    return cache[key]


def _comparison_read(key, read):
    return _cached_read(_COMPARISON_READS.get(), key, read)


# uuid5 namespace for the per-(host, function) slices: the same function on
# the same host always compiles to the same resource, on any core.
NF_SLICE_NS = sys_uuid.UUID("6e66736c-0000-0000-0000-000000000001")
# What the agent reports for a resource it has applied, and the only status
# this driver may copy onto a target row without further thought.
ACTIVE_STATUS = "ACTIVE"
CONF = cfg.CONF

SUBNET_KIND = "evpn_subnet"
# VXLAN encapsulation cost per nesting level (design decision 11)
VXLAN_OVERHEAD = 50
# What the stock `dhcp` function hands guests as their boot filename: the
# host-local proxy, so a VM installs over the overlay without a flat NIC.
DEFAULT_NETBOOT_URL = "http://169.254.169.254/boot/boot.ipxe"

evpn_opts = [
    cfg.IntOpt(
        "vni_range_start",
        default=10000,
        help="First VNI available for automatic allocation",
    ),
    cfg.IntOpt(
        "vni_range_end",
        default=19999,
        help="Last VNI available for automatic allocation",
    ),
    cfg.IntOpt("as_number", default=65001, help="AS number of the EVPN fabric"),
    cfg.ListOpt(
        "rr_addresses",
        default=[],
        help="Route reflector addresses the hypervisors peer with",
    ),
    cfg.IntOpt(
        "underlay_mtu",
        default=1500,
        help="Underlay MTU; overlay networks default to this minus 50",
    ),
    cfg.StrOpt(
        "rr_agent",
        default="",
        help=(
            "Agent uuid of the route reflector node. When set, the "
            "driver maintains a bgp_rr target resource for it; empty "
            "means the RR is managed outside this installation"
        ),
    ),
    cfg.ListOpt(
        "rr_peer_prefixes",
        default=[],
        help=("Underlay prefixes the RR accepts passive (dynamic) neighbors from"),
    ),
    cfg.StrOpt(
        "dns_zone_suffix",
        default="internal",
        help="Suffix for the host-local DNS internal zone (<name>.<suffix>)",
    ),
    cfg.ListOpt(
        "dns_forwarders",
        default=[],
        help="Upstream resolvers the host-local DNS responder forwards to",
    ),
    cfg.ListOpt(
        "flat_prefixes",
        default=[],
        help="Operator-selected flat IPv4 subnets reachable from private networks",
    ),
    cfg.ListOpt(
        "protected_prefixes",
        default=[],
        help=(
            "Underlay and management IPv4 prefixes blocked before flat grants; "
            "include remote infrastructure networks as well as local ones"
        ),
    ),
    cfg.ListOpt(
        "service_addresses",
        default=[],
        help=(
            "This installation's own services an overlay guest may reach "
            "directly, as ADDRESS:PORT (an element repository, a mirror). "
            "The fabric guard blocks by address class, which cannot tell an "
            "installation's insides from a service it means to offer; "
            "naming one here says which it is. Name the port: a host "
            "answers on every address it holds, so a bare ADDRESS opens "
            "everything else bound to 0.0.0.0 on that machine — sshd first "
            "among them — and giving the service an address of its own does "
            "not change that. A bare address is accepted for the case where "
            "the whole of it is the service"
        ),
    ),
    cfg.ListOpt(
        "image_origins",
        default=[],
        help=(
            "Extra SCHEME://HOST[:PORT] an overlay guest may fetch its disk "
            "image from through its hypervisor's proxy. The installation's "
            "own artifact and boot endpoints are granted already; this is "
            "for images served from somewhere else on the management "
            "network. It is an operator's list on purpose -- what a node "
            "names as its image is its owner's to write, and a grant made "
            "from that string would let a tenant have the hypervisor fetch "
            "any internal address on their behalf"
        ),
    ),
    cfg.ListOpt(
        "proxy_apis",
        default=[],
        help=(
            "Upstreams a guest may reach through the metadata proxy that "
            "authenticate their own callers (PREFIX=UPSTREAM). Unlike "
            "the netboot grants these are relayed whole — every method, no "
            "per-caller gate — because what is behind them checks "
            "credentials itself. The ecosystem endpoint a child realm calls "
            "is the case this exists for; the egress guard drops the direct "
            "route to it, and this is the door that replaces it"
        ),
    ),
]
try:
    CONF.register_opts(evpn_opts, "evpn")
except cfg.DuplicateOptError:  # pragma: no cover
    pass

# The boot API's settings: an overlay guest must reach what that API tells it
# to fetch. They are CLI options of that service, so re-register them here to
# read the same `[boot_api]` section.
boot_api_opts = [
    cfg.StrOpt("proxy_endpoint", default="", help="Encrypted metadata proxy endpoint"),
    cfg.StrOpt("gc_boot_api", default="", help="Boot API endpoint machines use"),
    cfg.StrOpt("kernel", default="", help="Endpoint for the netboot kernel"),
    cfg.StrOpt(
        "gc_host",
        default="core.local.genesis-core.tech",
        help="Name machines know this installation by",
    ),
]
for _boot_opt in boot_api_opts:
    try:
        CONF.register_opt(_boot_opt, "boot_api")
    except cfg.DuplicateOptError:  # pragma: no cover
        pass

# Orchestration and status APIs, re-registered for the same reason.
for _api, _port in (("orch_api", 11011), ("status_api", 11012)):
    try:
        CONF.register_opts(
            [cfg.IntOpt("bind_port", default=_port, help="API port")], _api
        )
    except cfg.DuplicateOptError:  # pragma: no cover
        pass


def _platform_ports() -> tp.Dict[str, str]:
    """Map each platform port to its upstream, for the hypervisor's proxy.

    An overlay guest has no route to the core: the netboot ROM needs the boot
    API and its agent needs orchestration and status. All live on the core
    named by `gc_boot_api`; the ports come from each service's settings.
    """
    boot_api = CONF.boot_api.proxy_endpoint or CONF.boot_api.gc_boot_api
    if not boot_api:
        return {}
    parsed = urlparse.urlparse(boot_api)
    if not parsed.hostname:
        return {}
    guest_port = urlparse.urlparse(CONF.boot_api.gc_boot_api).port or 11013
    ports = {str(guest_port): boot_api.rstrip("/")}
    for api in ("orch_api", "status_api"):
        port = CONF[api].bind_port
        ports[str(port)] = "http://%s:%d" % (parsed.hostname, port)
    return ports


def _proxy_service_rows(network_uuid) -> tp.List[tp.Any]:
    """The network's ProxyServices, sorted so the target hash is stable."""
    from exordos_core.user_api.network.dm import models as net_api_models

    if network_uuid is None:
        return []
    try:
        return _comparison_read(
            ("proxy-services", str(network_uuid)),
            lambda: sorted(
                net_api_models.ProxyService.objects.get_all(
                    filters={"network": dm_filters.EQ(network_uuid)}
                ),
                key=lambda row: int(row.port),
            ),
        )
    except Exception:
        # A failed read is not "no doors"; don't close them all on an error.
        LOG.exception("Cannot read the proxy doors of network %s", network_uuid)
        return []


def _proxy_services(network_uuid) -> tp.Dict[str, str]:
    """Port -> upstream of this network's doors, like `_platform_ports`.

    A door whose destination has no address yet is skipped until it has one.
    """
    services = {}
    for row in sys.modules[__package__]._proxy_service_rows(network_uuid):
        upstream = row.upstream()
        if upstream:
            services[str(row.port)] = upstream
    return services


def _proxy_service_ports(network_uuid) -> tp.List[int]:
    """Ports the doors intercept, including doors with no upstream yet.

    An intercepted port with nothing behind it refuses the connection, which
    beats letting the packet out to be dropped by the egress guard.
    """
    return sorted(
        {
            int(row.port)
            for row in sys.modules[__package__]._proxy_service_rows(network_uuid)
        }
    )


def _proxy_service_domains(network_uuid) -> tp.List[str]:
    """The names those doors are known by, if they are known by any."""
    return sorted(
        {
            str(row.domain).strip()
            for row in sys.modules[__package__]._proxy_service_rows(network_uuid)
            if row.domain and str(row.domain).strip()
        }
    )


def unreachable_origin(url: str) -> tp.Optional[str]:
    """``scheme://host[:port]`` of a URL an overlay guest cannot reach.

    That is a non-global IP literal: the fabric guard drops those, so the
    proxy must bridge them. Public origins are fetched directly, and host
    names are left to the guest's resolver.
    """
    parsed = urlparse.urlparse(url or "")
    if not parsed.scheme or not parsed.hostname:
        return None
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return None
    if address.is_global:
        return None
    return "%s://%s" % (parsed.scheme, parsed.netloc)


#: One LDH label: what a guest's name may be in the internal zone.
_DNS_LABEL = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _published_addresses() -> tp.Optional[tp.List[str]]:
    """Addresses an overlay guest may reach despite the fabric guard.

    The reserved floating addresses of floating pools plus `[evpn]
    service_addresses`. The guard blocks by address class, and a floating
    address may be private yet published. ``None`` when the ledger cannot
    be read: an unknown must not close every door.
    """
    from exordos_core.user_api.network.dm import models as net_api_models

    try:
        rows = net_api_models.Address.objects.get_all(
            filters={
                "kind": dm_filters.EQ("floating"),
            }
        )
        # Only a pool's: a ledger row alone does not make an address the
        # installation's to publish.
        pools = set()
        if rows:
            pools = {
                str(subnet.uuid)
                for subnet in models.Subnet.objects.get_all(
                    filters={"uuid": dm_filters.In([str(row.subnet) for row in rows])}
                )
                if net_api_models.is_floating_pool(subnet)
            }
    except Exception:
        LOG.exception("Cannot read the published addresses of this installation")
        return None
    published = {
        str(row.address) for row in rows if row.address and str(row.subnet) in pools
    }
    for entry in CONF.evpn.service_addresses:
        # Validate here: every hypervisor would drop a typo silently.
        value = str(entry).strip()
        address, _, port = value.rpartition(":")
        if not address:
            address, port = value, ""
        try:
            ipaddress.ip_network(address, strict=False)
        except ValueError:
            LOG.warning("Ignoring an unparseable [evpn] service_address: %r", entry)
            continue
        if port and not (port.isdigit() and 0 < int(port) < 65536):
            LOG.warning("Ignoring [evpn] service_address with a bad port: %r", entry)
            continue
        if not port:
            LOG.warning(
                "[evpn] service_address %r names no port: everything bound to "
                "0.0.0.0 on that host becomes reachable from every overlay",
                entry,
            )
        published.add(value)
    return sorted(published)


#: Origins already refused, so the warning is logged once, not every pass.
_refused_image_origins: tp.Set[str] = set()


def _granted_image_origins() -> tp.Set[str]:
    """Origins the proxy may fetch disk images from.

    The installation's own artifact and boot endpoints plus `[evpn]
    image_origins`. Never derived from a node's `image`: the node owner
    writes it, and trusting it would let a tenant make the hypervisor fetch
    any management address (a privilege `ProxyService` gates behind
    `network.proxy_service.custom_destination`).
    """
    origins = set()
    for url in (
        CONF.boot_api.kernel,
        CONF.boot_api.gc_boot_api,
    ) + tuple(CONF.evpn.image_origins):
        parsed = urlparse.urlparse(str(url or "").strip())
        if parsed.scheme and parsed.netloc:
            origins.add("%s://%s" % (parsed.scheme, parsed.netloc))
    return origins


def _image_origins(subnet) -> tp.List[str]:
    """Image origins of this subnet's nodes that the proxy must bridge.

    Only origins in `_granted_image_origins` are kept; others are logged once.
    """
    from exordos_core.compute.dm import models as compute_models

    granted = sys.modules[__package__]._granted_image_origins()
    origins = set()
    try:
        ports = compute_models.Port.objects.get_all(
            filters={"subnet": dm_filters.EQ(subnet.uuid)}
        )
        node_ids = {port.node for port in ports if port.node is not None}
        nodes = (
            compute_models.Node.objects.get_all(
                filters={"uuid": dm_filters.In([str(uuid) for uuid in node_ids])}
            )
            if node_ids
            else []
        )
        resolved_images = {}
        for node in nodes:
            disk_spec = getattr(node, "disk_spec", None)
            image = getattr(disk_spec, "image", None)
            if isinstance(disk_spec, infra_models.DisksSpec) and disk_spec.disks:
                image = disk_spec.disks[0].get("image")
            if image not in resolved_images:
                try:
                    resolved_images[image] = repo_models.resolve_image_uri(image)
                except ValueError:
                    LOG.debug("Cannot resolve image %r for proxy origins", image)
                    resolved_images[image] = None
            origin = unreachable_origin(resolved_images[image])
            if not origin:
                continue
            if origin not in granted:
                if origin not in _refused_image_origins:
                    _refused_image_origins.add(origin)
                    LOG.warning(
                        "Node %s boots from %s, which is not an origin this "
                        "installation publishes; its guests will not be able "
                        "to fetch it. Add it to [evpn] image_origins if it is "
                        "meant to be reachable",
                        getattr(node, "uuid", None),
                        origin,
                    )
                continue
            origins.add(origin)
    except Exception:
        # Transient: the next successful pass restores the grant.
        LOG.exception("Cannot read the images of the guests of subnet %s", subnet.uuid)
        return []
    return sorted(origins)


def _origin_prefix(origin: str) -> str:
    """Proxy path for this origin, stable across hosts and restarts."""
    digest = hashlib.blake2b(origin.encode(), digest_size=4).hexdigest()
    return "/images-%s" % digest


def _default_proxy_forwards(subnet=None) -> tp.List[str]:
    """Proxy grants (PREFIX=UPSTREAM) an overlay guest needs to netboot.

    Derived from the boot API's kernel and endpoint plus the subnet's image
    origins. The boot API goes last on ``/``: it matches everything, so
    specific prefixes go first.
    """
    forwards = []
    kernel = CONF.boot_api.kernel or ""
    if "/" in kernel.rstrip("/"):
        base, _, _ = kernel.rstrip("/").rpartition("/")
        prefix = urlparse.urlparse(base).path or "/artifacts"
        forwards.append("%s=%s" % (prefix, base))
    if subnet is not None:
        for origin in _image_origins(subnet):
            forwards.append("%s=%s" % (_origin_prefix(origin), origin))
    endpoint = CONF.boot_api.proxy_endpoint or CONF.boot_api.gc_boot_api
    if endpoint:
        forwards.append("/=%s" % endpoint)
    return forwards


class InvalidEvpnDriverSpec(exceptions.CGNetException):
    __template__ = "Invalid ovs_evpn network driver spec: {spec}"
    spec: dict


class EvpnVniExhausted(exceptions.CGNetException):
    __template__ = "No free VNI left in range {start}..{end}"
    start: int
    end: int


def effective_underlay_mtu(session=None) -> int:
    """Minimum underlay MTU reported by active EVPN hosts, or config default."""
    from gcl_sdk.agents.universal.dm import models as ua_models

    mtus = []
    try:
        hosts = ua_models.Resource.objects.get_all(
            filters={
                "kind": dm_filters.EQ("evpn_host"),
                "status": dm_filters.EQ(ACTIVE_STATUS),
            },
            session=session,
        )
    except Exception:
        hosts = []
    for host in hosts:
        value = host.value if isinstance(host.value, dict) else {}
        mtu = value.get("underlay_mtu")
        if isinstance(mtu, int) and not isinstance(mtu, bool) and mtu > VXLAN_OVERHEAD:
            mtus.append(mtu)
    return min(mtus) if mtus else CONF.evpn.underlay_mtu
