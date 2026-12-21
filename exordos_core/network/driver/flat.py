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
import dataclasses
import fcntl
import functools
import hashlib
import json
import logging
import os
import subprocess
import time
import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.drivers import pool as ua_pool
from restalchemy.common import exceptions as ra_exceptions

from exordos_core.compute.dm import models
from exordos_core.network import exceptions
from exordos_core.network.dhcp import isc
from exordos_core.network.driver import base

DHCP_CTX_FILE = "gc_ctx_dhcpd.json"

LOG = logging.getLogger(__name__)


class InvalidFlatDriverSpec(exceptions.CGNetException):
    __template__ = "Invalid flat network driver spec: {spec}"
    spec: dict


class DhcpCfgNotFound(exceptions.CGNetException):
    __template__ = "Dhcp config file not found: {cfg}"
    cfg: str


class InvalidDhcpCtx(exceptions.CGNetException):
    __template__ = "Invalid dhcp context: {cfg}"
    cfg: str


class DhcpSubnetAlreadyExists(exceptions.CGNetException):
    __template__ = "Dhcp subnet already exists: {subnet}"
    subnet: sys_uuid.UUID


class DhcpPortAlreadyExists(exceptions.CGNetException):
    __template__ = "Dhcp port already exists: {port}"
    port: sys_uuid.UUID


@dataclasses.dataclass
class DHCPContext:
    cfg_hash: str
    subnets: tp.List[models.Subnet]
    port_map: tp.DefaultDict[sys_uuid.UUID, tp.List[models.Port]]

    held_gateways: dict[str, float] = dataclasses.field(default_factory=dict)

    def retire_pool(self, subnet):
        discovery = subnet.ip_discovery_range_pair
        if discovery and subnet.cidr.size > 1:
            gateway = subnet.cidr[1]
            if discovery[0] <= gateway <= discovery[1]:
                # Start the full pool lease interval at withdrawal.
                self.held_gateways[str(gateway)] = time.time() + 900

    @property
    def subnet_map(self) -> tp.Dict[models.Subnet, tp.List[models.Port]]:
        return {s: self.port_map[s.uuid] for s in self.subnets}

    def save_ctx(self, ctx_path: str) -> None:
        with open(ctx_path, "w") as fctx:
            port_map = {}
            for uuid, ports in self.port_map.items():
                port_map[str(uuid)] = [
                    p.dump_to_simple_view(skip=list(p.__custom_properties__))
                    for p in ports
                ]

            data = {
                "cfg_hash": self.cfg_hash,
                "held_gateways": self.held_gateways,
                "subnets": [s.dump_to_simple_view() for s in self.subnets],
                "port_map": port_map,
            }
            json.dump(data, fctx, indent=2)

        LOG.debug("Saved dhcp context to %s, hash: %s", ctx_path, self.cfg_hash)

    def is_empty(self) -> bool:
        return self.cfg_hash == ""

    @staticmethod
    def _restore_subnet(raw):
        subnet = models.Subnet.restore_from_simple_view(**raw)
        # Legacy model defaults turn an explicit null into an empty list.
        for key in ("routers", "dns_servers"):
            if key in raw and raw[key] is None:
                setattr(subnet, key, None)
        return subnet

    @classmethod
    def load_ctx(cls, ctx_path: str, empty_if_missing: bool = True) -> "DHCPContext":
        if not os.path.exists(ctx_path):
            if empty_if_missing:
                return cls.fill_empty_ctx(ctx_path, force=True)

            raise FileNotFoundError()

        with open(ctx_path) as fctx:
            data = json.load(fctx)

        cfg_hash = data["cfg_hash"]
        try:
            subnets = [
                cls._restore_subnet(s) for s in data["subnets"]
            ]
            port_map = collections.defaultdict(list)
            for uuid, ports in data["port_map"].items():
                port_map[sys_uuid.UUID(uuid)] = [
                    models.Port.restore_from_simple_view(**p) for p in ports
                ]
        except (KeyError, ra_exceptions.ParseError):
            LOG.warning("Rebuilding incompatible DHCP context %s", ctx_path)
            return cls.get_empty_ctx()

        return cls(
            subnets=subnets,
            port_map=port_map,
            cfg_hash=cfg_hash,
            held_gateways=data.get("held_gateways", {}),
        )

    @classmethod
    def fill_empty_ctx(cls, ctx_path: str, force: bool = False) -> "DHCPContext":
        if not force and os.path.exists(ctx_path):
            raise FileExistsError()

        ctx = cls.get_empty_ctx()
        ctx.save_ctx(ctx_path)
        return ctx

    @classmethod
    def get_empty_ctx(cls) -> "DHCPContext":
        port_map = collections.defaultdict(list)
        return cls(subnets=[], port_map=port_map, cfg_hash="")

    def add_subnet(self, subnet: models.Subnet) -> None:
        if subnet in self.subnets:
            raise DhcpSubnetAlreadyExists(subnet=subnet.uuid)

        self.subnets.append(subnet)
        self.port_map[subnet.uuid] = []

    def delete_subnet(self, subnet: models.Subnet) -> None:
        if subnet not in self.subnets:
            return

        self.retire_pool(subnet)
        self.subnets.remove(subnet)
        del self.port_map[subnet.uuid]

    def add_port(self, port: models.Port) -> None:
        if any(p.uuid == port.uuid for p in self.port_map[port.subnet]):
            raise DhcpPortAlreadyExists(port=port.uuid)

        self.port_map[port.subnet].append(port)

    def delete_port(self, port: models.Port) -> None:
        if not any(p.uuid == port.uuid for p in self.port_map[port.subnet]):
            return

        self.port_map[port.subnet].remove(port)


