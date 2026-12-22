#    Copyright 2025-2026 Genesis Corporation.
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
from __future__ import annotations

import configparser
import grp
import ipaddress
import json
import logging
import os
import pathlib
import pwd
import re
import subprocess
import sys
import tempfile
import time
import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal import constants as ua_constants
from gcl_sdk.agents.universal import utils as ua_utils
from gcl_sdk.agents.universal.dm import models as ua_models
from oslo_config import cfg
from restalchemy.common import config_opts as ra_config_opts
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import engines
import yaml

from exordos_core.bootstrap import defaults as bootstrap_defaults
from exordos_core.common import config
from exordos_core.common import constants as c
from exordos_core.common import exceptions as common_exc
from exordos_core.common import features
from exordos_core.common import log as infra_log
from exordos_core.compute.dm import models
from exordos_core.elements.dm import models as em_models
from exordos_core.repo.dm import models as repo_models

LOG = logging.getLogger(__name__)
USER = "ubuntu"
GCTL_CFG_DIR = f"/home/{USER}/.exordos"
SPEC_PATH = "/mnt/cdrom/spec.json"
MANIFEST_DIR = "/mnt/cdrom/"
REPO_COLLECTION = "/v1/repo/repositories/"
REPO_ELEMENT_COLLECTION = "/v1/repo/elements/"
BOOTSTRAP_REPO_NAME = "bootstrap_repo_975aab1b"
MAIN_SUBNET_UUID = sys_uuid.UUID("c910a7e1-61ae-4d56-bdd6-a59faa3cbda3")


cli_opts = [
    cfg.BoolOpt(
        "retry_on_error",
        default=True,
        help="Should the script retry on errors",
    ),
    cfg.StrOpt(
        "manifests_dir",
        default=MANIFEST_DIR,
        help="Directory containing manifest files",
    ),
    cfg.StrOpt(
        "core_endpoint",
        default="http://localhost/api/core",
        help="Core endpoint",
    ),
    cfg.StrOpt(
        "core_user",
        default="admin",
        help="Core user",
    ),
]

iam_opts = [
    cfg.StrOpt(
        "global_salt",
        default=None,
        help="Global salt for IAM",
    ),
    cfg.StrOpt(
        "hs256_jwks_encryption_key",
        default=c.DEFAULT_HS256_JWKS_ENCRYPTION_KEY,
        help="Encryption key for HS256 JWKS secret (A256GCM, 32 bytes)",
    ),
]

CONF = cfg.CONF
CONF.register_cli_opts(cli_opts)
CONF.register_cli_opts(iam_opts, "iam")
ra_config_opts.register_posgresql_db_opts(CONF)


def _net_range(network: ipaddress.IPv4Network, start_offset: int) -> str:
    first = network.network_address + start_offset
    size = int(network.num_addresses * 0.6) - (int(network.num_addresses * 0.6) % 10)
    last = min(first + max(size - 1, 0), network.broadcast_address - 1)
    return f"{first}-{last}"


def _apply_flat_network(stand: dict[str, tp.Any]) -> None:
    """Apply flat network configuration idempotently.

    The simplest implementation as we expect only one flat network that is created
    during the bootstrap process.
    """

    networks = models.Network.objects.get_all()
    if networks:
        LOG.info("Flat network already exists")
        return

    # Create flat network
    network_cfg = {
        "name": "flat",
        "uuid": "1d4f64db-817a-4862-a588-c9e950823cc1",
        "driver_spec": {
            "driver": "flat_bridge",
            "dhcp_cfg": "/etc/dhcp/dhcpd.conf",
        },
        "project_id": c.ZERO_UUID,
    }
    network = models.Network.restore_from_simple_view(**network_cfg)

    network.insert()
    LOG.info("Created network %s", network.uuid)

    #
    main_net = ipaddress.ip_network(stand["network"]["cidr"])
    boot_net = ipaddress.ip_network(stand["boot_network"]["cidr"])

    subnets = [
        {
            "name": stand["network"]["name"],
            "uuid": str(c.MAIN_SUBNET_UUID),
            "cidr": stand["network"]["cidr"],
            "ip_range": _net_range(main_net, 20),
            "ip_discovery_range": None,
            "dhcp": bool(stand["network"].get("dhcp", False)),
            "dns_servers": [str(main_net.network_address + 2)],
            "routers": [
                {
                    "to": "0.0.0.0/0",
                    "via": str(main_net.network_address + 1),
                }
            ],
            "next_server": None,
            "project_id": c.ZERO_UUID,
        },
        {
            "name": stand["boot_network"]["name"],
            "uuid": "86b2d256-079a-460e-a78f-bc9a7b4b2996",
            "cidr": stand["boot_network"]["cidr"],
            "ip_range": None,
            "ip_discovery_range": _net_range(boot_net, 10),
            "dhcp": bool(stand["boot_network"].get("dhcp", False)),
            "dns_servers": [str(main_net.network_address + 2)],
            "routers": [
                {
                    "to": "0.0.0.0/0",
                    "via": str(boot_net.network_address + 2),
                }
            ],
            "next_server": str(boot_net.network_address + 2),
            "project_id": c.ZERO_UUID,
        },
    ]

    for subnet_data in subnets:
        subnet = models.Subnet.restore_from_simple_view(**subnet_data)
        subnet.network = network.uuid
        subnet.insert()
        LOG.info("Created subnet %s", subnet.uuid)


