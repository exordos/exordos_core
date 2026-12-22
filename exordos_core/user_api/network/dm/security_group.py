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

import ipaddress
import uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import types
from restalchemy.storage import exceptions as ra_storage_exc
from restalchemy.storage.sql import orm

from exordos_core.common import exceptions as ex_exceptions
from exordos_core.common.dm import models as common_models
from exordos_core.compute.dm import models as compute_models
from exordos_core.user_api.network.dm import references

FILTER_DIRECTIONS = ("ingress", "egress")
FILTER_PROTOCOLS = ("tcp", "udp", "icmp", "any")


FILTER_RULE_KEYS = frozenset(
    {"direction", "protocol", "port", "remote_ip", "remote_group_id"}
)


def validate_filter_rules(rules, project_id) -> None:
    """Validate a security-group allow-list ruleset.

    Remote security groups must belong to the rule owner's project.
    """
    for rule in rules or []:
        if not isinstance(rule, dict):
            raise ex_exceptions.ValidateException(err="rule must be an object")
        if rule.get("direction") not in FILTER_DIRECTIONS:
            raise ex_exceptions.ValidateException(
                err=f"rule.direction must be one of {FILTER_DIRECTIONS}"
            )
        if rule.get("protocol", "any") not in FILTER_PROTOCOLS:
            raise ex_exceptions.ValidateException(
                err=f"rule.protocol must be one of {FILTER_PROTOCOLS}"
            )
        port = rule.get("port")
        if port is not None and not (
            isinstance(port, int) and not isinstance(port, bool) and 0 < port <= 65535
        ):
            raise ex_exceptions.ValidateException(err="rule.port must be in 1..65535")
        unknown = set(rule) - FILTER_RULE_KEYS
        if unknown:
            # A key the compiler does not read is not a restriction: a
            # misspelt `remote` would compile to the rule without its peer,
            # an allow wider than the one that was written. A raw
            # `remote_identity` bit is a membership claim with no group to
            # check.
            raise ex_exceptions.ValidateException(
                err=f"rule has keys nothing reads: {sorted(unknown)}"
            )
        group = rule.get("remote_group_id")
        if group is not None:
            # A packet carries its sender's identity only, so "to that
            # group" has nothing to match on egress.
            if rule.get("direction") != "ingress":
                raise ex_exceptions.ValidateException(
                    err="rule.remote_group_id is meaningful on ingress rules only"
                )
            references.validate_reference(
                project_id, SecurityGroup, group, "rule.remote_group_id"
            )
        remote_ip = rule.get("remote_ip")
        if remote_ip is not None:
            # Passed verbatim into an OpenFlow match, where a comma would
            # start another field; the data plane compiles IPv4 only, and
            # one rule it cannot compile fails the port's whole bundle.
            try:
                ipaddress.IPv4Network(str(remote_ip), strict=False)
            except ValueError:
                raise ex_exceptions.ValidateException(
                    err="rule.remote_ip must be an IPv4 address or CIDR"
                )


class SecurityGroup(
    common_models.CustomPropertiesMixin,
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    models.ModelWithProject,
    orm.SQLStorableMixin,
    ua_models.ResourceMixin,
):
    """A named, shareable allow-list, cited by ports' ``security_groups``.

    Compiled into a per-port stateful allow-list. Established return traffic
    is allowed by the conntrack pipeline.
    """

    __tablename__ = "net_security_groups"

    __custom_properties__ = {"rules": types.TypedList(types.Dict())}
    rules = ()

    def __init__(self, rules=(), **kwargs):
        super().__init__(**kwargs)
        self.rules = list(rules)

    @classmethod
    def project_observations(cls, groups, session=None):
        from exordos_core.network import views

        return views.project_security_groups(groups, session=session)

    @staticmethod
    def _lock_policy(group, session):
        # Serialize rules and bindings without locking FK-referenced SG rows.
        session.execute(
            "SELECT pg_advisory_xact_lock(1397180754, hashtext(%s))", (str(group),)
        )

    def delete(self, session=None, **kwargs):
        if (
            SecurityGroupRule.objects.get_all(
                filters={"security_group": dm_filters.EQ(self.uuid)}, session=session
            )
            or SecurityGroupRule.objects.get_all(
                filters={"remote_group_id": dm_filters.EQ(self.uuid)}, session=session
            )
            or PortSecurityGroup.objects.get_all(
                filters={"security_group": dm_filters.EQ(self.uuid)}, session=session
            )
        ):
            raise ra_storage_exc.ConflictRecords(
                model="SecurityGroup",
                msg="still has rules, references or port bindings",
            )
        return super().delete(session=session, **kwargs)


