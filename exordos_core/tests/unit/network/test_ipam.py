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

import logging
import types
import uuid as sys_uuid

import netaddr
import pytest

from exordos_core.network import ipam as net_ipam


class _Subnet:
    """The fields the allocator reads off a subnet."""

    def __init__(
        self,
        cidr="10.101.0.0/24",
        ip_range=None,
        routers=(),
        next_server=None,
    ):
        self.uuid = sys_uuid.uuid4()
        self.cidr = netaddr.IPNetwork(cidr)
        self.ip_range = ip_range
        self.ip_discovery_range = None
        self.routers = list(routers)
        self.next_server = next_server

    @property
    def ip_range_pair(self):
        if self.ip_range is None:
            return None
        first, last = self.ip_range.split("-")
        return netaddr.IPAddress(first), netaddr.IPAddress(last)

    def __hash__(self):
        return hash(self.uuid)


def _allocate(subnet, count):
    ipam = net_ipam.Ipam({subnet: []})
    return [str(ipam.allocate_ip(subnet)) for _ in range(count)]


def test_a_subnet_without_a_range_skips_its_network_address():
    """The first guest of a fresh subnet used to be handed 10.101.0.0."""
    assert _allocate(_Subnet(), 2) == ["10.101.0.1", "10.101.0.2"]


def test_the_gateway_is_never_handed_to_a_guest():
    subnet = _Subnet(routers=[{"to": "0.0.0.0/0", "via": "10.101.0.1"}])
    assert _allocate(subnet, 2) == ["10.101.0.2", "10.101.0.3"]


def test_the_netboot_server_is_never_handed_to_a_guest():
    subnet = _Subnet(next_server="10.101.0.2")
    assert _allocate(subnet, 3) == ["10.101.0.1", "10.101.0.3", "10.101.0.4"]


def test_the_broadcast_address_is_not_in_the_pool():
    subnet = _Subnet(cidr="10.101.0.0/30")
    assert _allocate(subnet, 2) == ["10.101.0.1", "10.101.0.2"]


def test_an_explicit_range_still_wins():
    subnet = _Subnet(ip_range="10.101.0.20-10.101.0.21")
    assert _allocate(subnet, 2) == ["10.101.0.20", "10.101.0.21"]


def test_a_gateway_outside_the_subnet_reserves_nothing():
    subnet = _Subnet(routers=[{"to": "0.0.0.0/0", "via": "10.200.0.1"}])
    assert _allocate(subnet, 1) == ["10.101.0.1"]


def test_an_address_the_ledger_holds_is_not_handed_out():
    """The ledger and the port allocator share one pool; a node's leg used
    to be given an address somebody had reserved in the catalog."""
    subnet = _Subnet()
    ipam = net_ipam.Ipam(
        {subnet: []}, {str(subnet.uuid): [netaddr.IPAddress("10.101.0.1")]}
    )
    assert str(ipam.allocate_ip(subnet)) == "10.101.0.2"


def test_a_hold_outside_the_pool_is_not_the_allocators_business():
    """Floating addresses are held out of a range nodes are never given."""
    subnet = _Subnet(ip_range="10.101.0.10-10.101.0.20")
    ipam = net_ipam.Ipam(
        {subnet: []}, {str(subnet.uuid): [netaddr.IPAddress("10.101.0.200")]}
    )
    assert str(ipam.allocate_ip(subnet)) == "10.101.0.10"
    assert not ipam._reported_out_of_pool


def test_static_addresses_outside_the_range_do_not_warn(caplog):
    subnet = _Subnet(
        ip_range="10.101.0.20-10.101.0.21",
        routers=[{"to": "0.0.0.0/0", "via": "10.101.0.1"}],
    )
    port = types.SimpleNamespace(ipv4=netaddr.IPAddress("10.101.0.2"))
    with caplog.at_level(logging.WARNING, logger=net_ipam.__name__):
        for _ in range(2):
            ipam = net_ipam.Ipam({subnet: [port]})
            assert str(ipam.allocate_ip(subnet)) == "10.101.0.20"
    assert not caplog.records