def _ensure_exordos_config(spec: dict[str, tp.Any]):
    """Ensure gctl configuration file exists."""
    if "admin_password" not in spec:
        raise RuntimeError("No admin password found in spec")

    admin_pass = spec["admin_password"]

    os.makedirs(GCTL_CFG_DIR, exist_ok=True)
    # chown GCTL_CFG_DIR to ubuntu user
    uid = pwd.getpwnam(USER).pw_uid
    gid = grp.getgrnam(USER).gr_gid
    os.chown(GCTL_CFG_DIR, uid, gid)

    config_path = os.path.join(GCTL_CFG_DIR, "exordosctl.yaml")
    with open(config_path, "w") as f:
        yaml.safe_dump(
            {
                "schema_version": 1,
                "realms": {
                    "default-realm": {
                        "endpoint": CONF.core_endpoint,
                        "check_updates": True,
                        "contexts": {
                            "default-context": {
                                "user": CONF.core_user,
                                "password": admin_pass,
                            },
                        },
                        "current-context": "default-context",
                    }
                },
                "current-realm": "default-realm",
            },
            f,
        )
    os.chown(config_path, uid, gid)
    os.system("exordos autocomplete --shell bash")
    os.system(f"sudo -u {USER} exordos autocomplete --shell bash")


def _ensure_repository(
    name: str,
    driver_spec: repo_models.AbstractDriverSpec,
    priority: int = 2048,
    refresh_rate: int = 3600,
    sync_mode: str = repo_models.SyncMode.LAZY.value,
    project_id: str | sys_uuid.UUID = c.ZERO_UUID,
    uuid: sys_uuid.UUID | None = None,
    description: str = "",
    status: str = repo_models.RepositoryStatus.NEW.value,
) -> repo_models.Repository:
    """Ensure repository exists and is active.

    Creates the repository if it doesn't exist and waits for it to become active.

    Args:
        name: Repository name
        driver_spec: Driver specification (NginxDriverSpec or BootstrapDriverSpec)
        priority: Repository priority (0-4096, higher = more priority)
        refresh_rate: Refresh interval in seconds (0 = disabled)
        sync_mode: Sync mode (copy or lazy)
        project_id: Project ID
        uuid: Optional pre-assigned repository identity
        description: Repository description
        status: Initial status; ACTIVE skips the initial inventory scan

    Returns:
        The active repository

    Raises:
        RuntimeError: If repository fails to become active
    """
    repository = repo_models.Repository.objects.get_one_or_none(
        filters={
            "uuid" if uuid is not None else "name": dm_filters.EQ(
                uuid if uuid is not None else name
            ),
        }
    )
    if not repository:
        properties = dict(
            name=name,
            description=description,
            status=status,
            priority=priority,
            refresh_rate=refresh_rate,
            sync_mode=sync_mode,
            driver_spec=driver_spec,
            project_id=project_id,
        )
        if uuid is not None:
            properties["uuid"] = uuid
        repository = repo_models.Repository(**properties)
        repository.save()
        LOG.info("The repository is created: %s", name)

    # Wait for repository to be active
    attempts = 120
    while attempts > 0:
        repository = repo_models.Repository.objects.get_one(
            filters={"uuid": dm_filters.EQ(repository.uuid)}
        )
        if repository.status == repo_models.RepositoryStatus.ACTIVE:
            break
        time.sleep(0.5)
        attempts -= 1
    else:
        raise RuntimeError(f"Repository {name} is not active")

    LOG.info("The repository is active: %s", name)
    return repository


def _ensure_bootstrap_repo(manifests_dir: str) -> repo_models.Repository:
    """Ensure bootstrap repository exists and is active.

    Creates the bootstrap repository if it doesn't exist and waits for it
    to become active.

    Args:
        manifests_dir: Directory containing manifest files for bootstrap repo

    Returns:
        The active bootstrap repository

    Raises:
        RuntimeError: If repository fails to become active
    """
    return _ensure_repository(
        name=BOOTSTRAP_REPO_NAME,
        driver_spec=repo_models.BootstrapDriverSpec(manifests_dir=manifests_dir),
        priority=1024,
        refresh_rate=0,
        sync_mode=repo_models.SyncMode.COPY.value,
    )


MIGRATION_REPO_NAME = "migration-dummy-repo"
CORE_CONFIG_PATH = "/etc/exordos_core/exordos_core.conf"
UA_CONFIG_PATH = "/etc/exordos_universal_agent/exordos_universal_agent.conf"
CORE_AGENT_CONFIG_PATH = "/etc/exordos_core/core_agent.conf"
CORE_CONFIG_DATA_PATH = "/var/lib/exordos/data/etc/exordos_core/exordos_core.conf"
UA_CONFIG_DATA_PATH = (
    "/var/lib/exordos/data/etc/exordos_universal_agent/exordos_universal_agent.conf"
)
CORE_AGENT_CONFIG_DATA_PATH = "/var/lib/exordos/data/etc/exordos_core/core_agent.conf"

