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
import uuid

import netaddr
import pytest

from exordos_core.compute.dm import models
from exordos_core.network import ipam
from exordos_core.network.dm import models as network_models


def _subnet(cidr="10.101.0.0/24", **kwargs):
    return models.Subnet(
        network=uuid.uuid4(),
        project_id=uuid.uuid4(),
        cidr=netaddr.IPNetwork(cidr),
        routers=[],
        **kwargs,
    )


@pytest.mark.parametrize("prefix, usable", [(30, [1, 2]), (31, [0, 1]), (32, [0])])
def test_implicit_pool_contains_only_hosts(prefix, usable):
    subnet = _subnet(f"10.101.0.0/{prefix}")
    pool = ipam.Ipam({subnet: []})
    for index in usable:
        assert pool.allocate_ip(subnet) == subnet.cidr[index]
    with pytest.raises(ipam.IpamNoIPsAvailable):
        pool.allocate_ip(subnet)


@pytest.mark.parametrize("source", ["router", "next_server", "ledger", "all"])
def test_reservations_survive_requested_allocation_and_release(source, caplog):
    subnet = _subnet()
    held = subnet.cidr[1]
    if source in ("router", "all"):
        subnet.routers = [{"to": netaddr.IPNetwork("0.0.0.0/0"), "via": held}]
    if source in ("next_server", "all"):
        subnet.next_server = str(held)
    ledger = {str(subnet.uuid): iter([held])} if source in ("ledger", "all") else {}
    ports = [types.SimpleNamespace(ipv4=held)] if source == "all" else []
    pool = ipam.Ipam({subnet: ports}, ledger)
    pool.deallocate_ip(subnet, held)
    with pytest.raises(ipam.IpamIpNotFound):
        pool.allocate_ip(subnet, held)
    assert pool.allocate_ip(subnet) == subnet.cidr[2]
    assert not caplog.records


def test_port_iterator_and_discovery_hold():
    subnet = _subnet()
    first, second = subnet.cidr[1:3]
    subnet.ip_discovery_range = netaddr.IPRange(second, subnet.cidr[10])
    ports = (types.SimpleNamespace(ipv4=a) for a in (first, second))
    pool = ipam.Ipam({subnet: ports}, {str(subnet.uuid): [subnet.cidr[11]]})
    assert pool.allocate_ip(subnet) == subnet.cidr[12]


def test_static_port_and_reservations_outside_explicit_range(caplog):
    subnet = _subnet(ip_range=netaddr.IPRange("10.101.0.20", "10.101.0.21"))
    subnet.routers = [{"to": netaddr.IPNetwork("0.0.0.0/0"), "via": subnet.cidr[1]}]
    port = types.SimpleNamespace(ipv4=subnet.cidr[2])
    pool = ipam.Ipam({subnet: [port]}, {str(subnet.uuid): [subnet.cidr[200]]})
    with pytest.raises(ipam.IpamIpNotFound):
        pool.allocate_ip(subnet, subnet.cidr[19])
    assert pool.allocate_ip(subnet) == subnet.cidr[20]
    assert pool.allocate_ip(subnet) == subnet.cidr[21]
    assert not caplog.records


def test_invalid_and_duplicate_port_addresses_still_warn(caplog):
    subnet = _subnet()
    port = types.SimpleNamespace(ipv4=subnet.cidr[2])
    outside = types.SimpleNamespace(ipv4=netaddr.IPAddress("10.200.0.2"))
    pool = ipam.Ipam({subnet: [port, port, outside]})
    assert pool.allocate_ip(subnet) == subnet.cidr[1]
    assert pool.allocate_ip(subnet) == subnet.cidr[3]
    assert [r.getMessage() for r in caplog.records] == [
        "IP 10.101.0.2 is not in the pool",
        "IP 10.200.0.2 is not in the pool",
    ]


