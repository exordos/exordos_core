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

from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch
import uuid as sys_uuid

from gcl_sdk.agents.universal.drivers import pool as ua_pool
from gcl_sdk.agents.universal.drivers import rawstor_specs

from exordos_core.storage.builders import cluster as cluster_builder
from exordos_core.storage.dm import models


def _cluster(**overrides):
    kwargs = dict(
        uuid=sys_uuid.uuid4(),
        name="cluster1",
        driver_spec=ua_pool.RawstorStorageClusterDriverSpec(
            endpoint="mds://core:7776/",
        ),
        status=ua_pool.MachinePoolStatus.DISABLED.value,
    )
    kwargs.update(overrides)
    return models.Cluster(**kwargs)


class TestStorageClusterBuilderService:
    def test_prepare_iteration_filters_by_this_builder(self):
        builder_uuid = sys_uuid.uuid4()
        service = cluster_builder.StorageClusterBuilderService.__new__(
            cluster_builder.StorageClusterBuilderService
        )
        service._service_spec = type("Spec", (), {"uuid": builder_uuid})()

        with (
            patch.object(models.StorageCluster, "_get_engine"),
            patch.object(cluster_builder.volumes, "sync_targets") as sync,
        ):
            context = service.prepare_iteration()

        assert context == {"clause_filters": {"builder": builder_uuid}}
        sync.assert_called_once_with(builder_uuid)

    def test_actualize_outdated_instance_syncs_capacity_and_status(self):
        service = cluster_builder.StorageClusterBuilderService.__new__(
            cluster_builder.StorageClusterBuilderService
        )

        pool = ua_pool.ThinStoragePool(
            name="default", pool_type="rawstor", capacity_usable=50
        )
        current = _cluster(status=ua_pool.MachinePoolStatus.DISABLED.value)
        actual = models.AgentStorageCluster(
            uuid=current.uuid,
            driver_spec=ua_pool.RawstorStorageClusterAgentSpec(
                endpoint="mds://core:7776/"
            ),
            status="ACTIVE",
            storage_pools=[pool],
        )
        service._agent_clusters = {current.uuid: actual}
        service.actualize_outdated_instance(current, actual)

        assert current.status == ua_pool.MachinePoolStatus.ACTIVE.value
        assert current.storage_pools == [pool]


def test_ready_ost_is_added_to_topology_only_for_its_current_configuration():
    service = cluster_builder.StorageClusterBuilderService.__new__(
        cluster_builder.StorageClusterBuilderService
    )
    current = models.Node(
        uuid=sys_uuid.uuid4(),
        name="ost",
        cluster=sys_uuid.uuid4(),
        driver_spec=rawstor_specs.RawstorNodeDriverSpec(
            endpoint="ost://host:7778",
            failure_domain_path="server",
            location="file:///data/ost",
            bind_address="0.0.0.0:7778",
        ),
        agent=sys_uuid.uuid4(),
    )
    actual = models.Node.restore_from_simple_view(**current.dump_to_simple_view())
    actual.status = "ACTIVE"
    actual.driver_spec.endpoint = "ost://host:7777"
    with (
        patch.object(models.Node, "update"),
        patch.object(models.StorageCluster, "objects"),
        patch.object(cluster_builder.state, "sync_cluster") as sync,
    ):
        service.actualize_outdated_instance(current, actual)
        assert current.status == "IN_PROGRESS"
        actual.driver_spec.endpoint = current.driver_spec.endpoint
        service.actualize_outdated_instance(current, actual)
        assert current.status == "ACTIVE"
        assert sync.call_count == 2


def test_cluster_stays_in_progress_until_agent_applies_current_spec():
    service = cluster_builder.StorageClusterBuilderService.__new__(
        cluster_builder.StorageClusterBuilderService
    )
    current = _cluster(status="IN_PROGRESS")
    actual = models.AgentStorageCluster(
        uuid=current.uuid,
        driver_spec=ua_pool.RawstorStorageClusterAgentSpec(endpoint="mds://core:7776/"),
        status="ACTIVE",
    )
    service._agent_clusters = {
        current.uuid: models.AgentStorageCluster(
            uuid=current.uuid,
            driver_spec=ua_pool.RawstorStorageClusterAgentSpec(
                endpoint="mds://different:7776/"
            ),
        )
    }
    service.actualize_outdated_instance(current, actual)
    assert current.status == "IN_PROGRESS"


def test_cluster_status_compares_enriched_agent_snapshot():
    service = cluster_builder.StorageClusterBuilderService.__new__(
        cluster_builder.StorageClusterBuilderService
    )
    current = _cluster(status="IN_PROGRESS")
    spec = ua_pool.RawstorStorageClusterAgentSpec(endpoint="mds://core:7776/")
    value = current.dump_to_simple_view()
    value.update(status="ACTIVE", driver_spec=spec.dump_to_simple_view())
    actual = models.AgentStorageCluster.from_ua_resource(SimpleNamespace(value=value))
    service._agent_clusters = {
        current.uuid: models.AgentStorageCluster(uuid=current.uuid, driver_spec=spec)
    }
    service.actualize_outdated_instance(current, actual)
    assert current.status == "ACTIVE"
    spec.nodes = {
        str(sys_uuid.uuid4()): {
            "endpoint": "ost://host:7777",
            "failure_domain_path": "server",
        }
    }
    service.actualize_outdated_instance(current, actual)
    assert current.status == "IN_PROGRESS"


