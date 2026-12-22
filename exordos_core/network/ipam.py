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

import netaddr
from restalchemy.dm import filters as dm_filters

from exordos_core.network import exceptions as net_exceptions
from exordos_core.network.dm import models as net_models

LOG = logging.getLogger(__name__)


class IpamNoIPsAvailable(net_exceptions.CGNetException):
    __template__ = "No more IPs available for subnet {subnet}"
    subnet: sys_uuid.UUID


class IpamUndefinedSubnet(net_exceptions.CGNetException):
    __template__ = "Undefined subnet {subnet}"
    subnet: sys_uuid.UUID


class IpamIpNotFound(net_exceptions.CGNetException):
    __template__ = "IP {ip} not found"
    ip: netaddr.IPAddress


class IpamIpRangeOverlap(net_exceptions.CGNetException):
    __template__ = "Two ranges {ip_range_a} and {ip_range_b} are overlapped"
    ip_range_a: netaddr.IPRange
    ip_range_b: netaddr.IPRange


def ledger_reservations(
    subnets: tp.Iterable[net_models.Subnet],
) -> tp.Dict[str, tp.List[netaddr.IPAddress]]:
    """Addresses the catalog ledger holds in these subnets, by subnet uuid.

    The ledger and the port allocator hand out addresses from one pool, so
    every allocation has to see both.
    """
    from exordos_core.user_api.network.dm import address as address_dm

    uuids = [subnet.uuid for subnet in subnets]
    if not uuids:
        return {}
    held = collections.defaultdict(list)
    for row in address_dm.Address.objects.get_all(
        filters={
            "subnet": dm_filters.In(uuids),
        }
    ):
        if row.address:
            held[str(row.subnet)].append(netaddr.IPAddress(row.address))
    return held


class Ipam:
    """Track free host addresses and roll back allocations made in this pass."""

    def __init__(
        self,
        subnet_map: tp.Mapping[net_models.Subnet, tp.Iterable[net_models.Port]],
        reserved: tp.Optional[tp.Mapping[str, tp.Iterable[netaddr.IPAddress]]] = None,
    ) -> None:
        self._free = {}
        self._issued = set()
        reserved = reserved or {}
        for subnet, ports in subnet_map.items():
            self._free[subnet] = self.calculate_pool(
                subnet, ports, reserved.get(str(subnet.uuid), ())
            )

    @staticmethod
    def infrastructure_addresses(
        subnet: net_models.Subnet,
    ) -> tp.List[netaddr.IPAddress]:
        """Reserve explicit next hops and literal netboot server addresses."""
        addresses = [
            netaddr.IPAddress(r["via"]) for r in subnet.routers or () if r.get("via")
        ]
        if subnet.next_server:
            try:
                addresses.append(netaddr.IPAddress(subnet.next_server))
            except netaddr.AddrFormatError:
                # A hostname has no fixed address in the subnet configuration.
                pass
        return [ip for ip in addresses if ip in subnet.cidr]

    def calculate_pool(
        self,
        subnet: net_models.Subnet,
        ports: tp.Iterable[net_models.Port],
        reserved: tp.Iterable[netaddr.IPAddress] = (),
    ) -> netaddr.IPSet:
        free = netaddr.IPSet([subnet.cidr])
        if subnet.cidr.size > 2:
            free.remove(subnet.cidr[0])
            free.remove(subnet.cidr[-1])
        if subnet.ip_discovery_range:
            discovery = netaddr.IPSet(subnet.ip_discovery_range)
            if subnet.ip_range and discovery & netaddr.IPSet(subnet.ip_range):
                raise IpamIpRangeOverlap(
                    ip_range_a=subnet.ip_range, ip_range_b=subnet.ip_discovery_range
                )
            free -= discovery

        occupied = set()
        for port in ports:
            ip = port.ipv4
            if ip is None:
                continue
            if ip not in subnet.cidr or ip in occupied:
                LOG.warning("IP %s is not in the pool", ip)
            occupied.add(ip)
        occupied.update(reserved)
        occupied.update(self.infrastructure_addresses(subnet))
        return free - netaddr.IPSet(occupied)

    def allocate_ip(
        self,
        subnet: net_models.Subnet,
        target_ip: tp.Optional[netaddr.IPAddress] = None,
    ) -> netaddr.IPAddress:
        if subnet not in self._free:
            raise IpamUndefinedSubnet(subnet=str(subnet.uuid))

        free = self._free[subnet]
        if target_ip is None:
            candidates = (
                free & netaddr.IPSet(subnet.ip_range) if subnet.ip_range else free
            )
            target_ip = next(iter(candidates), None)
            if target_ip is None:
                raise IpamNoIPsAvailable(subnet=str(subnet.uuid))
        else:
            # Legacy flat installations place static NICs outside ip_range.
            if target_ip not in free or (
                subnet.ip_range
                and target_ip not in subnet.ip_range
                and getattr(subnet.network, "driver_spec", {}).get("driver")
                != "flat_bridge"
            ):
                raise IpamIpNotFound(ip=target_ip)

        free.remove(target_ip)
        self._issued.add((subnet, target_ip))
        return target_ip

    def deallocate_ip(
        self,
        subnet: net_models.Subnet,
        address: netaddr.IPAddress,
    ) -> None:
        if subnet not in self._free:
            raise IpamUndefinedSubnet(subnet=str(subnet.uuid))
        if (subnet, address) in self._issued:
            self._issued.remove((subnet, address))
            self._free[subnet].add(address)
