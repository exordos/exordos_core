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

import enum
import ipaddress

from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.storage.sql import orm

from exordos_core.common import exceptions as ex_exceptions


class NetworkFunctionKind(str, enum.Enum):
    # Services the installation runs for a network's guests.
    DHCP = "dhcp"
    DNS = "dns"


class NetworkFunction(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    models.ModelWithProject,
    orm.SQLStorableMixin,
    ua_models.ResourceMixin,
):
    """One typed thing done to a guest's traffic.

    How the fabric intercepts and realizes it follows from ``kind``. A
    function is seeded for its owner (a subnet's DHCP, a
    network's resolver and metadata proxy); callers read and edit it.
    """

    __tablename__ = "net_nfs"

    kind = properties.property(
        types.Enum([k.value for k in NetworkFunctionKind]),
        required=True,
    )
    config = properties.property(types.Dict(), default=dict)

    def render_config(self, defaults):
        def merge(current, overrides):
            if not isinstance(current, dict) or not isinstance(overrides, dict):
                return overrides
            if "kind" in overrides and overrides["kind"] != current.get("kind"):
                return overrides
            result = current.copy()
            for key, value in overrides.items():
                result[key] = merge(current.get(key), value)
            return result

        overrides = {k: v for k, v in self.config.items() if v is not None}
        return merge(defaults, overrides)

    # What the function was seeded for.
    owner_subnet = properties.property(types.AllowNone(types.UUID()), default=None)
    owner_network = properties.property(types.AllowNone(types.UUID()), default=None)

    # Config keys per kind, so a typo is a 400 rather than a silent no-op.
    _CONFIG_SCHEMA = {
        # `filename` is what a guest's iPXE ROM chain-loads; `lease_seconds`
        # overrides the responder's default lease.
        "dhcp": {"filename": str, "lease_seconds": int},
        # `platform_names` resolve to the serving hypervisor, the only
        # platform address an overlay guest can reach.
        "dns": {"forwarders": list, "zone_suffix": str, "platform_names": list},
    }

    def _validate(self):
        schema = self._CONFIG_SCHEMA.get(self.kind, {})
        for key, value in (self.config or {}).items():
            if key not in schema:
                raise ex_exceptions.ValidateException(
                    err=f"{self.kind} config does not accept {key!r} "
                    f"(known keys: {sorted(schema)})"
                )
            if value is None:
                continue
            expected = schema[key]
            # bool is an int subclass; keep them apart so `port: true` fails.
            if expected is int and isinstance(value, bool):
                raise ex_exceptions.ValidateException(
                    err=f"config.{key} must be an integer"
                )
            if not isinstance(value, expected):
                raise ex_exceptions.ValidateException(
                    err=f"config.{key} must be of type {expected.__name__}"
                )
        if self.kind == NetworkFunctionKind.DNS.value:
            self._validate_forwarders()

    def _validate_forwarders(self) -> None:
        """A caller's resolver has to be a public IPv4 address.

        The responder relays from the network's namespace through the
        hypervisor's own routing, past the fabric guard, so any other
        address would be a relay into the underlay. Existing stored overrides
        remain valid; installation defaults are added only during compilation.
        """
        stored = NetworkFunction.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(self.uuid)}
        )
        kept = set((stored.config or {}).get("forwarders") or []) if stored else set()
        for forwarder in (self.config or {}).get("forwarders") or []:
            if forwarder in kept:
                continue
            try:
                address = ipaddress.IPv4Address(str(forwarder))
            except ValueError:
                raise ex_exceptions.ValidateException(
                    err=f"forwarder {forwarder!r} is not an IPv4 address"
                )
            if not address.is_global:
                raise ex_exceptions.ValidateException(
                    err=(
                        f"forwarder {forwarder} is not a public address; the "
                        "resolver relays from the hypervisor, not from your "
                        "network"
                    )
                )

    def insert(self, session=None):
        self._validate()
        return super().insert(session=session)

    def update(self, session=None, force=False):
        self._validate()
        return super().update(session=session, force=force)

    def delete(self, session=None, **kwargs):
        return super().delete(session=session, **kwargs)

    # --- generator-side API ------------------------------------------------

    def collect_generated(self, session=None) -> None:
        super().delete(session=session)
