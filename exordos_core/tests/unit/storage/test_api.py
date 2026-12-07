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

import types
from unittest import mock
from urllib import parse
import uuid as sys_uuid

from gcl_sdk.agents.universal.drivers import pool
import pytest
from restalchemy.storage import exceptions as storage_exc

from exordos_core.storage.dm import models
from exordos_core.user_api.storage.api import controllers


@pytest.fixture(autouse=True)
def empty_host_inventory(monkeypatch):
    monkeypatch.setattr(
        controllers.ua_models.UniversalAgent,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
    )
    monkeypatch.setattr(
        models.StorageNode,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
    )


def _spec(port=7776, core="core"):
    return {
        "kind": "rawstor",
        "endpoint": f"mds://{core}:{port}/",
    }


def _cluster(spec):
    return models.StorageCluster(
        uuid=sys_uuid.uuid4(),
        name="storage",
        driver_spec=pool.RawstorStorageClusterDriverSpec(
            **{k: v for k, v in spec.items() if k != "kind"}
        ),
    )


def _validate(spec, clusters, exclude_uuid=None, resources=()):
    controller = controllers.StorageClustersController.__new__(
        controllers.StorageClustersController
    )
    with (
        mock.patch.object(
            controllers.ua_models.TargetResource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=resources)),
        ),
        mock.patch.object(
            controllers.ua_models.Resource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
        mock.patch.object(
            models.StorageCluster,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=clusters)),
        ),
    ):
        controller._validate_driver_spec_uniqueness({"driver_spec": spec}, exclude_uuid)


def test_rejects_duplicate_mds_port_even_with_another_core_hostname():
    with pytest.raises(storage_exc.ConflictRecords):
        _validate(_spec(core="10.20.0.2"), [_cluster(_spec())])


def test_accepts_distinct_mds_ports():
    _validate(_spec(7778), [_cluster(_spec())])


def test_update_excludes_its_own_endpoints():
    cluster = _cluster(_spec())
    _validate(_spec(), [cluster], cluster.uuid)


def test_update_cannot_move_existing_disks_to_another_mds():
    cluster = _cluster(_spec())
    with pytest.raises(storage_exc.ConflictRecords):
        _validate(_spec(7778), [cluster], cluster.uuid)


@pytest.mark.parametrize(
    "field,value",
    [
        ("endpoint", "ost://core:7776"),
        ("endpoint", "mds://core/"),
        ("ost_endpoint", "file:///data"),
        ("endpoint", "mds://core:65536/"),
        ("ost_endpoint", "ost://host:not-a-port"),
    ],
)
def test_invalid_endpoint_returns_validation_error(field, value):
    spec = _spec()
    spec[field] = value
    with pytest.raises(controllers.InvalidRawstorEndpoint) as error:
        _validate(spec, [])
    assert error.value.code == 400


@pytest.mark.parametrize(
    "field,value",
    [
        ("ost_endpoint", "ost://host:7777"),
        ("location", "file:///data"),
        ("nodes", {}),
        ("pools", {}),
        ("managed", True),
        ("tier", "HOT"),
        ("ephemeral", False),
    ],
)
def test_cluster_rejects_node_and_pool_settings(field, value):
    spec = _spec()
    spec[field] = value
    with pytest.raises(
        controllers.InvalidRawstorEndpoint, match="configure nodes and pools separately"
    ):
        _validate(spec, [])


