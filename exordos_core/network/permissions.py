# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0.
"""HTTP authorization shared by canonical resources and creation wrappers."""

from gcl_iam import rules
from restalchemy.dm import filters

from exordos_core.network import contracts


def _ref(value):
    return getattr(value, "uuid", value)


def _require_unmanaged_node(node_uuid):
    from exordos_core.common import exceptions
    from exordos_core.compute.dm import models

    if node_uuid is None:
        return
    node = models.Node.objects.get_one(filters={"uuid": filters.EQ(node_uuid)})
    if node.node_set is not None:
        raise exceptions.ValidateException(
            err="manage replica networking through NodeSet"
        )


def _require_unmanaged_port(port_uuid):
    from exordos_core.compute.dm import models

    port = models.Port.objects.get_one(filters={"uuid": filters.EQ(port_uuid)})
    _require_unmanaged_node(_ref(port.node) or port.owner_node)


def gate_port_ownership(controller, value, stored):
    from exordos_core.compute.dm import models
    from exordos_core.user_api.network.dm import references

    if {"node", "owner_node"} & value.keys():
        _require_unmanaged_node(_ref(stored.node) or stored.owner_node)
    _require_unmanaged_node(_ref(value.get("node")))
    owner = value.get("owner_node")
    if owner is None or str(owner) == str(stored.owner_node):
        return
    references.validate_reference(stored.project_id, models.Node, owner, "owner_node")
    _require_unmanaged_node(owner)
    controller._enforcer.enforce(rules.Rule("compute", "node", "update"), do_raise=True)


def gate_address_ownership(controller, value, stored):
    from exordos_core.compute.dm import models
    from exordos_core.user_api.network.dm import references

    if {"port", "owner_port"} & value.keys():
        current = stored.port or stored.owner_port
        if current is not None:
            _require_unmanaged_port(current)
    if value.get("port") is not None:
        _require_unmanaged_port(value["port"])
    owner = value.get("owner_port")
    if owner is None or str(owner) == str(stored.owner_port):
        return
    references.validate_reference(stored.project_id, models.Port, owner, "owner_port")
    _require_unmanaged_port(owner)
    enforce_network(controller, "port", "update")


def enforce_network(controller, resource, action):
    return controller._enforcer.enforce(
        rules.Rule("network", resource, action), do_raise=True
    )


def gate_explicit_address(controller, value, project_id):
    address = value.get("target_ipv4")
    if address is None:
        return
    if value.get("network") is None and value.get("subnet") is None:
        # Authorize automatic placement against the allocated subnet before commit.
        return
    subnet = contracts.resolve_subnet(
        project_id,
        subnet=value.get("subnet"),
        network=value.get("network"),
        address=address,
        floating=False,
    )
    if str(subnet.project_id) != str(project_id):
        enforce_network(controller, "address", "explicit_address")


def gate_allocated_private_address(controller, port, session):
    if port.target_ipv4 is None:
        return
    from exordos_core.compute.dm import models

    subnet = models.Subnet.objects.get_one(
        filters={"uuid": filters.EQ(getattr(port.subnet, "uuid", port.subnet))},
        session=session,
    )
    if subnet.project_id != port.project_id:
        enforce_network(controller, "address", "explicit_address")


def gate_default_network(controller, value, project_id):
    if value.get("node_type", "VM") != "VM":
        return
    request = value.get("default_network")
    if request == {}:
        return
    request = request or {}
    gate_explicit_address(controller, request, project_id)
    if request.get("auto_floating_ip"):
        enforce_network(controller, "address", "create")


_NETWORK_LINKS = {
    suffix.replace(".", "_"): f"$core.{suffix}"
    for suffix in (
        "compute.nodes",
        "compute.sets",
        "network.networks",
        "network.subnets",
        "network.ports",
        "network.port_security_groups",
        "network.catalog.addresses",
        "network.catalog.proxy_services",
        "network.catalog.security_groups",
        "network.catalog.security_group_rules",
    )
}


