# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

from importlib import metadata as importlib_metadata
import json
import re
from urllib import parse

from gcl_sdk.agents.universal.dm import models as ua
from gcl_sdk.cloud import bootstrap
from oslo_config import cfg
from restalchemy.dm import filters

from exordos_core.common import config

CONF = config.CONF

CONF.register_opt(
    cfg.StrOpt("agent_package", default=None, help="SDK package or wheel URL for cloud guests"),
    group="cloud_agent",
)


def agent_config():
    """Use the advertised host and the installation's HTTP runtime API ports."""
    endpoint = CONF.boot_api.gc_boot_api
    package = CONF.cloud_agent.agent_package
    if not package:
        metadata = importlib_metadata.distribution("gcl_sdk").read_text("direct_url.json")
        origin = json.loads(metadata) if metadata else {}
        vcs = origin.get("vcs_info", {})
        revision = vcs.get("commit_id", "")
        if (
            origin.get("url") == "https://github.com/exordos/gcl_sdk.git"
            and vcs.get("vcs") == "git"
            and re.fullmatch(r"[0-9a-f]{40}", revision)
        ):
            package = "git+https://github.com/exordos/gcl_sdk.git@" + revision
        else:
            package = "gcl_sdk==" + importlib_metadata.version("gcl_sdk")
    bootstrap.validate_agent_config(endpoint, endpoint, package)
    address = parse.urlsplit(endpoint)
    hostname = address.hostname
    if ":" in hostname:
        hostname = "[" + hostname + "]"
    endpoints = []
    for group, default_port in (("orch_api", 11011), ("status_api", 11012)):
        try:
            CONF.register_opt(
                cfg.IntOpt("bind_port", default=default_port, help="API port"), group
            )
        except cfg.DuplicateOptError:
            pass
        endpoints.append(
            parse.urlunsplit(
                ("http", f"{hostname}:{CONF[group].bind_port}", "", "", "")
            )
        )
    return *endpoints, package


def gateway_agent_data(identity):
    """Reuse the agent identity across gateway replacements."""
    if ua.UniversalAgent.objects.get_one_or_none(filters={"uuid": filters.EQ(identity)}) is None:
        ua.UniversalAgent(
            uuid=identity,
            node=identity,
            name="cloud-link-gateway",
            capabilities={"capabilities": ["cloud_net_link"]},
            facts={"facts": []},
        ).insert()
    key = ua.NodeEncryptionKey.get_or_create(identity)
    return bootstrap.agent_user_data(
        identity,
        key.private_key,
        *agent_config(),
        hostname="cloud-link-" + identity.hex[:8],
        caps_drivers="OpenVPNCapabilityDriver",
    )