def test_releasing_free_endpoints_does_not_duplicate_addresses():
    subnet = _subnet("10.101.0.0/29")
    pool = ipam.Ipam({subnet: []})
    pool.allocate_ip(subnet, subnet.cidr[3])
    for index in (1, 2, 4, 6):
        pool.deallocate_ip(subnet, subnet.cidr[index])
    pool.deallocate_ip(subnet, subnet.cidr[3])
    pool.deallocate_ip(subnet, subnet.cidr[3])
    assert [pool.allocate_ip(subnet) for _ in range(6)] == list(subnet.cidr[1:7])
    with pytest.raises(ipam.IpamNoIPsAvailable):
        pool.allocate_ip(subnet)


@pytest.mark.parametrize("index", [0, 1, 2, 4, 7])
def test_requested_address_must_be_free(index):
    subnet = _subnet("10.101.0.0/29")
    subnet.ip_discovery_range = netaddr.IPRange(subnet.cidr[2], subnet.cidr[4])
    pool = ipam.Ipam({subnet: [types.SimpleNamespace(ipv4=subnet.cidr[1])]})
    with pytest.raises(ipam.IpamIpNotFound):
        pool.allocate_ip(subnet, subnet.cidr[index])
    assert pool.allocate_ip(subnet) == subnet.cidr[5]


def test_empty_pool_distinguishes_requested_and_automatic_allocation():
    subnet = _subnet("10.101.0.1/32", next_server="10.101.0.1")
    pool = ipam.Ipam({subnet: []})
    with pytest.raises(ipam.IpamIpNotFound):
        pool.allocate_ip(subnet, subnet.cidr[0])
    with pytest.raises(ipam.IpamNoIPsAvailable):
        pool.allocate_ip(subnet)


def test_flat_without_router_keeps_first_host_available():
    network = models.Network(
        project_id=uuid.uuid4(), driver_spec={"driver": "flat_bridge"}
    )
    subnet = network_models.Subnet(
        project_id=network.project_id,
        network=network,
        cidr=netaddr.IPNetwork("192.0.2.0/24"),
    )
    subnet.routers = None
    pool = ipam.Ipam({subnet: []})
    assert pool.allocate_ip(subnet, subnet.cidr[1]) == subnet.cidr[1]


def test_flat_static_allocation_respects_holds_and_does_not_expand_dynamic_pool():
    network = models.Network(
        project_id=uuid.uuid4(), driver_spec={"driver": "flat_bridge"}
    )
    cidr = netaddr.IPNetwork("192.0.2.0/24")
    subnet = network_models.Subnet(
        project_id=network.project_id,
        network=network,
        cidr=cidr,
        ip_range=netaddr.IPRange(cidr[20], cidr[20]),
        ip_discovery_range=netaddr.IPRange(cidr[30], cidr[40]),
        routers=[{"to": netaddr.IPNetwork("0.0.0.0/0"), "via": cidr[1]}],
    )
    pool = ipam.Ipam(
        {subnet: [types.SimpleNamespace(ipv4=cidr[2])]}, {str(subnet.uuid): [cidr[3]]}
    )
    assert pool.allocate_ip(subnet) == cidr[20]
    assert pool.allocate_ip(subnet, cidr[10]) == cidr[10]
    blocked = [cidr[i] for i in (0, 1, 2, 3, 10, 30, -1)]
    for addr in [*blocked, netaddr.IPAddress("192.0.3.1")]:
        with pytest.raises(ipam.IpamIpNotFound):
            pool.allocate_ip(subnet, addr)
    pool.deallocate_ip(subnet, cidr[10])
    with pytest.raises(ipam.IpamNoIPsAvailable):
        pool.allocate_ip(subnet)
    assert pool.allocate_ip(subnet, cidr[10]) == cidr[10]


@pytest.mark.parametrize("index", [1, 128, 254])
def test_requested_address_returns_to_automatic_pool_once(index):
    subnet = _subnet()
    pool = ipam.Ipam({subnet: []})
    requested = subnet.cidr[index]
    assert pool.allocate_ip(subnet, requested) == requested
    with pytest.raises(ipam.IpamIpNotFound):
        pool.allocate_ip(subnet, requested)
    pool.deallocate_ip(subnet, requested)
    pool.deallocate_ip(subnet, requested)
    assert [pool.allocate_ip(subnet) for _ in range(254)] == list(subnet.cidr[1:255])
    with pytest.raises(ipam.IpamNoIPsAvailable):
        pool.allocate_ip(subnet)
