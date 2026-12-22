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

from unittest import mock
import uuid

from gcl_sdk.agents.universal.drivers import pool
from gcl_sdk.agents.universal.drivers import rawstor_specs
from gcl_sdk.paas.services import builder as paas_builder
import pytest

from exordos_core.storage.builders import cluster as builder_module
from exordos_core.storage.dm import models


@pytest.fixture(autouse=True)
def pending_workload_credentials(monkeypatch):
    monkeypatch.setattr(
        builder_module.tls, "bundle", lambda *args: {"service": {}, "control": {}}
    )


def cluster():
    return models.Cluster(
        uuid=uuid.uuid4(),
        name="storage",
        agent=uuid.uuid4(),
        driver_spec=pool.RawstorStorageClusterDriverSpec(endpoint="mds://core:7776/"),
    )


def service():
    return builder_module.StorageClusterBuilderService(
        uuid=uuid.uuid4(), orch_client=mock.MagicMock()
    )


def test_prepare_iteration_refreshes_storage_credentials():
    builder = service()
    with (
        mock.patch.object(models.StorageCluster, "_get_engine"),
        mock.patch.object(builder_module.tls, "refresh_storage_credentials") as refresh,
        mock.patch.object(builder_module.tls, "prune_unused_certificates"),
    ):
        assert builder.prepare_iteration() == {
            "clause_filters": {"builder": builder.ua_service_spec.uuid}
        }
    refresh.assert_called_once_with(builder.ua_service_spec.uuid)


@pytest.mark.parametrize(
    "kind,resource_cluster,expected",
    [
        ("storage_node", None, False),
        ("storage_node", "other", True),
        ("storage_cluster", None, True),
    ],
)
def test_deleted_cluster_waits_for_its_osts_to_stop(kind, resource_cluster, expected):
    instance = cluster()
    resource = mock.MagicMock(value={"cluster": str(resource_cluster or instance.uuid)})
    # Only storage_node resources of this cluster hold MDS back.
    objects = mock.MagicMock()
    objects.get_all.side_effect = lambda filters: (
        [resource] if filters["kind"].value == kind else []
    )
    with (
        mock.patch.object(models.ua_models.TargetResource, "objects", objects),
        mock.patch.object(models.ua_models.Resource, "objects", objects),
    ):
        assert instance.is_ready_to_delete() is expected


def test_deleted_cluster_is_ready_without_osts():
    objects = mock.MagicMock()
    objects.get_all.return_value = []
    with (
        mock.patch.object(models.ua_models.TargetResource, "objects", objects),
        mock.patch.object(models.ua_models.Resource, "objects", objects),
    ):
        assert cluster().is_ready_to_delete()


def test_cluster_payload_is_pure_and_separate():
    instance = cluster()
    initial_status = instance.status
    with (
        mock.patch.object(models.StorageNode, "objects", mock.MagicMock()) as nodes,
        mock.patch.object(models.StoragePool, "objects", mock.MagicMock()) as policies,
        mock.patch.object(instance, "update") as update,
    ):
        nodes.get_all.return_value = []
        policies.get_all.return_value = []
        (payload,) = service().create_paas_objects(instance)
    assert payload.get_resource_kind() == "storage_cluster"
    assert payload.uuid == instance.uuid
    assert payload.schedule_to_ua_agent() == instance.agent
    assert payload.driver_spec.nodes == {}
    assert instance.status == initial_status
    update.assert_not_called()
    assert instance.driver_spec.dump_to_simple_view() == {
        "kind": "rawstor",
        "endpoint": "mds://core:7776/",
    }


def test_node_payload_contains_mds_without_changing_public_spec():
    owner = cluster()
    node = models.Node(
        uuid=uuid.uuid4(),
        name="ost",
        cluster=owner.uuid,
        agent=uuid.uuid4(),
        driver_spec=rawstor_specs.RawstorNodeDriverSpec(
            endpoint="ost://host:7777", failure_domain_path="server"
        ),
    )
    with mock.patch.object(
        models.StorageCluster, "objects", mock.MagicMock()
    ) as objects:
        objects.get_one.return_value = owner
        (payload,) = service().create_paas_objects(node)
    assert isinstance(payload, models.AgentStorageNode)
    assert payload.driver_spec.mds == owner.driver_spec.endpoint
    assert payload.schedule_to_ua_agent() == node.agent
    assert "mds" not in node.driver_spec.dump_to_simple_view()
    assert "mds" not in node.to_ua_resource().value["driver_spec"]


@pytest.mark.parametrize("same", [False, True])
def test_reports_preserve_desired_input(same):
    instance = cluster()
    instance.status = "IN_PROGRESS"
    target = models.AgentStorageCluster(
        uuid=instance.uuid,
        driver_spec=pool.RawstorStorageClusterAgentSpec(endpoint="mds://core:7776/"),
    )
    actual = models.AgentStorageCluster(
        uuid=instance.uuid,
        status="ACTIVE",
        capacity_info={"total": 42},
        storage_pools=[
            pool.ThinStoragePool(name="pool", pool_type="rawstor", capacity_usable=42)
        ],
        driver_spec=pool.RawstorStorageClusterAgentSpec(
            endpoint="mds://core:7776/" if same else "mds://old:7776/"
        ),
    )
    collection = paas_builder.PaaSCollection(
        paas_objects=(paas_builder.PaaSResourcePair(target, actual),)
    )
    builder = service()
    with mock.patch.object(
        builder, "actualize_paas_objects", return_value=[target]
    ) as rebuild:
        builder.actualize_paas_objects_source_data_plane(instance, collection)
    assert instance.status == ("ACTIVE" if same else "IN_PROGRESS")
    assert instance.capacity_info == actual.capacity_info
    assert instance.storage_pools == actual.storage_pools
    assert instance.driver_spec.endpoint == "mds://core:7776/"
    rebuild.assert_called_once_with(instance, collection)


def test_missing_report_preserves_status():
    instance = cluster()
    instance.status = "ERROR"
    builder = service()
    desired = models.AgentStorageCluster(
        uuid=instance.uuid,
        driver_spec=pool.RawstorStorageClusterAgentSpec(endpoint="mds://core:7776/"),
    )
    collection = paas_builder.PaaSCollection(
        paas_objects=(paas_builder.PaaSResourcePair(desired, None),)
    )
    with mock.patch.object(builder, "actualize_paas_objects", return_value=[desired]):
        builder.actualize_paas_objects_source_data_plane(instance, collection)
    assert instance.status == "ERROR"