@pytest.mark.parametrize(
    "resource_type",
    [controllers.ua_models.TargetResource, controllers.ua_models.Resource],
)
def test_pool_removal_rejects_pending_and_actual_disks(resource_type):
    cluster = _cluster(_spec())
    pool_uuid = sys_uuid.uuid4()
    with (
        mock.patch.object(
            controllers.compute_models.MachineVolume,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
        mock.patch.object(
            controllers.ua_models.TargetResource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
        mock.patch.object(
            controllers.ua_models.Resource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
    ):
        resource_type.objects.get_all.return_value = [
            types.SimpleNamespace(value={"storage_pool": str(pool_uuid)})
        ]
        with pytest.raises(storage_exc.ConflictRecords):
            controllers._require_no_disks(cluster, pool_uuid)


def test_node_endpoint_update_preserves_explicit_bind_address():
    controller = controllers.StorageNodesController.__new__(
        controllers.StorageNodesController
    )
    previous = types.SimpleNamespace(
        agent=sys_uuid.uuid4(),
        driver_spec=types.SimpleNamespace(
            endpoint="ost://host:7777",
            bind_address="127.0.0.1:7777",
            location="file:///data/ost",
        ),
    )
    with (
        mock.patch.object(controller, "get", return_value=previous),
        mock.patch.object(controllers.ClusterMemberController, "update") as update,
    ):
        controller.update(
            sys_uuid.uuid4(), driver_spec={"endpoint": "ost://HOST:7777/"}
        )
    assert update.call_args.kwargs["driver_spec"] == {"endpoint": "ost://host:7777"}
    assert "status" not in update.call_args.kwargs


def test_in_use_pool_policy_cannot_be_changed():
    existing = models.StoragePool(
        name="persistent",
        cluster=sys_uuid.uuid4(),
        driver_spec=controllers.ua_pool.rawstor_specs.RawstorPoolDriverSpec(),
    )
    data = existing.dump_to_simple_view()
    data["driver_spec"]["mirrors"] = 3
    controller = controllers.StoragePoolsController.__new__(
        controllers.StoragePoolsController
    )
    with mock.patch.object(
        controllers,
        "_require_no_disks",
        side_effect=storage_exc.ConflictRecords(model="StoragePool", msg="in use"),
    ) as guard:
        with pytest.raises(storage_exc.ConflictRecords):
            controller.validate_member(data, _cluster(_spec()), existing)
    assert guard.call_args.args[1] == existing.uuid


def test_removed_cluster_port_remains_reserved_until_resources_disappear():
    resource = types.SimpleNamespace(
        uuid=sys_uuid.uuid4(), value={"driver_spec": _spec()}
    )
    with pytest.raises(storage_exc.ConflictRecords):
        _validate(_spec(), [], resources=[resource])
    _validate(_spec(7778), [], resources=[resource])
    _validate(_spec(), [], exclude_uuid=resource.uuid, resources=[resource])


@pytest.mark.parametrize(
    "endpoint,expected",
    [
        ("ost://10.0.0.1:7777", "10.0.0.1:7777"),
        ("ost://ost.example:7777", "ost.example:7777"),
        ("ost://[::1]:7777", "[::1]:7777"),
    ],
)
def test_default_bind_uses_advertised_ip(endpoint, expected):
    assert controllers._default_bind_address(parse.urlparse(endpoint)) == expected


@pytest.mark.parametrize("endpoint", ["ost://0.0.0.0:7777", "ost://[::]:7777"])
def test_non_specific_endpoint_requires_explicit_bind(endpoint):
    with pytest.raises(controllers.InvalidRawstorEndpoint):
        controllers._default_bind_address(parse.urlparse(endpoint))


@pytest.mark.parametrize(
    "controller_type,policy",
    [
        (controllers.StorageNodesController, "storage_node"),
        (controllers.StoragePoolsController, "storage_pool"),
    ],
)
def test_member_permissions_use_their_own_policy(controller_type, policy):
    controller = controller_type.__new__(controller_type)
    controller._enforcer = mock.MagicMock()
    controller._enforce("update")
    controller._enforcer.enforce.assert_called_once()
    call = controller._enforcer.enforce.call_args
    assert str(call.args[0]) == f"storage.{policy}.update"
    assert call.kwargs == {"do_raise": True}


@pytest.mark.parametrize("scheme", ["mds", "ost"])
@pytest.mark.parametrize("userinfo", [":secret@", "@", "user@", "user:secret@"])
def test_endpoint_rejects_all_userinfo(scheme, userinfo):
    with pytest.raises(controllers.InvalidRawstorEndpoint):
        controllers._validate_endpoint(f"{scheme}://{userinfo}host:7777", scheme)


@pytest.mark.parametrize("agent", [None, sys_uuid.uuid4()])
def test_endpoint_update_only_reconciles_managed_nodes(agent):
    controller = controllers.StorageNodesController.__new__(
        controllers.StorageNodesController
    )
    previous = types.SimpleNamespace(
        agent=agent,
        driver_spec=types.SimpleNamespace(
            endpoint="ost://old:7777", bind_address="old:7777", location="file:///data"
        ),
    )
    with (
        mock.patch.object(controller, "get", return_value=previous),
        mock.patch.object(controllers.ClusterMemberController, "update") as update,
    ):
        controller.update(sys_uuid.uuid4(), driver_spec={"endpoint": "ost://new:7777"})
    if agent is None:
        assert "status" not in update.call_args.kwargs
    else:
        assert update.call_args.kwargs["status"] == "IN_PROGRESS"


@pytest.mark.parametrize("kind", [None, "", "unknown", [], {}])
@pytest.mark.parametrize("has_cluster", [False, True])
def test_invalid_cluster_kind_is_validation_error(kind, has_cluster):
    spec = {"endpoint": "mds://other:7778/"}
    if kind is not None:
        spec["kind"] = kind
    with pytest.raises(controllers.InvalidRawstorEndpoint):
        _validate(spec, [_cluster(_spec())] if has_cluster else [])


@pytest.mark.parametrize(
    "endpoint",
    [
        "mds://0.0.0.0:7776",
        "mds://[::]:7776",
        "ost://0.0.0.0:7777",
        "ost://[2001:db8::1]:7777",
    ],
)
def test_advertised_endpoint_rejects_wildcards_and_unsupported_ipv6(endpoint):
    with pytest.raises(controllers.InvalidRawstorEndpoint):
        controllers._validate_endpoint(endpoint, parse.urlparse(endpoint).scheme)


def test_endpoint_dns_identity_is_canonical():
    first = "ost://OST.EXAMPLE.:7777"
    second = "ost://ost.example:7777"
    assert controllers._endpoint_identity(first) == controllers._endpoint_identity(
        second
    )
    assert controllers._canonical_endpoint(parse.urlparse(first)) == second


@pytest.mark.parametrize("value", [None, [], "rawstor", 42, True])
def test_driver_spec_outer_type_is_validated(value):
    with pytest.raises(controllers.InvalidRawstorEndpoint):
        _validate(value, [])


@pytest.mark.parametrize("data", [{}, {"cluster": None}, {"cluster": "invalid"}])
def test_missing_or_invalid_cluster_is_validated(data):
    with pytest.raises(controllers.InvalidRawstorEndpoint):
        controllers._cluster_uuid(data)


def test_missing_node_endpoint_is_validated_before_model_access():
    api = controllers.StorageNodesController.__new__(controllers.StorageNodesController)
    with pytest.raises(controllers.InvalidRawstorEndpoint):
        api.create(cluster=sys_uuid.uuid4(), driver_spec={"kind": "rawstor"})


def test_cluster_uuid_remains_reserved_when_port_changes():
    identifier = sys_uuid.uuid4()
    api = controllers.StorageClustersController.__new__(
        controllers.StorageClustersController
    )
    resource = types.SimpleNamespace(uuid=identifier, value={"driver_spec": _spec()})
    with (
        mock.patch.object(
            models.StorageCluster,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
        mock.patch.object(
            controllers.ua_models.TargetResource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[resource])),
        ),
        mock.patch.object(
            controllers.ua_models.Resource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
        pytest.raises(storage_exc.ConflictRecords, match="UUID"),
    ):
        api._validate_driver_spec_uniqueness(
            {"uuid": identifier, "driver_spec": _spec(7778)}
        )


def test_core_hosted_mds_and_ost_reserve_each_others_ports(monkeypatch):
    host = sys_uuid.uuid4()
    agent = types.SimpleNamespace(
        uuid=sys_uuid.uuid4(),
        node=host,
        list_capabilities=["storage_cluster", "storage_node"],
    )
    monkeypatch.setattr(
        controllers.ua_models.UniversalAgent,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[agent])),
    )
    monkeypatch.setattr(
        models.StorageCluster,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[_cluster(_spec())])),
    )
    for model in (controllers.ua_models.TargetResource, controllers.ua_models.Resource):
        monkeypatch.setattr(
            model, "objects", mock.MagicMock(get_all=mock.MagicMock(return_value=[]))
        )
    with pytest.raises(storage_exc.ConflictRecords, match="MDS"):
        controllers._check_core_ost_port(agent, "0.0.0.0:7776")
    node = models.StorageNode(
        name="ost",
        cluster=sys_uuid.uuid4(),
        agent=agent.uuid,
        driver_spec=pool.rawstor_specs.RawstorNodeDriverSpec(
            endpoint="ost://core:7777",
            bind_address="0.0.0.0:7777",
            failure_domain_path="host",
        ),
    )
    monkeypatch.setattr(
        models.StorageNode,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[node])),
    )
    with pytest.raises(storage_exc.ConflictRecords, match="OST"):
        controllers._check_core_mds_port(7777)