def _network_manifest(link, value, *, rendered):
    from exordos_core.common import exceptions

    # Resource.kind drops named parents and joins components with underscores.
    parts = link.split(".")
    if parts[0] != "$core":
        return False
    kind = "_".join(part for part in parts[1:] if not part.startswith("$"))
    if kind not in _NETWORK_LINKS:
        return False
    if link != _NETWORK_LINKS[kind]:
        raise exceptions.ValidateException(err="invalid Core resource prefix")
    if not isinstance(value, dict):
        raise exceptions.ValidateException(err="manifest resource must be an object")
    if link == "$core.network.ports":
        contracts.validate_inline_fields(value, contracts.PORT_CREATE_FIELDS, "Port")
    field = {
        "$core.network.networks": "driver_spec",
        "$core.network.catalog.proxy_services": "destination",
    }.get(link)
    if field and field in value and not isinstance(value[field], dict):
        if rendered or not str(value[field]).startswith(("$", 'f"')):
            raise exceptions.ValidateException(err=f"{field} must be an object")
    return True


def _validate_manifest_project(value):
    from exordos_core.common import constants
    from exordos_core.common import exceptions

    if "project_id" in value and str(value["project_id"]) != str(
        constants.EM_PROJECT_ID
    ):
        raise exceptions.ValidateException(err="manifest project must match Core agent")


def validate_manifest_network(link, value):
    """Check the rendered target before handing it to the database agent."""
    from exordos_core.common import exceptions
    from exordos_core.compute.dm import models

    if not _network_manifest(link, value, rendered=True):
        return
    _validate_manifest_project(value)
    if link == "$core.network.networks":
        if "driver_state" in value:
            raise exceptions.ValidateException(err="driver_state is allocated by Core")
        models.Network.validate_overlay_spec(value.get("driver_spec") or {})
    if link == "$core.network.catalog.proxy_services":
        destination = value.get("destination") or {}
        if destination.get("kind") != "node":
            raise exceptions.ValidateException(
                err="use the proxy API for custom destinations"
            )
        network = models.Network.objects.get_one_or_none(
            filters={"uuid": filters.EQ(value.get("network"))}
        )
        if network is not None and network.access != "private":
            raise exceptions.ValidateException(
                err="use the proxy API for public networks"
            )


def authorize_manifest_network(link, value):
    """Enforce extra IAM actions while the submitting request is available."""
    from restalchemy.common import contexts

    if not _network_manifest(link, value, rendered=False):
        return
    if not str(value.get("project_id")).startswith(("$", 'f"')):
        _validate_manifest_project(value)

    try:
        iam = getattr(contexts.get_context(), "iam_context", None)
    except contexts.ContextIsNotExistsInStorage:
        return
    if iam is None:
        return

    def require(resource, action):
        iam.enforcer.enforce(rules.Rule("network", resource, action), do_raise=True)

    if link in ("$core.compute.nodes", "$core.compute.sets"):
        network = value.get("default_network") or {}
        if not isinstance(network, dict) or network.get("auto_floating_ip"):
            require("address", "create")
        if not isinstance(network, dict) or network.get("target_ipv4"):
            require("address", "explicit_address")
    elif (
        link == "$core.network.networks" and value.get("access", "private") != "private"
    ):
        require("network", "share")
        require("proxy_service", "custom_destination")
    elif link == "$core.network.catalog.addresses":
        require("address", "create")
        if value.get("address") is not None:
            require("address", "explicit_address")
    elif link == "$core.network.ports" and value.get("target_ipv4") is not None:
        require("address", "explicit_address")
    elif link == "$core.network.subnets":
        # Placement and proxy membership can change before async apply.
        if (value.get("shared_pool") and value.get("placeable", True)) or (
            value.get("placeable") and "shared_pool" not in value
        ):
            require("proxy_service", "custom_destination")
        if "floating_pool" in value or "default_floating_pool" in value:
            require("subnet", "floating_pool")
    elif link == "$core.network.catalog.proxy_services":
        require("proxy_service", "custom_destination")