_LAUNCHPAD_SECTION = """\
[launchpad]
common_registrator_opts = exordos_core.cmd.repo_proxy_gservice:register_common_opts
common_initializer = exordos_core.cmd.repo_proxy_gservice:init_common_conf
services =
    exordos_core.repo.builders.repository:RepoProxyBuilderService,
    exordos_core.repo.builders.element:RepoElementBuilderService,
    exordos_core.repo.agents.universal.service:RepoElementAgentService
"""


def ensure_local_ua_transport() -> None:
    """Move Core's own agent from Boot API to authenticated local APIs.

    The Core Boot interface has no persisted Port. Source-port identity on
    Boot API therefore cannot authenticate the local runtime agent.
    """
    path = pathlib.Path(UA_CONFIG_PATH)
    content = path.read_text(encoding="utf-8")
    path.chmod(0o600)
    mirror = pathlib.Path(UA_CONFIG_DATA_PATH)
    if mirror.exists():
        mirror.chmod(0o600)
    key = ua_models.NodeEncryptionKey.get_or_create(ua_utils.system_uuid())
    key_path = pathlib.Path(ua_constants.PRIVATE_KEY_PATH)
    key_changed = (
        not key_path.exists() or key_path.read_text().strip() != key.private_key
    )
    match = re.search(
        r"^\[universal_agent\].*?(?=^\[|\Z)", content, re.MULTILINE | re.DOTALL
    )
    if match is None:
        raise ValueError("Missing universal_agent config section")
    section = match.group(0)
    for name, value in {
        "orch_secure_communication": "True",
        "orch_endpoint": "http://127.0.0.1:11011",
        "status_endpoint": "http://127.0.0.1:11012",
        "private_key_path": str(key_path),
    }.items():
        pattern = rf"^{name}\s*=.*$"
        if re.search(pattern, section, re.MULTILINE):
            section = re.sub(pattern, f"{name} = {value}", section, flags=re.MULTILINE)
        else:
            section = section.rstrip() + f"\n{name} = {value}\n\n"
    new_content = content[: match.start()] + section + content[match.end() :]
    marker = pathlib.Path(UA_CONFIG_PATH + ".restart-pending")
    if key_changed or new_content != content:
        marker.touch(mode=0o600)
    if key_changed:
        key_path.parent.mkdir(parents=True, exist_ok=True)
        _replace_private_file(key_path, key.private_key)
    key_path.chmod(0o600)
    if not mirror.exists() or mirror.read_bytes() != new_content.encode("utf-8"):
        _sync_config_to_data_path(new_content, UA_CONFIG_DATA_PATH)
    if new_content != content:
        _replace_private_file(path, new_content)
    if marker.exists():
        _restart_config_services(UA_CONFIG_PATH, ["exordos-universal-agent"])


def _replace_private_file(path, content):
    temporary = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    try:
        with temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
    finally:
        pathlib.Path(temporary.name).unlink(missing_ok=True)


def _sync_config_to_data_path(content: str, data_path: str) -> None:
    """Write the same config content to the mirrored data path.

    Ensures config files under /var/lib/exordos/data/etc/ stay in sync
    with their /etc/ counterparts.
    """
    try:
        os.makedirs(os.path.dirname(data_path), exist_ok=True)
        _replace_private_file(pathlib.Path(data_path), content)
        LOG.info("Synced config to %s", data_path)
    except OSError as e:
        if data_path == UA_CONFIG_DATA_PATH:
            raise
        LOG.warning("Failed to sync config to %s: %s", data_path, e)