class SecurityGroupIdentity(models.ModelWithUUID, orm.SQLStorableMixin):
    """Stable CP-only assignment of a security group to one network's bit."""

    __tablename__ = "net_security_group_identities"
    network = properties.property(types.UUID(), required=True)
    security_group = properties.property(types.UUID(), required=True)
    identity = properties.property(
        types.Integer(min_value=1, max_value=0x8000), required=True
    )
    IDENTITY_BITS = 16

    @classmethod
    def ensure(cls, network, security_group, session=None):
        from exordos_core.network import contracts

        network = uuid.UUID(str(network))
        security_group = uuid.UUID(str(security_group))
        with contracts.atomic_session(cls._get_engine(), session) as s:
            compute_models.Network.objects.get_one(
                filters={"uuid": dm_filters.EQ(network)}, session=s, locked=True
            )
            existing = cls.objects.get_all(
                filters={"network": dm_filters.EQ(network)}, session=s
            )
            for assignment in existing:
                if str(assignment.security_group) == str(security_group):
                    return assignment
            taken = {assignment.identity for assignment in existing}
            for index in range(cls.IDENTITY_BITS):
                if 1 << index not in taken:
                    assignment = cls(
                        network=network,
                        security_group=security_group,
                        identity=1 << index,
                    )
                    assignment.insert(session=s)
                    return assignment
            raise ex_exceptions.ValidateException(
                err="network %s has no identity bit left: all %d remote security group identities are allocated"
                % (network, cls.IDENTITY_BITS)
            )

    @classmethod
    def reserve_for_port(cls, port, rules, session=None):

        remote_groups = sorted(
            {
                str(rule["remote_group_id"])
                for rule in rules
                if rule.get("remote_group_id")
            }
        )
        if not remote_groups:
            return
        subnet = compute_models.Subnet.objects.get_one(
            filters={"uuid": dm_filters.EQ(port.subnet)}, session=session
        )
        for group in remote_groups:
            cls.ensure(subnet.network, group, session=session)


class PortSecurityGroup(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    models.ModelWithProject,
    orm.SQLStorableMixin,
    ua_models.ResourceMixin,
):
    """An independently owned, immutable port membership in a security group."""

    __tablename__ = "net_port_security_groups"
    port = properties.property(types.UUID(), required=True)
    security_group = properties.property(types.UUID(), required=True)

    def _validate_binding(self):

        references.validate_reference(
            self.project_id, compute_models.Port, self.port, "port"
        )
        references.validate_reference(
            self.project_id, SecurityGroup, self.security_group, "security_group"
        )

    def insert(self, session=None):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as s:
            SecurityGroup._lock_policy(self.security_group, s)
            self._validate_binding()
            group = SecurityGroup.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.security_group)},
                session=s,
            )
            port = compute_models.Port.objects.get_one(
                filters={"uuid": dm_filters.EQ(self.port)}, session=s
            )
            SecurityGroup.project_observations([group], session=s)
            SecurityGroupIdentity.reserve_for_port(port, group.rules, session=s)
            return super().insert(session=s)

    def update(self, session=None, force=False):
        self._validate_binding()
        stored = type(self).objects.get_one(
            filters={"uuid": dm_filters.EQ(self.uuid)}, session=session
        )
        for field in ("port", "security_group", "project_id"):
            if getattr(self, field) != getattr(stored, field):
                raise ra_storage_exc.ConflictRecords(
                    model=type(self).__name__, msg=f"{field} is immutable"
                )
        return super().update(session=session, force=force)


class SecurityGroupRule(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    models.ModelWithProject,
    orm.SQLStorableMixin,
    ua_models.ResourceMixin,
):
    __tablename__ = "net_security_group_rules"

    security_group = properties.property(types.UUID(), required=True)
    direction = properties.property(types.Enum(["ingress", "egress"]), required=True)
    protocol = properties.property(
        types.Enum(["any", "tcp", "udp", "icmp"]), default="any"
    )
    port = properties.property(
        types.AllowNone(types.Integer(min_value=1, max_value=65535)), default=None
    )
    remote_ip = properties.property(
        types.AllowNone(types.String(max_length=43)), default=None
    )
    remote_group_id = properties.property(types.AllowNone(types.UUID()), default=None)

    def rule_view(self):
        return {
            key: str(value) if key == "remote_group_id" else value
            for key in ("direction", "protocol", "port", "remote_ip", "remote_group_id")
            if (value := getattr(self, key)) is not None
        }

    def _validate_rule(self):
        references.validate_reference(
            self.project_id, SecurityGroup, self.security_group, "security_group"
        )
        if self.remote_ip is not None and self.remote_group_id is not None:
            raise ex_exceptions.ValidateException(
                err="remote_ip and remote_group_id are mutually exclusive"
            )
        if self.port is not None and self.protocol not in ("tcp", "udp"):
            raise ex_exceptions.ValidateException(
                err="port requires protocol tcp or udp"
            )
        validate_filter_rules([self.rule_view()], self.project_id)

    def _reserve_identities(self, session):

        if self.remote_group_id is None:
            return
        SecurityGroup._lock_policy(self.security_group, session)
        links = PortSecurityGroup.objects.get_all(
            filters={"security_group": dm_filters.EQ(self.security_group)},
            session=session,
        )
        networks = set()
        for link in links:
            port = compute_models.Port.objects.get_one(
                filters={"uuid": dm_filters.EQ(link.port)}, session=session
            )
            subnet = compute_models.Subnet.objects.get_one(
                filters={"uuid": dm_filters.EQ(port.subnet)}, session=session
            )
            networks.add(subnet.network)
        for network in sorted(networks, key=str):
            SecurityGroupIdentity.ensure(network, self.remote_group_id, session=session)

    def insert(self, session=None):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as s:
            self._validate_rule()
            self._reserve_identities(s)
            return super().insert(session=s)

    def update(self, session=None, force=False):
        from exordos_core.network import contracts

        with contracts.atomic_session(self._get_engine(), session) as s:
            self._validate_rule()
            stored = type(self).objects.get_one(
                filters={"uuid": dm_filters.EQ(self.uuid)}, session=s
            )
            if (
                self.security_group != stored.security_group
                or self.project_id != stored.project_id
            ):
                raise ra_storage_exc.ConflictRecords(
                    model="SecurityGroupRule",
                    msg="security_group/project_id are immutable",
                )
            self._reserve_identities(s)
            return super().update(session=s, force=force)