def test_domain_change_waits_for_ost_to_apply_registration_settings():
    identifier, cluster, agent = sys_uuid.uuid4(), sys_uuid.uuid4(), sys_uuid.uuid4()

    def node(path):
        return models.Node(
            uuid=identifier,
            name="ost",
            cluster=cluster,
            agent=agent,
            status="ACTIVE",
            driver_spec=ua_pool.rawstor_specs.RawstorNodeDriverSpec(
                endpoint="ost://host:7777",
                bind_address="host:7777",
                location="file:///data/ost",
                failure_domain_path=path,
            ),
        )

    current, actual = node("rack/host"), node("rack/old-host")
    service = cluster_builder.StorageClusterBuilderService.__new__(
        cluster_builder.StorageClusterBuilderService
    )
    with (
        patch.object(current, "update"),
        patch.object(
            models.StorageCluster,
            "objects",
            MagicMock(get_one=MagicMock(return_value=MagicMock())),
        ),
        patch.object(cluster_builder.state, "sync_cluster"),
    ):
        service.actualize_outdated_instance(current, actual)
    assert current.status == "IN_PROGRESS"


def test_ost_deletion_does_not_depend_on_mds_topology():
    service = cluster_builder.StorageClusterBuilderService.__new__(
        cluster_builder.StorageClusterBuilderService
    )
    service._instance_model = models.Node
    resource = SimpleNamespace(kind="storage_node", uuid=sys_uuid.uuid4(), value={})
    assert service.can_delete_instance_resource(resource)


def test_core_cluster_serialization_keeps_public_spec_without_database_reads():
    cluster = _cluster()
    with (
        patch.object(models.StorageNode, "objects") as nodes,
        patch.object(models.StoragePool, "objects") as policies,
    ):
        resource = cluster.to_ua_resource()
    assert resource.value["driver_spec"] == {
        "kind": "rawstor",
        "endpoint": "mds://core:7776/",
    }
    assert cluster.driver_spec.dump_to_simple_view() == resource.value["driver_spec"]
    nodes.get_all.assert_not_called()
    policies.get_all.assert_not_called()


def test_agent_payloads_are_batched_and_do_not_query_during_serialization():
    clusters = [_cluster(), _cluster()]
    nodes = [
        models.StorageNode(
            uuid=sys_uuid.uuid4(),
            name=f"ost-{i}",
            cluster=cluster.uuid,
            driver_spec=rawstor_specs.RawstorNodeDriverSpec(
                endpoint=f"ost://10.0.0.{i + 1}:7777",
                failure_domain_path=f"server-{i}",
            ),
        )
        for i, cluster in enumerate(clusters)
    ]
    policies = [
        models.StoragePool(
            uuid=sys_uuid.uuid4(),
            name=f"policy-{i}",
            cluster=cluster.uuid,
            driver_spec=rawstor_specs.RawstorPoolDriverSpec(),
        )
        for i, cluster in enumerate(clusters)
    ]
    with (
        patch.object(models.StorageNode, "objects", MagicMock()) as node_collection,
        patch.object(models.StoragePool, "objects", MagicMock()) as policy_collection,
    ):
        node_collection.get_all.return_value = nodes
        policy_collection.get_all.return_value = policies
        payloads = cluster_builder.state.load_agent_clusters(clusters)
        for i, cluster in enumerate(clusters):
            payload = payloads[cluster.uuid]
            assert isinstance(payload, models.AgentStorageCluster)
            assert set(payload.driver_spec.nodes) == {str(nodes[i].uuid)}
            assert set(payload.driver_spec.pools) == {str(policies[i].uuid)}
            assert payload.to_ua_resource().hash == payload.to_ua_resource().hash
            assert "nodes" not in cluster.driver_spec.dump_to_simple_view()
        node_collection.get_all.assert_called_once()
        policy_collection.get_all.assert_called_once()


def test_builder_loads_one_snapshot_for_repeated_resource_creation():
    service = cluster_builder.StorageClusterBuilderService.__new__(
        cluster_builder.StorageClusterBuilderService
    )
    service._instance_model = models.Cluster
    service._service_spec = SimpleNamespace(uuid=sys_uuid.uuid4())
    clusters = [_cluster(), _cluster()]

    def reconcile():
        for cluster in clusters:
            service._agent_clusters[cluster.uuid].to_ua_resource()
            service._agent_clusters[cluster.uuid].to_ua_resource()

    with (
        patch.object(models.StorageCluster, "_get_engine"),
        patch.object(models.Cluster, "objects", MagicMock()) as cluster_collection,
        patch.object(models.StorageNode, "objects", MagicMock()) as node_collection,
        patch.object(models.StoragePool, "objects", MagicMock()) as policy_collection,
        patch.object(
            cluster_builder.sdk_builder.CollectionUniversalBuilderService,
            "_model_iteration",
            side_effect=reconcile,
        ),
    ):
        cluster_collection.get_all.return_value = clusters
        node_collection.get_all.return_value = []
        policy_collection.get_all.return_value = []
        service._model_iteration()
        cluster_collection.get_all.assert_called_once()
        node_collection.get_all.assert_called_once()
        policy_collection.get_all.assert_called_once()
