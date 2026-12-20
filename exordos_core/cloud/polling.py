#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

"""Bound drift checks while local reconciliation continues at its usual rate."""

import email.utils
import hashlib
import json
import random
import time
import uuid

import requests
from restalchemy.dm import filters

IDLE_SECONDS = 300
MAX_RETRY = 60


def retry_after(error):
    # Provider SDKs wrap transport errors and may keep the response on the cause.
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        delay = _retry_hint(error)
        if delay is not None:
            return delay
        error = (
            getattr(error, "cause", None)
            or getattr(error, "__cause__", None)
            or getattr(error, "__context__", None)
        )
    return None


def _retry_hint(cause):
    response = getattr(cause, "response", None)
    headers = getattr(response, "headers", {}) or {}
    value = headers.get("Retry-After")
    if value is not None:
        try:
            return min(MAX_RETRY, max(0, int(value)))
        except (ValueError, TypeError):
            try:
                return (
                    email.utils.parsedate_to_datetime(value).timestamp() - time.time()
                )
            except (ValueError, TypeError, OverflowError):
                pass
    status = getattr(response, "status_code", None) or getattr(
        cause, "status_code", None
    )
    if status in (408, 429, 500, 502, 503, 504) or isinstance(
        cause,
        (ConnectionError, TimeoutError, requests.ConnectionError, requests.Timeout),
    ):
        return 0
    return None


class PollSchedule:
    def __init__(self):
        self._deadlines = {}

    def retain(self, keys):
        for key in self._deadlines.keys() - set(keys):
            del self._deadlines[key]

    def due(self, key, stamp):
        previous = self._deadlines.get(key)
        if previous and previous[0] == stamp:
            if time.monotonic() < previous[1]:
                return False
            if previous[2]:
                return True
        self._deadlines.pop(key, None)
        return True

    def backing_off(self, key):
        previous = self._deadlines.get(key)
        return bool(previous and previous[2])

    def succeeded(self, key):
        self._deadlines.pop(key, None)

    def settled(self, key, stamp):
        self._deadlines[key] = (stamp, time.monotonic() + IDLE_SECONDS, 0)

    def failed(self, key, stamp, error):
        hint = retry_after(error)
        if hint is None:
            self.succeeded(key)
            return
        previous = self._deadlines.get(key)
        delay = min(MAX_RETRY, 2 * previous[2]) if previous else 6
        jittered = random.uniform(0.75 * delay, delay)
        deadline = time.monotonic() + min(MAX_RETRY, max(hint, jittered))
        self._deadlines[key] = (stamp, deadline, delay)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).digest()


def connection_stamps(ids):
    from exordos_core.compute.dm import models

    if not ids:
        return {}
    # Credentials aren't in the agent payload. Keep only a digest in memory.
    return {
        str(p.uuid): fingerprint(p.driver_spec.dump_to_simple_view())
        for p in models.MachinePool.objects.get_all(
            filters={"uuid": filters.In(list(ids))}
        )
    }


def network_stamps(network_map):
    """Read local dependencies in batches before taking any provider locks."""
    from exordos_core.cloud import links
    from exordos_core.user_api.network.dm import models as catalog

    clouds = [n for n in network_map if n.driver_spec.get("driver") == "cloud"]
    if not clouds:
        return {}
    connections = connection_stamps({str(n.driver_spec["connection"]) for n in clouds})
    inputs = {n.uuid: [] for n in clouds}
    roots = {
        n.uuid: n.connectivity
        for n in network_map
        if n.driver_spec.get("driver") == "routed"
    }
    subnets = {}
    ports = {}
    peers = {}
    for network, items in network_map.items():
        for subnet, members in items.items():
            for port in members:
                peers[port.uuid] = (subnet.uuid, str(port.ipv4))
            if network.uuid not in inputs:
                continue
            rows = inputs[network.uuid]
            subnets[subnet.uuid] = network.uuid
            rows.append(
                (
                    "subnet",
                    subnet.uuid,
                    subnet.cidr,
                    subnet.next_server,
                    subnet.dhcp,
                    subnet.dns_servers,
                    subnet.routers,
                    subnet.status,
                    subnet.logical_network,
                    subnet.hypervisors,
                    subnet.gateway,
                )
            )
            for port in members:
                ports[port.uuid] = network.uuid
                rows.append(
                    (
                        "port",
                        port.uuid,
                        getattr(port.node, "uuid", None),
                        getattr(port.machine, "uuid", None),
                        port.ipv4,
                        port.mask,
                        port.mac,
                        port.source,
                        port.status,
                        port.port_security,
                        port.enforce_security_group,
                    )
                )
    if subnets:
        for address in catalog.Address.objects.get_all(
            filters={
                "kind": filters.EQ("reservation"),
                "subnet": filters.In(list(subnets)),
            }
        ):
            inputs[subnets[address.subnet]].append(
                ("reservation", address.uuid, address.subnet, address.address)
            )
        for link in links.CloudNetworkLink.objects.get_all():
            for endpoint in link.endpoints:
                network_id = subnets.get(uuid.UUID(endpoint["subnet"]))
                if network_id in inputs:
                    inputs[network_id].append(
                        ("link", link.uuid, link.status, link.endpoints, link.state)
                    )
    if ports:
        groups = {}
        for binding in catalog.PortSecurityGroup.objects.get_all(
            filters={"port": filters.In(list(ports))}
        ):
            network_id = ports[binding.port]
            groups.setdefault(binding.security_group, set()).add(network_id)
            inputs[network_id].append(
                ("binding", binding.uuid, binding.port, binding.security_group)
            )
        if groups:
            remote = {}
            for rule in catalog.SecurityGroupRule.objects.get_all(
                filters={"security_group": filters.In(list(groups))}
            ):
                for network_id in groups[rule.security_group]:
                    inputs[network_id].append(
                        ("rule", rule.uuid, rule.security_group, rule.rule_view())
                    )
                    if rule.remote_group_id:
                        remote.setdefault(rule.remote_group_id, set()).add(network_id)
            if remote:
                for binding in catalog.PortSecurityGroup.objects.get_all(
                    filters={"security_group": filters.In(list(remote))}
                ):
                    for network_id in remote[binding.security_group]:
                        inputs[network_id].append(
                            ("peer", binding.uuid, peers.get(binding.port))
                        )
    return {
        n.uuid: (
            connections.get(str(n.driver_spec["connection"])),
            fingerprint(
                (
                    n.name,
                    n.driver_spec,
                    n.driver_state,
                    n.owner_network,
                    roots.get(n.owner_network),
                )
            ),
            frozenset(fingerprint(row) for row in inputs[n.uuid]),
        )
        for n in clouds
    }