def test_missing_previous_agent_does_not_release_backing_resources(monkeypatch):
    host, identifier = sys_uuid.uuid4(), sys_uuid.uuid4()
    agent = types.SimpleNamespace(
        uuid=identifier, node=host, list_capabilities=["storage_node"]
    )
    previous = models.StorageNode(
        name="old",
        cluster=sys_uuid.uuid4(),
        agent=sys_uuid.uuid4(),
        driver_spec=pool.rawstor_specs.RawstorNodeDriverSpec(
            endpoint="ost://old:7777",
            location="file:///data/old",
            bind_address="0.0.0.0:7777",
            failure_domain_path="host",
        ),
    )
    monkeypatch.setattr(
        controllers.ua_models.UniversalAgent,
        "objects",
        mock.MagicMock(
            get_one=mock.MagicMock(return_value=agent),
            get_all=mock.MagicMock(return_value=[]),
        ),
    )
    monkeypatch.setattr(
        models.StorageNode,
        "objects",
        mock.MagicMock(get_all=mock.MagicMock(return_value=[previous])),
    )
    api = controllers.StorageNodesController.__new__(controllers.StorageNodesController)
    with pytest.raises(storage_exc.ConflictRecords, match="unresolved agent"):
        api.validate_member(
            {
                "name": "replacement",
                "agent": identifier,
                "driver_spec": {
                    "kind": "rawstor",
                    "endpoint": "ost://new:7777",
                    "location": "file:///data/new",
                    "bind_address": "0.0.0.0:7777",
                    "failure_domain_path": "host",
                },
            },
            types.SimpleNamespace(uuid=sys_uuid.uuid4()),
        )


