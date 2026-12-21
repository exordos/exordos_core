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

"""What may be written into the address ledger."""

from unittest import mock

import netaddr
import pytest

from exordos_core.common import exceptions as ex_exceptions
from exordos_core.user_api.network.dm import address as address_dm


def _subnet(cidr="10.42.0.0/24"):
    return mock.MagicMock(
        cidr=netaddr.IPNetwork(cidr) if cidr else None, ip_range_pair=None
    )


def _check(address, subnet=None):
    """Called unbound on a stand-in: a model built with `__new__` lies about
    every field but the last one assigned."""
    address_dm.Address._validate_address_value(
        mock.MagicMock(address=address), subnet or _subnet()
    )


@pytest.mark.parametrize(
    "value", ["not-an-address", "10.42.0.256", "10.42.0.0/24", "5", ""]
)
def test_a_value_that_is_not_an_address_is_refused(value):
    """The driver reads this ledger every pass so as not to allocate over a
    reservation, and `in subnet.cidr` raises on such a value — one row would
    switch the reservations off for the whole subnet, silently."""
    with pytest.raises(ex_exceptions.ValidateException) as exc:
        _check(value)
    assert "not an IP address" in str(exc.value)


def test_an_address_of_another_subnet_is_refused():
    """Counted against a pool it is not in, and sent to a data plane where
    no link holds it."""
    with pytest.raises(ex_exceptions.ValidateException) as exc:
        _check("10.99.0.5")
    assert "is not in" in str(exc.value)


def test_an_address_of_this_subnet_is_fine():
    _check("10.42.0.5")


def test_no_address_is_the_auto_allocation_path():
    """Omitted means "pick one for me", which is decided after this."""
    _check(None)


def test_a_subnet_with_no_cidr_has_nothing_to_hold_it_to():
    _check("10.42.0.5", subnet=_subnet(cidr=None))


@pytest.mark.parametrize("prefix", [31, 32])
def test_small_prefix_keeps_first_host(prefix):
    subnet = _subnet(f"10.42.0.0/{prefix}")
    subnet.routers = []
    subnet.next_server = None
    assert not address_dm.Address._reserved_addresses(None, subnet)


def test_netboot_server_is_reserved():
    subnet = _subnet()
    subnet.routers = []
    subnet.next_server = "10.42.0.10"
    assert subnet.next_server in address_dm.Address._reserved_addresses(None, subnet)


def test_automatic_allocation_rejects_range_outside_subnet():
    subnet = _subnet()
    subnet.ip_range_pair = (netaddr.IPAddress("10.43.0.1"), netaddr.IPAddress("10.43.0.9"))
    allocator = mock.Mock()
    allocator._used_addresses.return_value = set()
    allocator._reserved_addresses.return_value = set()
    with pytest.raises(ex_exceptions.ValidateException):
        address_dm.Address._allocate_free_address(allocator, subnet)
