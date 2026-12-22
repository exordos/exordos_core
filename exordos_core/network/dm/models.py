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

from restalchemy.dm import relationships

from exordos_core.common.dm import models as cm
from exordos_core.compute.dm import models


class Subnet(models.Subnet, cm.CastToBaseMixin):
    __cast_fields__ = ("network",)

    network = relationships.relationship(models.Network, prefetch=True)

    @classmethod
    def restore_row(cls, row, pour=None):
        subnet = super().restore_row(row, pour)
        # SQL JSON fields can arrive decoded or as JSON text. A stored
        # null selects automatic DHCP options even on the legacy schema.
        for key in ("routers", "dns_servers"):
            if key in row and row[key] in (None, "null"):
                setattr(subnet, key, None)
        return subnet

    def cast_to_base(self) -> models.Subnet:
        subnet = super().cast_to_base()
        # The legacy list defaults would turn automatic options into
        # explicit opt-outs during the simple-view round trip.
        if self.routers is None:
            subnet.routers = None
        if self.dns_servers is None:
            subnet.dns_servers = None
        return subnet


class Port(models.Port, cm.CastToBaseMixin):
    __cast_fields__ = ("node", "machine", "subnet")

    subnet = relationships.relationship(Subnet, prefetch=True)
    node = relationships.relationship(models.Node, prefetch=True)
    machine = relationships.relationship(models.Machine, prefetch=True)


class HWNodeWithoutPorts(models.HWNodeWithoutPorts):
    node = relationships.relationship(models.Node, prefetch=True)
    machine = relationships.relationship(models.Machine, prefetch=True)
    iface = relationships.relationship(models.Interface, prefetch=True)