@pytest.mark.parametrize("endpoint", ["mds://core:7776", "mds://core:7776/"])
def test_mds_endpoint_is_stored_in_the_form_the_agent_reports(endpoint):
    kwargs = {"driver_spec": {"kind": "rawstor", "endpoint": endpoint}}
    controller = controllers.StorageClustersController.__new__(
        controllers.StorageClustersController
    )
    with (
        mock.patch.object(
            controllers.ua_models.TargetResource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
        mock.patch.object(
            controllers.ua_models.Resource,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
        mock.patch.object(
            models.StorageCluster,
            "objects",
            mock.MagicMock(get_all=mock.MagicMock(return_value=[])),
        ),
    ):
        controller._validate_driver_spec_uniqueness(kwargs)
    stored = kwargs["driver_spec"]["endpoint"]
    # RawstorStorageClusterDriver.configure() binds MDS to the endpoint's
    # netloc and restore() reports it back as mds://<netloc>/, so the
    # storage_cluster target hash only settles for this exact spelling.
    assert stored == f"mds://{parse.urlparse(endpoint).netloc}/"


def test_registered_endpoint_spelling_without_slash_is_not_a_change():
    cluster = _cluster({"kind": "rawstor", "endpoint": "mds://core:7776"})
    _validate(_spec(), [cluster], exclude_uuid=cluster.uuid)