def _migrate_installed_elements_configs() -> None:
    """Migrate the core config file for repo proxy support.

    Idempotently adds the [launchpad] section to the core config file.
    """
    try:
        with open(CORE_CONFIG_PATH, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        LOG.warning("Core config file not found: %s", CORE_CONFIG_PATH)
    else:
        if "[launchpad]" not in content:
            if not content.endswith("\n"):
                content += "\n"
            content += "\n" + _LAUNCHPAD_SECTION
            with open(CORE_CONFIG_PATH, "w", encoding="utf-8") as f:
                f.write(content)
            LOG.info("Added [launchpad] section to %s", CORE_CONFIG_PATH)
            _sync_config_to_data_path(content, CORE_CONFIG_DATA_PATH)
        else:
            LOG.info("[launchpad] section already exists in %s", CORE_CONFIG_PATH)


# The parts of the universal agent config that evolve with the core image.
# The scheduler section is fully rewritten to handle any indentation
# differences; keep both literals in sync with
# etc/exordos_universal_agent/exordos_universal_agent.conf.j2.
_UA_SCHEDULER_SECTION = """\
[universal_agent_scheduler]
capabilities =
    em_*,
    secret,
    password,
    certificate,
    paas_lb_agent,
    repo_proxy_installed_element,
    border_agent,
    storage_cluster,
    storage_volume
"""
_UA_BORDER_DRIVER_LINE = "    BorderAgentCapabilityDriver,\n"
_UA_OPAQUE_SECRET_DRIVER_LINE = "    OpaqueSecretCapabilityDriver,\n"

# Extra lines appended to the [SecretCapabilityDriver] section when
# migrating from [UserCapabilityDriver]. Keep in sync with
# etc/exordos_universal_agent/exordos_universal_agent.conf.j2.
_UA_SECRET_DRIVER_EXTRA_LINES = (
    "em_core_iam_users = /v1/iam/users/, password\n"
    "em_core_iam_clients = /v1/iam/clients/, secret, "
    "filter:project_id:12345678-c625-4fee-81d5-f691897b8142\n"
)


def _migrate_ua_secret_driver(content: str) -> str:
    """Migrate UserCapabilityDriver to SecretCapabilityDriver.

    Replaces the driver name in caps_drivers, renames the
    [UserCapabilityDriver] section to [SecretCapabilityDriver], and
    appends the IAM users/clients endpoint lines required by the
    secret driver. Idempotent.
    """
    if "UserCapabilityDriver" in content:
        content = content.replace(
            "    UserCapabilityDriver,\n",
            "    SecretCapabilityDriver,\n",
            1,
        )
        content = content.replace(
            "[UserCapabilityDriver]",
            "[SecretCapabilityDriver]",
            1,
        )

    if "em_core_iam_users" not in content:
        match = re.search(
            r"(\[SecretCapabilityDriver\].*?)(?=^\[|\Z)",
            content,
            flags=re.DOTALL | re.MULTILINE,
        )
        if match is not None:
            section = match.group(0)
            if not section.endswith("\n"):
                section += "\n"
            section += _UA_SECRET_DRIVER_EXTRA_LINES
            content = content[: match.start()] + section + content[match.end() :]
        else:
            LOG.warning(
                "Could not find [SecretCapabilityDriver] section to append "
                "IAM users/clients endpoints"
            )

    return content


def _ensure_ua_driver(content: str, driver: str, enabled: bool = True) -> str:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(content)
    drivers = [
        name.strip()
        for name in parser.get("universal_agent", "caps_drivers").split(",")
        if name.strip()
    ]
    if (driver in drivers) == enabled:
        return content
    drivers = [name for name in drivers if name != driver]
    if enabled:
        drivers.append(driver)
    section = re.search(r"(?ms)^\[universal_agent\][ \t]*\n.*?(?=^\[|\Z)", content)
    block = re.search(
        r"(?m)^[ \t]*caps_drivers[ \t]*=[^\n]*(?:\n[ \t]+[^\n]*)*", section.group()
    )
    if block is None:
        raise ValueError("Cannot update universal agent caps_drivers")
    value = "caps_drivers =\n    " + ",\n    ".join(drivers)
    start, end = section.start() + block.start(), section.start() + block.end()
    return content[:start] + value + content[end:]


def _restart_config_services(config_path, services):
    marker = config_path + ".restart-pending"
    with open(marker, "w", encoding="utf-8"):
        pass
    try:
        subprocess.run(["systemctl", "try-restart", *services], check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        LOG.warning(
            "Failed to apply %s; restart will be retried: %s", config_path, error
        )
    else:
        os.unlink(marker)


def _ensure_ua_config_current() -> None:
    """Bring the universal agent config up to date with this image.

    ec-bootstrap-templates restores /etc configs from the persisted
    copies on the data disk, so template changes shipped in a new core
    image never reach an upgraded stand on their own. Idempotently
    reapply the image-defined parts of the UA config:

    1. Rewrite the [universal_agent_scheduler] section with the current
       capabilities list.
    2. Ensure BorderAgentCapabilityDriver is present in caps_drivers
       ([universal_agent] holds stand-specific endpoints, so only this
       line is inserted, not the whole section).
    3. Migrate UserCapabilityDriver to SecretCapabilityDriver in
       caps_drivers and rename the [UserCapabilityDriver] section,
       appending the IAM users/clients endpoints required by the
       secret driver.

    On changes the result is synced back to the persisted copy and the
    agent services (started before ec-bootstrap runs, thus holding the
    stale config) are restarted to pick it up.
    """
    try:
        with open(UA_CONFIG_PATH, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        LOG.warning("Universal agent config not found: %s", UA_CONFIG_PATH)
        return

    new_content = re.sub(
        r"^\[universal_agent_scheduler\].*?(?=^\[|\Z)",
        _UA_SCHEDULER_SECTION
        if features.rawstor_enabled()
        else _UA_SCHEDULER_SECTION.replace(
            "    border_agent,\n    storage_cluster,\n    storage_volume",
            "    border_agent",
        ),
        content,
        count=1,
        flags=re.DOTALL | re.MULTILINE,
    )

    if "BorderAgentCapabilityDriver" not in new_content:
        new_content = new_content.replace(
            "    LBAgentCapabilityDriver,\n",
            "    LBAgentCapabilityDriver,\n" + _UA_BORDER_DRIVER_LINE,
            1,
        )
        if "BorderAgentCapabilityDriver" not in new_content:
            LOG.warning(
                "Could not insert BorderAgentCapabilityDriver into caps_drivers in %s",
                UA_CONFIG_PATH,
            )

    if "OpaqueSecretCapabilityDriver" not in new_content:
        new_content = new_content.replace(
            "    PasswordCapabilityDriver,\n",
            _UA_OPAQUE_SECRET_DRIVER_LINE + "    PasswordCapabilityDriver,\n",
            1,
        )
        if "OpaqueSecretCapabilityDriver" not in new_content:
            LOG.warning(
                "Could not insert OpaqueSecretCapabilityDriver into caps_drivers in %s",
                UA_CONFIG_PATH,
            )

    if features.rawstor_enabled():
        new_content = _ensure_ua_driver(new_content, "StorageClusterAgentDriver")
        new_content = _ensure_section(
            new_content,
            "StorageClusterAgentDriver",
            {"meta_file": "/var/lib/exordos/exordos_core/storage_agent_meta.json"},
        )
    else:
        new_content = _ensure_ua_driver(
            new_content, "StorageClusterAgentDriver", enabled=False
        )
        new_content = re.sub(
            r"(?ms)^\[StorageClusterAgentDriver\]\n.*?(?=^\[|\Z)", "", new_content
        )

    new_content = _migrate_ua_secret_driver(new_content)

    if new_content == content:
        if os.path.exists(UA_CONFIG_PATH + ".restart-pending"):
            _restart_config_services(
                UA_CONFIG_PATH,
                ["exordos-universal-agent", "exordos-universal-scheduler"],
            )
        LOG.info("Universal agent config already up to date in %s", UA_CONFIG_PATH)
        return

    with open(UA_CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(new_content)
    LOG.info("Updated universal agent config %s", UA_CONFIG_PATH)
    _sync_config_to_data_path(new_content, UA_CONFIG_DATA_PATH)

    _restart_config_services(
        UA_CONFIG_PATH, ["exordos-universal-agent", "exordos-universal-scheduler"]
    )


# The image-defined parts of the core agent config, by section. Keep in
# sync with etc/exordos_core/core_agent.conf.j2. A key mapped to None must
# not be in its section.
_CORE_AGENT_SECTIONS: dict[str, dict[str, str | None]] = {
    "models": {
        "em_core_storage_pools": None,
        "em_core_storage_nodes": None,
        "em_core_storage_clusters": None,
        "em_core_iam_idp": "exordos_core.user_api.iam.dm.models:Idp",
        "em_core_secret_secrets": "exordos_core.secret.dm.models:Secret",
        "em_core_iam_tokens": "exordos_core.user_api.iam.dm.models:ManagedToken",
        "em_core_secret_rsa_keys": "exordos_core.secret.dm.models:RSAKey",
        "em_core_security_rules": "exordos_core.user_api.security.dm.models:Rule",
    },
    "filters": {
        "em_core_iam_idp": "project_id:12345678-c625-4fee-81d5-f691897b8142",
        # Written by earlier images. A manifest declares the project its
        # secret belongs to, and it is not the service project. Scoping the
        # capability to one project hides every other secret from the
        # agent: it keeps creating a row it cannot see and the insert
        # conflicts on the primary key forever.
        "em_core_secret_secrets": None,
    },
    # Without the transformer a secret with no value yet reports
    # `value: null` instead of dropping the field, and an element
    # consuming it renders a null secret instead of waiting.
    "resource_transformer:em_core_secret_secrets": {
        "ignore_null_attributes": "True",
        "attributes": "value",
    },
}


def _ensure_section(content: str, section: str, items: dict[str, str | None]) -> str:
    """Make `section` of an INI text hold `items` and return the new text.

    A key mapped to a value is set to it, and added at the end of the
    section when missing. A key mapped to None is removed. A missing
    section is appended to the text. The text is edited line by line
    rather than through configparser, which would drop the comments.
    """
    lines = content.splitlines(keepends=True)
    header = f"[{section}]"
    start = next(
        (i + 1 for i, line in enumerate(lines) if line.strip() == header), None
    )
    if start is None:
        body = "".join(f"{k} = {v}\n" for k, v in items.items() if v is not None)
        if not body:
            return content
        prefix = content.rstrip("\n") + "\n\n" if content.strip() else ""
        return f"{prefix}{header}\n{body}"

    end = next(
        (i for i in range(start, len(lines)) if lines[i].lstrip().startswith("[")),
        len(lines),
    )
    # Blank lines at the end separate the section from the next one, so
    # new keys go above them.
    last = end
    while last > start and not lines[last - 1].strip():
        last -= 1

    body = []
    seen = set()
    for line in lines[start:last]:
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key in items:
            seen.add(key)
            if items[key] is None:
                continue
            if value.strip() != items[key]:
                line = f"{key} = {items[key]}\n"
        body.append(line)
    if body and not body[-1].endswith("\n"):
        body[-1] += "\n"
    body += [
        f"{k} = {v}\n" for k, v in items.items() if v is not None and k not in seen
    ]
    return "".join(lines[:start] + body + lines[last:])


def _ensure_core_agent_config_current() -> None:
    """Bring the core agent config up to date with this image.

    Like the UA config, the core agent config is restored from the
    persisted copy on upgraded stands. Idempotently bring every section
    listed in _CORE_AGENT_SECTIONS to the content it declares.
    """
    try:
        with open(CORE_AGENT_CONFIG_PATH, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        LOG.warning("Core agent config not found: %s", CORE_AGENT_CONFIG_PATH)
        return

    new_content = content
    for section, items in _CORE_AGENT_SECTIONS.items():
        new_content = _ensure_section(new_content, section, items)

    if new_content == content:
        if os.path.exists(CORE_AGENT_CONFIG_PATH + ".restart-pending"):
            _restart_config_services(CORE_AGENT_CONFIG_PATH, ["ec-core-agent"])
        LOG.info("Core agent config already up to date in %s", CORE_AGENT_CONFIG_PATH)
        return

    with open(CORE_AGENT_CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(new_content)
    LOG.info("Updated core agent config %s", CORE_AGENT_CONFIG_PATH)
    _sync_config_to_data_path(new_content, CORE_AGENT_CONFIG_DATA_PATH)

    _restart_config_services(CORE_AGENT_CONFIG_PATH, ["ec-core-agent"])


def _ensure_cors_config(spec: dict[str, tp.Any]) -> None:
    """Set [user_api] cors_allowed_origins from the spec.

    The user API keeps CORS disabled while the option is empty, so a spec
    without allowed origins leaves the config untouched. The user API is
    started before ec-bootstrap runs, thus holding the stale config, and is
    restarted on changes to pick the new value up.
    """
    origins = spec.get("cors_allowed_origins")
    if not origins:
        LOG.info("No CORS allowed origins in spec")
        return

    option_line = f"cors_allowed_origins = {','.join(origins)}\n"

    try:
        with open(CORE_CONFIG_PATH, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        LOG.warning("Core config file not found: %s", CORE_CONFIG_PATH)
        return

    if re.search(r"^cors_allowed_origins\s*=", content, flags=re.MULTILINE):
        new_content = re.sub(
            r"^cors_allowed_origins\s*=.*\n",
            option_line,
            content,
            count=1,
            flags=re.MULTILINE,
        )
    elif "[user_api]\n" in content:
        new_content = content.replace(
            "[user_api]\n",
            f"[user_api]\n{option_line}",
            1,
        )
    else:
        LOG.warning("No [user_api] section found in %s", CORE_CONFIG_PATH)
        return

    if new_content == content:
        LOG.info("CORS allowed origins already up to date in %s", CORE_CONFIG_PATH)
        return

    with open(CORE_CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(new_content)
    LOG.info("Set CORS allowed origins in %s", CORE_CONFIG_PATH)
    _sync_config_to_data_path(new_content, CORE_CONFIG_DATA_PATH)

    try:
        subprocess.run(
            ["systemctl", "try-restart", "ec-user-api"],
            check=True,
        )
        LOG.info("Restarted the user API to apply the new config")
    except (OSError, subprocess.CalledProcessError) as e:
        LOG.warning("Failed to restart the user API: %s", e)


def _migrate_installed_elements_to_repo() -> None:
    """Migrate installed EM elements to repo proxy.

    Handles three cases:

    1. No EM elements and no repo elements — new installation, nothing
       to migrate, return early.
    2. Bootstrap repo or migration repo already exists — either a newer
       installation where migration wasn't needed, or migration was
       already performed, return early.
    3. EM elements exist but no bootstrap or migration repo — old
       installation that needs migration. Create the dummy migration
       repository and RepoElement records for each installed EM element.

    The operation is idempotent.
    """
    # Case 1: New installation — no EM elements, no repo elements
    em_elements = em_models.Element.objects.get_all()
    repo_elements = repo_models.RepoElement.objects.get_all()
    if not em_elements and not repo_elements:
        LOG.info("New installation detected, skipping migration")
        return

    # Case 2: Bootstrap repo or migration repo already exists
    existing_repos = repo_models.Repository.objects.get_all()
    existing_repo_names = {r.name for r in existing_repos}
    if (
        BOOTSTRAP_REPO_NAME in existing_repo_names
        or MIGRATION_REPO_NAME in existing_repo_names
    ):
        LOG.info("Bootstrap or migration repository already exists, skipping migration")
        return

    # Case 3: Old installation — EM elements exist but no bootstrap or
    # migration repo. Perform the migration.
    LOG.info("Old installation detected, migrating EM elements to repo proxy")

    _migrate_installed_elements_configs()

    repository = repo_models.Repository(
        name=MIGRATION_REPO_NAME,
        description="Dummy repository for migrating old installations"
        " without repo proxy",
        project_id=c.ZERO_UUID,
        status=repo_models.RepositoryStatus.ACTIVE.value,
        priority=0,
        refresh_rate=0,
        sync_mode=repo_models.SyncMode.LAZY.value,
        driver_spec=repo_models.DummyMigrationDriverSpec(),
    )
    repository.save()
    LOG.info("Created migration dummy repository %s", repository.uuid)

    migrated = 0
    for em_element in em_elements:
        if em_element.manifest is None:
            continue

        em_manifest = em_element.manifest

        existing = repo_models.RepoElement.objects.get_one_or_none(
            filters={"uuid": dm_filters.EQ(em_manifest.uuid)}
        )
        if existing is not None:
            continue

        manifest_dict = {
            "name": em_manifest.name,
            "version": em_manifest.version,
            "description": em_manifest.description,
            "schema_version": em_manifest.schema_version,
            "api_version": em_manifest.api_version,
            "requirements": em_manifest.requirements,
            "resources": em_manifest.resources,
            "exports": em_manifest.exports,
            "imports": em_manifest.imports,
            "openapi_spec": em_manifest.openapi_spec,
        }

        repo_element = repo_models.RepoElement(
            uuid=em_manifest.uuid,
            name=em_element.name,
            description=em_element.description,
            project_id=em_element.project_id or em_manifest.project_id,
            repository=repository,
            version=em_element.version,
            status=repo_models.RepoElementStatus.ACTIVE.value,
            installation_state=(
                repo_models.RepoElementInstallationState.INSTALLED.value
            ),
            manifest=manifest_dict,
        )
        repo_element.save()
        migrated += 1

    LOG.info("Migrated %d installed elements to repo proxy", migrated)

    public_repo = repo_models.Repository(
        name="repo.exordos.com",
        description="Public Exordos elements repository",
        project_id=c.ZERO_UUID,
        status=repo_models.RepositoryStatus.ACTIVE.value,
        priority=2048,
        refresh_rate=3600,
        sync_mode=repo_models.SyncMode.LAZY.value,
        driver_spec=repo_models.NginxDriverSpec(
            url="https://repo.exordos.com/exordos-elements/"
        ),
    )
    public_repo.save()
    LOG.info("Created public repository %s", public_repo.uuid)

    for service in (
        "exordos-repo-proxy-gservice.service",
        "exordos-universal-scheduler.service",
    ):
        LOG.info("Restarting service %s", service)
        os.system(f"sudo systemctl restart {service}")

    LOG.info("Waiting 10 seconds for services to start")
    time.sleep(10)

    migrated_elements = repo_models.RepoElement.objects.get_all(
        filters={"repository": dm_filters.EQ(repository.uuid)}
    )
    for element in migrated_elements:
        element.status = repo_models.RepoElementStatus.ACTIVE.value
        element.update(force=True)
    LOG.info("Force-updated %d migrated elements", len(migrated_elements))


def _ensure_repositories_from_spec(spec: dict[str, tp.Any]) -> None:
    """Ensure repositories from spec exist and are active.

    Accepts repository model definitions and legacy URL strings.

    Args:
        spec: Specification containing repository definitions or URLs
    """
    repositories = spec.get("repository", [])
    if isinstance(repositories, dict):
        repositories = [repositories]
    if not repositories:
        LOG.info("No repositories found in spec")
        return

    for definition in repositories:
        try:
            if isinstance(definition, dict):
                repository = repo_models.Repository.restore_from_simple_view(
                    **definition
                )
                _ensure_repository(
                    uuid=repository.uuid if "uuid" in definition else None,
                    name=repository.name,
                    description=repository.description,
                    project_id=repository.project_id,
                    status=repository.status,
                    driver_spec=repository.driver_spec,
                    priority=repository.priority,
                    refresh_rate=repository.refresh_rate,
                    sync_mode=repository.sync_mode,
                )
            else:
                repo_name = (
                    definition.replace("https://", "")
                    .replace("http://", "")
                    .replace("/", "_")
                    .replace(c.ELEMENTS_PATH, "")
                    .strip("_")
                )
                _ensure_repository(
                    name=repo_name,
                    driver_spec=repo_models.NginxDriverSpec(url=definition),
                    priority=2048,
                    refresh_rate=3600,
                    sync_mode=repo_models.SyncMode.LAZY.value,
                )
            LOG.info("Bootstrap repository is active")
        except Exception:
            LOG.exception("Failed to ensure bootstrap repository")


def _install_elements_from_spec(spec: dict[str, tp.Any]) -> None:
    """Idempotently install named elements from the connected repositories."""
    for name in spec.get("elements") or []:
        installed = repo_models.RepoElement.objects.get_all(
            filters={
                "name": dm_filters.EQ(name),
                "project_id": dm_filters.EQ(c.ZERO_UUID),
                "installation_state": dm_filters.EQ(
                    repo_models.RepoElementInstallationState.INSTALLED.value
                ),
            }
        )
        if installed:
            LOG.info("Element %s already installed, skipping", name)
            continue

        candidates = repo_models.RepoElement.objects.get_all(
            filters={
                "name": dm_filters.EQ(name),
                "project_id": dm_filters.EQ(c.ZERO_UUID),
                "status": dm_filters.In(
                    [
                        repo_models.RepoElementStatus.NEW,
                        repo_models.RepoElementStatus.AVAILABLE,
                    ]
                ),
            }
        )
        if not candidates:
            raise RuntimeError(f"Unable to find available element {name}")

        element = min(candidates, key=repo_models.element_sort_key)
        if element.status == repo_models.RepoElementStatus.NEW:
            element.status = repo_models.RepoElementStatus.AVAILABLE.value
        element.install()
        LOG.info("Requested installation of element %s (%s)", name, element.version)


def _install_element_from_bootstrap_repo(element_name: str, manifests_dir: str):
    """Idempotent element manifest installation."""
    migration_repo = repo_models.Repository.objects.get_one_or_none(
        filters={"name": dm_filters.EQ(MIGRATION_REPO_NAME)}
    )
    if migration_repo is not None:
        LOG.info(
            "Migration repository exists, skipping element %s installation",
            element_name,
        )
        return

    elements = repo_models.RepoElement.objects.get_all(
        filters={
            "name": dm_filters.EQ(element_name),
            "status": dm_filters.In(
                [
                    repo_models.RepoElementStatus.ACTIVE,
                    repo_models.RepoElementStatus.IN_PROGRESS,
                    repo_models.RepoElementStatus.ERROR,
                ]
            ),
        }
    )

    if elements:
        LOG.info("Element %s already installed, skipping", element_name)
        return

    _ensure_bootstrap_repo(manifests_dir)

    # NOTE(akremenetsky): At bootstrap stage, only bootstrap repository exists,
    # so we can use simple first-match logic by element name. Other repositories
    # are not connected yet.
    elements = repo_models.RepoElement.objects.get_all(
        filters={"name": dm_filters.EQ(element_name)}
    )
    if not elements:
        raise RuntimeError(
            f"Unable to find element {element_name} in the bootstrap repository"
        )

    element = elements[0]

    # Wait for element to be available
    attempts = 60
    while attempts > 0:
        element = repo_models.RepoElement.objects.get_one(
            filters={"uuid": dm_filters.EQ(element.uuid)}
        )
        if element.status == repo_models.RepoElementStatus.AVAILABLE:
            break
        time.sleep(0.5)
        attempts -= 1
    else:
        raise RuntimeError(f"Element {element_name} is not available")

    try:
        element.install()
    except common_exc.ValidateException:
        LOG.warning("Element %s is already installed, skipping", element_name)


def _set_defaults_vs(spec: dict[str, tp.Any]):
    """Set default values, profiles, etc."""

    tasks = [
        {"func": bootstrap_defaults.activate_profile, "args": [spec["profile"]]},
        {
            "func": bootstrap_defaults.set_core_ip_var,
            "args": [spec["stand"]["bootstraps"][0]["ports"][0]["ip"]],
        },
        {"func": bootstrap_defaults.set_core_root_disk_size_var, "args": [spec]},
        {"func": bootstrap_defaults.set_core_data_disk_size_var, "args": [spec]},
        {"func": bootstrap_defaults.set_ecosystem_endpoint_var, "args": [spec]},
        {"func": bootstrap_defaults.set_disable_telemetry_var, "args": [spec]},
        {"func": bootstrap_defaults.set_realm_uuid_var, "args": [spec]},
        {"func": bootstrap_defaults.set_realm_domain_var, "args": [spec]},
        {"func": bootstrap_defaults.set_realm_ingress_ipv4_var, "args": [spec]},
        {"func": bootstrap_defaults.set_realm_secret_var, "args": [spec]},
        {"func": bootstrap_defaults.ensure_realm_dns_domain, "args": [spec]},
        {"func": bootstrap_defaults.set_realm_access_token_var, "args": [spec]},
        {"func": bootstrap_defaults.set_realm_refresh_token_var, "args": [spec]},
        {
            "func": bootstrap_defaults.set_hs256_jwks_encryption_key_var,
            "args": [CONF["iam"].hs256_jwks_encryption_key],
        },
        {"func": bootstrap_defaults.set_iam_default_client_uuid_var, "args": [spec]},
        {"func": bootstrap_defaults.set_iam_default_client_id_var, "args": [spec]},
        {"func": bootstrap_defaults.set_iam_default_client_secret_var, "args": [spec]},
    ]

    # Perform all tasks to set default values until timeout
    timeout_at = time.monotonic() + 120
    while tasks:
        task = tasks[0]

        # Perform task
        try:
            completed = task["func"](*task["args"])
        except Exception:
            completed = False
            LOG.exception(f"Unable to complete the task {task['func'].__name__}")

        if completed:
            tasks.pop(0)
            continue

        if time.monotonic() > timeout_at:
            raise TimeoutError(f"Timeout reached to perform {task['func'].__name__}")
        time.sleep(0.5)


def main() -> None:
    # Parse config
    config.parse(sys.argv[1:])

    # Configure logging
    infra_log.configure()

    retry_on_error = CONF.retry_on_error
    engines.engine_factory.configure_postgresql_factory(CONF)

    # TODO: Temporary code for RepoProxy migration. Remove this once all
    # working installations are migrated.
    _migrate_installed_elements_to_repo()

    _ensure_ua_config_current()
    _ensure_core_agent_config_current()

    if not os.path.exists(SPEC_PATH):
        LOG.info("No spec file found at %s", SPEC_PATH)
        return

    with open(SPEC_PATH, "r", encoding="utf-8") as f:
        spec = json.load(f)

    bootstrap_defaults.save_developer_keys(spec.get("developer_keys", ""))

    while True:
        try:
            LOG.info("GC Bootstrap script")
            bootstrap_defaults.apply_startup_db(spec)
            ensure_local_ua_transport()
            bootstrap_defaults.init_secrets(
                spec,
                CONF["iam"].global_salt,
                spec["iam"]["default_client_id"],
                spec["iam"]["default_client_secret"],
            )
            bootstrap_defaults.add_core_set(spec)
            _ensure_exordos_config(spec)
            _ensure_cors_config(spec)
            _install_element_from_bootstrap_repo("core", CONF.manifests_dir)
            _install_element_from_bootstrap_repo("ecosystem_realm", CONF.manifests_dir)
            _ensure_repositories_from_spec(spec)
            bootstrap_defaults.ensure_idps(spec, CONF["iam"].global_salt)
            _set_defaults_vs(spec)
            _install_elements_from_spec(spec)
            return
        except Exception:
            LOG.exception("Unable to perform bootstrap, retrying...")
            if not retry_on_error:
                return

        time.sleep(2.0)


if __name__ == "__main__":
    main()