def _serialized(operation):
    """Lock across load, comparison, restart and context publication."""

    @functools.wraps(operation)
    def locked(self, *args, **kwargs):
        with open(self._dhcp_cfg_path, "r") as cfg:
            fcntl.flock(cfg, fcntl.LOCK_EX)
            return operation(self, *args, **kwargs)

    return locked


class FlatBridgeNetworkDriver(base.AbstractNetworkDriver):
    DRIVER_NAME = "flat_bridge"

    def __init__(self, network: models.Network) -> None:
        spec = network.driver_spec
        if (
            "driver" not in spec
            or spec["driver"] != self.DRIVER_NAME
            or "dhcp_cfg" not in spec
        ):
            raise InvalidFlatDriverSpec(spec=spec)

        self._dhcp_cfg_path = spec["dhcp_cfg"]
        self._dhcp_ctx_path = os.path.join(
            os.path.dirname(self._dhcp_cfg_path), DHCP_CTX_FILE
        )

        if not os.path.exists(self._dhcp_cfg_path):
            raise DhcpCfgNotFound(cfg=self._dhcp_cfg_path)

        if not os.path.exists(self._dhcp_ctx_path):
            DHCPContext.fill_empty_ctx(self._dhcp_ctx_path)

    def _load_ctx(self) -> DHCPContext:
        # If the configuration isn't valid. Consider it as empty in this
        # case in order to rebuild the networks.
        try:
            ctx = DHCPContext.load_ctx(self._dhcp_ctx_path)
        except json.decoder.JSONDecodeError:
            return DHCPContext.get_empty_ctx()

        if self._cfg_hash() != ctx.cfg_hash:
            # Even a legacy process-local hash mismatch cannot revoke leases.
            for subnet in ctx.subnets:
                ctx.retire_pool(subnet)
            empty = DHCPContext.get_empty_ctx()
            empty.held_gateways = ctx.held_gateways
            return empty

        return ctx

    def _cfg_hash(self) -> str:
        with open(self._dhcp_cfg_path) as fcfg:
            return hashlib.sha256(fcfg.read().encode()).hexdigest()

    def _save_cfg(self, content: str) -> None:
        with open(self._dhcp_cfg_path, "w") as fcfg:
            fcfg.write(content)

    def _reload_dhcp_service(self) -> None:
        # isc-dhcp unable to relaod the configuration by HUP signal
        # just to restart the service
        subprocess.check_call(["systemctl", "restart", isc.DHCP_ISC_SVC_NAME])

    def _apply_cfg(self, ctx: DHCPContext) -> None:
        now = time.time()
        ctx.held_gateways = {
            ip: until for ip, until in ctx.held_gateways.items() if until > now
        }
        dhcp_config = isc.dhcp_config(ctx.subnet_map, ctx.held_gateways)
        self._save_cfg(dhcp_config)
        self._reload_dhcp_service()
        ctx.cfg_hash = self._cfg_hash()
        ctx.save_ctx(self._dhcp_ctx_path)
        self._observed_hash = ctx.cfg_hash

    @_serialized
    def list_subnets(self) -> tp.Iterable[models.Subnet]:
        """Return subnet list from data plane."""
        ctx = self._load_ctx()
        if any(until <= time.time() for until in ctx.held_gateways.values()):
            self._apply_cfg(ctx)
        self._observed_hash = ctx.cfg_hash
        return ctx.subnets

    @_serialized
    def list_ports(self, subnet: models.Subnet) -> tp.Iterable[models.Port]:
        """Return port list from data plane."""
        ctx = self._load_ctx()
        return ctx.port_map[subnet.uuid]

    def create_subnet(self, subnet: models.Subnet) -> models.Subnet:
        return self.create_subnet_with_ports(subnet, ())

    @_serialized
    def create_subnet_with_ports(self, subnet, ports):
        """Apply existing leases before publishing automatic DHCP options."""
        ctx = self._load_ctx()

        for s in ctx.subnets:
            if s.uuid == subnet.uuid:
                raise DhcpSubnetAlreadyExists(subnet=subnet.uuid)

        # Add a new subnet, rebuild configuration, reload the service
        ctx.add_subnet(subnet)
        for port in ports:
            port.status = ua_pool.PortStatus.ACTIVE.value
            ctx.add_port(port)
        self._apply_cfg(ctx)
        LOG.info(
            "Enabled subnet %s into DHCP configuration %s",
            subnet.uuid,
            self._dhcp_cfg_path,
        )

        return subnet

    @_serialized
    def create_port(self, port: models.Port) -> models.Port:
        """Create a new port."""
        ctx = self._load_ctx()

        for p in ctx.port_map[port.subnet]:
            if p.uuid == port.uuid:
                raise DhcpPortAlreadyExists(port=port.uuid)

        # Add a new port, rebuild configuration, reload the service
        port.status = ua_pool.PortStatus.ACTIVE.value
        try:
            ctx.add_port(port)
            self._apply_cfg(ctx)
        except Exception:
            port.status = ua_pool.PortStatus.NEW.value
            raise

        LOG.info(
            "Enabled port %s into DHCP configuration %s",
            port.uuid,
            self._dhcp_cfg_path,
        )

        return port

    @_serialized
    def create_ports(self, ports: tp.List[models.Port]) -> tp.List[models.Port]:
        """Create a list of ports."""
        ctx = self._load_ctx()
        new_ports = []

        for port in ports:
            for p in ctx.port_map[port.subnet]:
                if p.uuid == port.uuid:
                    raise DhcpPortAlreadyExists(port=port.uuid)

            port.status = ua_pool.PortStatus.ACTIVE.value
            ctx.add_port(port)
            new_ports.append(port)

        # Add a new port, rebuild configuration, reload the service
        try:
            self._apply_cfg(ctx)
        except Exception:
            for port in ports:
                port.status = ua_pool.PortStatus.NEW.value
            raise

        LOG.info(
            "Enabled ports %s into DHCP configuration %s",
            [p.uuid for p in ports],
            self._dhcp_cfg_path,
        )

        return new_ports

    @_serialized
    def delete_subnet(self, subnet: models.Subnet) -> None:
        """Delete the subnet from data plane."""
        ctx = self._load_ctx()

        for s in ctx.subnets:
            if s.uuid != subnet.uuid:
                continue

            ctx.delete_subnet(s)
            self._apply_cfg(ctx)
            LOG.info(
                "Disabled subnet %s from DHCP configuration %s",
                subnet.uuid,
                self._dhcp_cfg_path,
            )

            return

        LOG.warning(
            "Subnet %s not found in DHCP configuration %s",
            subnet.uuid,
            self._dhcp_cfg_path,
        )

    @_serialized
    def delete_port(self, port: models.Port) -> None:
        """Delete the port from data plane."""
        ctx = self._load_ctx()

        for p in ctx.port_map[port.subnet]:
            if p.uuid != port.uuid:
                continue

            ctx.delete_port(p)
            self._apply_cfg(ctx)
            LOG.info(
                "Disabled port %s from DHCP configuration %s",
                port.uuid,
                self._dhcp_cfg_path,
            )

            return

        LOG.warning(
            "Port %s not found in DHCP configuration %s",
            port.uuid,
            self._dhcp_cfg_path,
        )

    @_serialized
    def delete_ports(self, ports: tp.List[models.Port]) -> None:
        ctx = self._load_ctx()

        for port in ports:
            for p in ctx.port_map[port.subnet]:
                if p.uuid != port.uuid:
                    continue

                ctx.delete_port(p)

        self._apply_cfg(ctx)

        LOG.info(
            "Disabled ports %s from DHCP configuration %s",
            [p.uuid for p in ports],
            self._dhcp_cfg_path,
        )

    @_serialized
    def update_port(self, port: models.Port) -> models.Port:
        """Update the port in data plane."""
        ctx = self._load_ctx()

        # it's equivalent to replace
        ctx.delete_port(port)

        port.status = ua_pool.PortStatus.ACTIVE.value
        try:
            ctx.add_port(port)
            self._apply_cfg(ctx)
        except Exception:
            port.status = ua_pool.PortStatus.NEW.value
            raise

        LOG.info(
            "Updated port %s in DHCP configuration %s",
            port.uuid,
            self._dhcp_cfg_path,
        )

        return port

    def update_subnet(self, subnet: models.Subnet) -> models.Subnet:
        return self.update_subnet_with_ports(subnet, None)

    @_serialized
    def update_subnet_with_ports(self, subnet, ports):
        """Publish options and the target leases in a single DHCP reload."""
        ctx = self._load_ctx()

        if getattr(self, "_observed_hash", ctx.cfg_hash) != ctx.cfg_hash:
            raise InvalidDhcpCtx(cfg=self._dhcp_cfg_path)

        for index, current in enumerate(ctx.subnets):
            if current.uuid == subnet.uuid:
                if current.ip_discovery_range != subnet.ip_discovery_range:
                    ctx.retire_pool(current)
                ctx.subnets[index] = subnet
                break
        else:
            raise InvalidDhcpCtx(cfg=self._dhcp_cfg_path)
        if ports is not None:
            leases = list(ports)
            for port in leases:
                port.status = ua_pool.PortStatus.ACTIVE.value
            ctx.port_map[subnet.uuid] = leases
        self._apply_cfg(ctx)

        LOG.info(
            "Updated subnet %s in DHCP configuration %s",
            subnet.uuid,
            self._dhcp_cfg_path,
        )

        return subnet