@pytest.mark.parametrize("held,attached", [(False, False), (True, False), (True, True)])
def test_infrastructure_addresses_are_reserved_once(held, attached, caplog):
    address = netaddr.IPAddress("10.101.0.2")
    subnet = _Subnet(
        routers=[{"to": "0.0.0.0/0", "via": str(address)}],
        next_server=str(address),
    )
    ports = [types.SimpleNamespace(ipv4=address)] if attached else []
    reservations = {str(subnet.uuid): [address]} if held else {}
    with caplog.at_level(logging.WARNING, logger=net_ipam.__name__):
        ipam = net_ipam.Ipam({subnet: ports}, reservations)
        assert str(ipam.allocate_ip(subnet)) == "10.101.0.1"
        assert str(ipam.allocate_ip(subnet)) == "10.101.0.3"
    assert not caplog.records


def test_a_port_outside_the_subnet_warns_with_an_ip_address(caplog):
    subnet = _Subnet(ip_range="10.101.0.20-10.101.0.21")
    port = types.SimpleNamespace(ipv4=netaddr.IPAddress("10.200.0.2"))
    with caplog.at_level(logging.WARNING, logger=net_ipam.__name__):
        ipam = net_ipam.Ipam({subnet: [port]})
    assert str(ipam.allocate_ip(subnet)) == "10.101.0.20"
    assert [r.getMessage() for r in caplog.records] == [
        "IP 10.200.0.2 is not in the pool"
    ]


def test_an_infrastructure_port_in_discovery_range_stays_reserved(caplog):
    address = netaddr.IPAddress("10.101.0.2")
    subnet = _Subnet(next_server=str(address))
    subnet.ip_discovery_range = netaddr.IPRange("10.101.0.1", "10.101.0.10")
    with caplog.at_level(logging.WARNING, logger=net_ipam.__name__):
        ipam = net_ipam.Ipam({subnet: [types.SimpleNamespace(ipv4=address)]})
        assert str(ipam.allocate_ip(subnet)) == "10.101.0.1"
        assert str(ipam.allocate_ip(subnet)) == "10.101.0.3"
    assert not caplog.records


def test_duplicate_port_addresses_still_warn(caplog):
    subnet = _Subnet()
    port = types.SimpleNamespace(ipv4=netaddr.IPAddress("10.101.0.2"))
    with caplog.at_level(logging.WARNING, logger=net_ipam.__name__):
        ipam = net_ipam.Ipam({subnet: [port, port]})
    assert str(ipam.allocate_ip(subnet)) == "10.101.0.1"
    assert str(ipam.allocate_ip(subnet)) == "10.101.0.3"
    assert [r.getMessage() for r in caplog.records] == [
        "IP 10.101.0.2 is not in the pool"
    ]


def test_deallocating_an_unallocated_address_logs_an_ip_address(caplog):
    subnet = _Subnet()
    ipam = net_ipam.Ipam({subnet: []})
    with caplog.at_level(logging.WARNING, logger=net_ipam.__name__):
        ipam.deallocate_ip(subnet, netaddr.IPAddress("10.101.0.2"))
    assert [r.getMessage() for r in caplog.records] == [
        "IP 10.101.0.2 is not allocated"
    ]


def test_port_iterator_and_discovery_hold():
    subnet = _Subnet()
    first, second = subnet.cidr[1:3]
    subnet.ip_discovery_range = netaddr.IPRange(second, subnet.cidr[10])
    ports = (types.SimpleNamespace(ipv4=a) for a in (first, second))
    allocator = net_ipam.Ipam({subnet: ports}, {str(subnet.uuid): [second]})
    assert allocator.allocate_ip(subnet) == subnet.cidr[3]


def test_requested_gateway_is_rejected():
    subnet = _Subnet(routers=[{"via": "10.101.0.1"}])
    allocator = net_ipam.Ipam({subnet: []})
    with pytest.raises(net_ipam.IpamIpNotFound):
        allocator.allocate_ip(subnet, subnet.cidr[1])


def test_requested_ledger_hold_is_rejected_even_after_deallocation():
    subnet = _Subnet()
    held = subnet.cidr[1]
    allocator = net_ipam.Ipam({subnet: []}, {str(subnet.uuid): iter([held])})
    allocator.deallocate_ip(subnet, held)
    with pytest.raises(net_ipam.IpamIpNotFound):
        allocator.allocate_ip(subnet, held)
    assert allocator.allocate_ip(subnet) == subnet.cidr[2]
