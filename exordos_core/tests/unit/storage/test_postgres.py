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

"""Optional PostgreSQL integration: migrations, topology and shared admission.

Set EXORDOS_STORAGE_TEST_DB to a dedicated PostgreSQL administrator DSN.
Each run creates and drops its own database, leaving other databases untouched.
"""

import contextlib
import importlib.util
import json
import os
import pathlib
import subprocess
import time
import types
from unittest import mock
import uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import pool as sdk_pool
from gcl_sdk.agents.universal.drivers import rawstor_specs
import psycopg
from psycopg import sql
import pytest
from restalchemy.common import contexts
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import engines

from exordos_core.common import constants as cc
from exordos_core.compute.dm import models as compute
from exordos_core.storage.builders import cluster as cluster_builder
from exordos_core.storage.dm import models
from exordos_core.storage.scheduler import select
from exordos_core.storage.scheduler import service
from exordos_core.user_api.storage.api import controllers

ROOT = pathlib.Path(__file__).resolve().parents[4]
DSN = os.environ.get("EXORDOS_STORAGE_TEST_DB")
pytestmark = pytest.mark.skipif(
    not DSN, reason="Requires dedicated PostgreSQL test server"
)


def migration(filename):
    spec = importlib.util.spec_from_file_location(
        "storage_test_migration", ROOT / "migrations" / filename
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def storage_control_credentials(monkeypatch):
    """Keep storage SQL tests independent of certificate issuance and delivery."""
    from gcl_sdk.agents.universal.drivers import rawstor_tls

    from exordos_core.storage import tls

    @contextlib.contextmanager
    def bindings(_):
        import rawstor

        yield rawstor

    monkeypatch.setattr(tls, "credential", lambda *args: {})
    monkeypatch.setattr(tls, "bundle", lambda *args: {"service": {}, "control": {}})
    monkeypatch.setattr(tls, "prune_unused_certificates", lambda *args: None)
    monkeypatch.setattr(rawstor_tls, "temporary_bindings", bindings)


@pytest.fixture
def empty_database():
    name = "storage_test_" + uuid.uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(
                sql.Identifier(name)
            )
        )
    uri = DSN.rsplit("/", 1)[0] + "/" + name
    try:
        engines.engine_factory.configure_factory(db_url=uri)
        yield uri
    finally:
        engines.engine_factory.destroy_engine()
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def database(empty_database):
    uri = empty_database
    import gcl_sdk.migrations as sdk_migrations
    from restalchemy.storage.sql import migrations

    engine = migrations.MigrationEngine(
        str(pathlib.Path(sdk_migrations.__file__).parent)
    )
    engine.apply_migration(engine.get_latest_migration())
    with psycopg.connect(uri) as connection:
        for statement in migration("0000-squashed-current-7f2e4a.py").SCHEMA_STATEMENTS:
            if statement.startswith("CREATE TABLE public.compute_machine_volumes"):
                connection.execute(statement)
                connection.execute(
                    "ALTER TABLE compute_machine_volumes ADD PRIMARY KEY(uuid)"
                )
        connection.execute(
            "ALTER TABLE compute_machine_volumes ADD tier varchar(16) DEFAULT 'WARM', ADD ephemeral boolean DEFAULT true, ADD storage_pool varchar(255)"
        )
        migration("0018-rawstor-storage-0b42fe.py").migration_step.upgrade(connection)
        migration("0019-managed-ost-compute-68ba8e2d.py").migration_step.upgrade(
            connection
        )
    return uri


def controller(cls):
    result = cls.__new__(cls)
    result._enforcer = mock.MagicMock()
    result._enforcer.enforce.return_value = True
    result._ctx_project_id = None
    result._req = mock.MagicMock()
    result._autovalues = {}
    result._autofilters = {}
    return result


@pytest.fixture
def builder():
    return cluster_builder.StorageClusterBuilderService(
        uuid=uuid.uuid4(), orch_client=mock.MagicMock()
    )


def target_for(instance, kind):
    return ua_models.TargetResource.objects.get_one(
        filters={"uuid": instance.uuid, "kind": kind}
    )


def agent_report(target, **fields):
    report = ua_models.Resource.from_value(
        value={**target.value, "status": "ACTIVE", **fields},
        kind=target.kind,
        target_fields=target.value.keys(),
    )
    report.agent = target.agent
    return report


def assign_cluster(cluster, builder):
    agent = ua_models.UniversalAgent(
        uuid=uuid.uuid4(),
        node=uuid.uuid4(),
        name="core-storage-agent",
        capabilities={"capabilities": ["storage_cluster"]},
        facts={"facts": []},
    )
    agent.insert()
    cluster.agent = agent.uuid
    cluster.builder = builder.ua_service_spec.uuid
    cluster.update()


@pytest.mark.parametrize("typed_spec", [False, True])
def test_clusters_nodes_pools_and_shared_pending_budget(database, builder, typed_spec):
    cluster_api = controller(controllers.StorageClustersController)
    node_api = controller(controllers.StorageNodesController)
    pool_api = controller(controllers.StoragePoolsController)
    cluster = cluster_api.create(
        name="cluster1",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    assert cluster.driver_spec.dump_to_simple_view() == {
        "kind": "rawstor",
        "endpoint": "mds://core:7776/",
    }
    assert ua_models.TargetResource.objects.get_all() == []
    assign_cluster(cluster, builder)
    builder._iteration()
    initial_target = target_for(cluster, "storage_cluster")
    initial_spec = initial_target.value["driver_spec"]
    assert {p["name"] for p in initial_spec["pools"].values()} == {
        "cluster1-persistent",
        "cluster1-ephemeral",
    }
    assert "witness_endpoint" not in initial_spec
    assert len(initial_spec["pools"]) == 2
    assert initial_spec["nodes"] == {}
    agents = []
    for index in range(2):
        agent = ua_models.UniversalAgent(
            uuid=uuid.uuid4(),
            node=uuid.uuid4(),
            name=f"ost-agent{index}",
            capabilities={"capabilities": ["storage_node"]},
            facts={"facts": []},
        )
        agent.insert()
        agents.append(agent)
    first = node_api.create(
        name="ost1",
        agent=agents[0].uuid,
        cluster=cluster.uuid,
        driver_spec=(
            rawstor_specs.RawstorNodeDriverSpec(
                endpoint="ost://10.0.0.1:7777",
                failure_domain_path="dc1/row1/rack1/host1",
            )
            if typed_spec
            else {
                "kind": "rawstor",
                "endpoint": "ost://10.0.0.1:7777",
                "failure_domain_path": "dc1/row1/rack1/host1",
            }
        ),
    )
    assert first.driver_spec.bind_address == "10.0.0.1:7777"
    second = node_api.create(
        name="ost2",
        driver_spec={
            "kind": "rawstor",
            "endpoint": "ost://10.0.0.2:7777",
            "failure_domain_path": "dc1/row1/rack2/host2",
        },
        agent=agents[1].uuid,
        cluster=cluster.uuid,
    )
    builder._iteration()
    assert target_for(cluster, "storage_cluster").value["driver_spec"]["nodes"] == {}
    for node in (first, second):
        node.status = "ACTIVE"
        node.update()
    builder._iteration()
    assert set(
        target_for(cluster, "storage_cluster").value["driver_spec"]["nodes"]
    ) == {
        str(first.uuid),
        str(second.uuid),
    }
    node_api.update(
        second.uuid,
        driver_spec={
            "kind": "rawstor",
            "failure_domain_path": "dc1/row1/rack3/host2",
        },
    )
    cluster = cluster_api.get(uuid=cluster.uuid)
    updated_node = node_api.get(uuid=second.uuid)
    assert updated_node.status == "IN_PROGRESS"
    builder._iteration()
    assert (
        str(second.uuid)
        not in target_for(cluster, "storage_cluster").value["driver_spec"]["nodes"]
    )
    updated_node.status = "ACTIVE"
    updated_node.update()
    builder._iteration()
    ready_target = target_for(cluster, "storage_cluster")
    assert ready_target.hash != initial_target.hash
    assert (
        ready_target.value["driver_spec"]["nodes"][str(second.uuid)][
            "failure_domain_path"
        ]
        == "dc1/row1/rack3/host2"
    )
    reported = models.AgentStorageCluster.from_ua_resource(ready_target)
    assert isinstance(reported, models.AgentStorageCluster)
    assert "nodes" not in cluster.driver_spec.dump_to_simple_view()
    policies = models.StoragePool.objects.get_all()
    persistent = next(p for p in policies if not p.ephemeral)
    pool_api.update(
        persistent.uuid, driver_spec={"kind": "rawstor", "failure_domain": "rack"}
    )
    cluster = cluster_api.get(uuid=cluster.uuid)
    builder._iteration()
    updated_target = target_for(cluster, "storage_cluster")
    assert updated_target.hash != ready_target.hash
    assert (
        updated_target.value["driver_spec"]["pools"][str(persistent.uuid)][
            "failure_domain"
        ]
        == "rack"
    )
    with contexts.Context().session_manager():
        inventory = [
            {
                "uuid": str(n.uuid),
                "failure_domain_path": n.driver_spec.failure_domain_path,
                "available": 100 << 30,
            }
            for n in (first, second)
        ]
        cluster.capacity_info = {
            "nodes": inventory,
            "objects": {},
            "reported_at": time.time(),
        }
        cluster.storage_pools = [
            sdk_pool.ThinStoragePool(
                uuid=p.uuid,
                name=p.name,
                pool_type="rawstor",
                tier=p.tier,
                ephemeral=p.ephemeral,
                driver_spec=rawstor_specs.RawstorPoolDriverSpec(
                    mirrors=p.driver_spec.mirrors,
                    failure_domain=p.driver_spec.failure_domain,
                ),
                capacity_usable=100,
            )
            for p in policies
        ]
        cluster.status = "ACTIVE"
        cluster.agent = uuid.uuid4()
        cluster.save()
        with mock.patch.object(select, "_active_clusters", return_value=[cluster]):
            before = {
                p.ephemeral: p.available
                for p, _ in select.collect_storage_pool_candidates([])
            }
            assert before == {False: 100, True: 200}
            staged = {str(cluster.uuid): {str(uuid.uuid4()): 20 << 30}}
            reserved = {
                p.ephemeral: p.available
                for p, _ in select.collect_storage_pool_candidates([], staged)
            }
            assert reserved == {False: 80, True: 160}
            cluster.capacity_info["reported_at"] = time.time() - 61
            assert select.collect_storage_pool_candidates([]) == []
            cluster.capacity_info["reported_at"] = time.time()
            volume = compute.MachineVolume(
                uuid=uuid.uuid4(),
                project_id=uuid.uuid4(),
                name="v",
                size=20,
                storage_pool=str(persistent.uuid),
                storage_backend="rawstor",
            )
            volume.insert()
            after = {
                p.ephemeral: p.available
                for p, _ in select.collect_storage_pool_candidates([])
            }
            assert after == {False: 80, True: 160}
            from restalchemy.storage import exceptions

            with pytest.raises(exceptions.ConflictRecords):
                pool_api.delete(persistent.uuid)
            with pytest.raises(exceptions.ConflictRecords):
                node_api.delete(first.uuid)
            # Agent observes the object: pending admission no longer charges it twice.
            cluster.capacity_info["objects"][str(volume.uuid)] = 20 << 30
            for node in inventory:
                node["available"] = 80 << 30
            observed = {
                p.ephemeral: p.available
                for p, _ in select.collect_storage_pool_candidates([])
            }
            assert observed == after

            # Rejected growth stays in MachineVolume but must not block other disks.
            volume.storage_location = cluster.driver_spec.endpoint
            volume.update()
            volume.size = 1000
            volume.status = "ERROR"
            volume.update()

            def available():
                return {
                    p.ephemeral: p.available
                    for p, _ in select.collect_storage_pool_candidates([])
                }

            assert available() == observed
            # Admitted growth is charged until the next inventory catches up.
            volume.size = 30
            volume.update()
            models.Volume.sync_disk(volume, admitted=True)
            assert available() == {False: 70, True: 140}
            volume.delete()
        from restalchemy.storage import exceptions

        with mock.patch.dict(
            "sys.modules",
            rawstor=mock.MagicMock(
                Location=mock.MagicMock(
                    side_effect=[
                        mock.MagicMock(objects=mock.MagicMock(return_value=[])),
                        mock.MagicMock(objects=mock.MagicMock(return_value=[object()])),
                    ]
                )
            ),
        ):
            with pytest.raises(exceptions.ConflictRecords):
                cluster_api.delete(cluster.uuid)
        assert len(models.StorageNode.objects.get_all()) == 2
        assert cluster_api.get(uuid=cluster.uuid)
        with mock.patch.dict(
            "sys.modules",
            rawstor=mock.MagicMock(
                Location=mock.MagicMock(
                    return_value=mock.MagicMock(objects=mock.MagicMock(return_value=[]))
                )
            ),
        ):
            cluster_api.delete(cluster.uuid)
        assert models.StorageNode.objects.get_all() == []
        assert models.StoragePool.objects.get_all() == []
        assert models.StorageCluster.objects.get_all() == []


def test_storage_schema_upgrade_and_downgrade_preserve_local_volumes(database):
    volume_uuid = uuid.uuid4()
    with contexts.Context().session_manager():
        compute.MachineVolume(
            uuid=volume_uuid,
            project_id=uuid.uuid4(),
            name="local",
            size=10,
            storage_pool="default",
        ).insert()
    with psycopg.connect(database) as connection:
        migration("0019-managed-ost-compute-68ba8e2d.py").migration_step.downgrade(
            connection
        )
        step = migration("0018-rawstor-storage-0b42fe.py").migration_step
        step.downgrade(connection)
        for table in ("storage_clusters", "storage_nodes", "storage_pools"):
            assert connection.execute(
                "SELECT to_regclass(%s)", (table,)
            ).fetchone() == (None,)
        connection.execute(
            "UPDATE compute_machine_volumes SET updated_at='2000-01-01' WHERE uuid=%s",
            (volume_uuid,),
        )
        step.upgrade(connection)
        assert connection.execute(
            "SELECT updated_at > '2000-01-01', storage_backend FROM compute_machine_volumes WHERE uuid=%s",
            (volume_uuid,),
        ).fetchone() == (True, "local")
        cluster_uuid = uuid.uuid4()
        connection.execute(
            "INSERT INTO storage_clusters (uuid,name,description,driver_spec,status) "
            "VALUES (%s,'cluster','',%s::jsonb,'DISABLED')",
            (
                cluster_uuid,
                json.dumps({"kind": "rawstor", "endpoint": "mds://core:7776/"}),
            ),
        )
        node_uuid = uuid.uuid4()
        connection.execute(
            "INSERT INTO storage_nodes (uuid,name,cluster,driver_spec) "
            "VALUES (%s,'ost',%s,%s::jsonb)",
            (
                node_uuid,
                cluster_uuid,
                json.dumps({"kind": "rawstor", "endpoint": "ost://host:7777"}),
            ),
        )
        assert connection.execute(
            "SELECT agent,builder,status FROM storage_nodes"
        ).fetchone() == (None, None, "NEW")
        assert connection.execute(
            "SELECT capacity_info,storage_pools FROM storage_clusters"
        ).fetchone() == ({}, [])
        step.downgrade(connection)
        assert connection.execute(
            "SELECT storage_pool FROM compute_machine_volumes WHERE uuid=%s",
            (volume_uuid,),
        ).fetchone() == ("default",)


@pytest.mark.parametrize(
    "previous_head",
    [
        None,
        "0004-add-opaque-secrets-362f6d21.py",
        "0013-realm-scoped-dns-5bd99b.py",
    ],
)
def test_full_migration_graph_applies_from_empty_database(
    empty_database, previous_head
):
    import gcl_sdk.migrations as sdk_migrations
    from restalchemy.storage.sql import migrations

    for path in (pathlib.Path(sdk_migrations.__file__).parent, ROOT / "migrations"):
        engine = migrations.MigrationEngine(str(path))
        if path == ROOT / "migrations" and previous_head:
            engine.apply_migration(previous_head)
        engine.apply_migration(engine.get_latest_migration())
    with psycopg.connect(empty_database) as connection:
        tables = {
            r[0]
            for r in connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public'"
            )
        }
        assert {
            "storage_clusters",
            "storage_nodes",
            "storage_pools",
            "secret_secrets",
            "storage_secrets",
        } <= tables


def test_managed_ost_registration_settings_and_ordered_cluster_shutdown(
    database, tmp_path, monkeypatch, builder
):
    from gcl_sdk.agents.universal.drivers import rawstor_node

    monkeypatch.setattr(
        controllers.storage_capacity,
        "OST_BACKING_ROOTS",
        (*controllers.storage_capacity.OST_BACKING_ROOTS, str(tmp_path)),
    )
    monkeypatch.setattr(
        rawstor_node,
        "_prepare_file_backing",
        lambda path: pathlib.Path(path).mkdir(exist_ok=True),
    )

    from gcl_sdk.agents.universal.drivers import rawstor_tls

    monkeypatch.setattr(rawstor_tls, "install", lambda *args: (tmp_path / "tls", False))
    monkeypatch.setattr(rawstor_tls, "service_environment", lambda _: "")
    monkeypatch.setattr(rawstor_tls, "reload_if_changed", lambda *args: None)
    monkeypatch.setattr(rawstor_tls, "remove", lambda *args: None)

    cluster_api = controller(controllers.StorageClustersController)
    node_api = controller(controllers.StorageNodesController)
    driver = rawstor_node.StorageNodeAgentDriver(meta_file=str(tmp_path / "meta.json"))
    driver.start()
    with (
        mock.patch.object(rawstor_node, "OST_UNIT_DIR", tmp_path / "units"),
        mock.patch.object(rawstor_node, "OST_CONFIG_DIR", tmp_path / "config"),
    ):
        cluster = cluster_api.create(
            name="cluster",
            driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
        )
        agent = ua_models.UniversalAgent(
            uuid=uuid.uuid4(),
            node=uuid.uuid4(),
            name="storage-agent",
            capabilities={"capabilities": ["storage_node"]},
            facts={"facts": []},
        )
        agent.insert()
        node = node_api.create(
            name="ost",
            cluster=cluster.uuid,
            agent=agent.uuid,
            driver_spec={
                "kind": "rawstor",
                "endpoint": "ost://10.0.0.1:7777",
                "location": f"file://{tmp_path}/data",
                "failure_domain_path": "dc/row/rack/server",
            },
        )
        assert node.status == "NEW"
        assign_cluster(cluster, builder)
        node.builder = builder.ua_service_spec.uuid
        node.update()
        builder._iteration()
        assert (
            target_for(cluster, "storage_cluster").value["driver_spec"]["nodes"] == {}
        )
        desired = target_for(node, "storage_node")
        assert desired.agent == node.agent
        assert desired.master == node.uuid
        assert desired.value["driver_spec"]["mds"] == cluster.driver_spec.endpoint
        parent = target_for(node, "storage_node_instance")
        assert parent.agent is None and "mds" not in parent.value["driver_spec"]
        with (
            mock.patch.object(
                rawstor_node.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0),
            ),
            mock.patch("rawstor.Location"),
        ):
            actual = driver.create(desired)
        assert actual.hash == desired.hash  # Real CP/DP serialization contract.
        assert actual.status == "ACTIVE"
        actual.agent = agent.uuid
        actual.insert()
        driver.finalize()
        builder._iteration()
        from restalchemy.storage import exceptions

        with pytest.raises(exceptions.ConflictRecords, match="OST endpoint"):
            node_api.update(node.uuid, driver_spec={"endpoint": "ost://10.0.0.2:7777"})
        assert (
            node_api.get(uuid=node.uuid).driver_spec.endpoint == "ost://10.0.0.1:7777"
        )
        assert node_api.get(uuid=node.uuid).status == "ACTIVE"
        builder._iteration()
        mds_target = target_for(cluster, "storage_cluster")
        assert str(node.uuid) in mds_target.value["driver_spec"]["nodes"]
        node_api.update(
            node.uuid, driver_spec={"failure_domain_path": "dc/row/rack/updated"}
        )
        builder._iteration()
        desired = target_for(node, "storage_node")
        assert desired.hash != actual.hash
        stale = agent_report(
            desired, driver_spec=actual.value["driver_spec"], description="late report"
        )
        stale.update(force=True)
        builder._iteration()
        assert node_api.get(uuid=node.uuid).status == "IN_PROGRESS"
        assert (
            str(node.uuid)
            not in target_for(cluster, "storage_cluster").value["driver_spec"]["nodes"]
        )
        agent_report(desired).update(force=True)
        builder._iteration()
        builder._iteration()
        mds_target = target_for(cluster, "storage_cluster")
        assert (
            mds_target.value["driver_spec"]["nodes"][str(node.uuid)][
                "failure_domain_path"
            ]
            == "dc/row/rack/updated"
        )
        stable_node = node_api.get(uuid=node.uuid).updated_at
        mds_actual = agent_report(mds_target)
        mds_actual.insert()
        builder._iteration()
        stable_cluster = cluster_api.get(uuid=cluster.uuid).updated_at
        builder._iteration()
        assert node_api.get(uuid=node.uuid).updated_at == stable_node
        assert cluster_api.get(uuid=cluster.uuid).updated_at == stable_cluster
        # The API removes desired membership, while the OST stays alive.
        with mock.patch("rawstor.Location") as location:
            location.return_value.objects.return_value = iter([])
            node_api.delete(node.uuid)
        cluster = cluster_api.get(uuid=cluster.uuid)
        builder._iteration()
        removed = target_for(cluster, "storage_cluster")
        assert str(node.uuid) not in removed.value["driver_spec"]["nodes"]
        assert not ua_models.TargetResource.objects.get_all(filters={"uuid": node.uuid})

        with pytest.raises(exceptions.ConflictRecords):
            node_api.create(
                name="replacement",
                cluster=cluster.uuid,
                agent=agent.uuid,
                driver_spec={
                    "kind": "rawstor",
                    "endpoint": node.driver_spec.endpoint,
                    "failure_domain_path": "server",
                },
            )
        cluster_api.delete(cluster.uuid)  # Accepted while the host is still stopping.
        assert models.StorageCluster.objects.get_all() == []
        agent_report(removed).update(force=True)
        builder._iteration()
        # MDS keeps running until the host acknowledges stopping the OST.
        assert ua_models.TargetResource.objects.get_all(filters={"uuid": cluster.uuid})
        backing = tmp_path / "data"
        backing.mkdir(exist_ok=True)
        (backing / "keep").write_text("data")
        with (
            mock.patch.object(rawstor_node.subprocess, "run") as run,
            mock.patch("rawstor.Location"),
        ):
            driver.delete(desired)
        assert [
            "systemctl",
            "disable",
            "--now",
            f"rawstor-ost@{node.uuid}.service",
        ] in [c.args[0] for c in run.call_args_list]
        assert not (tmp_path / "units" / f"rawstor-ost@{node.uuid}.service").exists()
        assert (backing / "keep").read_text() == "data"
        actual.delete()  # Host acknowledges deletion through the status API.
        with pytest.raises(exceptions.RecordNotFound):
            node_api.create(
                name="replacement",
                cluster=cluster.uuid,
                agent=agent.uuid,
                driver_spec={
                    "kind": "rawstor",
                    "endpoint": node.driver_spec.endpoint,
                    "failure_domain_path": "server",
                },
            )
        builder._iteration()
        assert not ua_models.TargetResource.objects.get_all(
            filters={"uuid": cluster.uuid}
        )
        driver.finalize()


def test_cluster_metadata_update_does_not_request_an_mds_reconcile(database, builder):
    cluster_api = controller(controllers.StorageClustersController)
    cluster = cluster_api.create(
        name="cluster",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    assign_cluster(cluster, builder)
    builder._iteration()
    target = target_for(cluster, "storage_cluster")
    agent_report(target).insert()
    builder._iteration()
    updated = cluster_api.update(cluster.uuid, description="updated description")
    builder._iteration()
    assert cluster_api.get(uuid=cluster.uuid).status == "ACTIVE"
    assert target_for(cluster, "storage_cluster").hash == target.hash
    assert updated.status == "ACTIVE"
    assert updated.driver_spec.dump_to_simple_view() == {
        "kind": "rawstor",
        "endpoint": "mds://core:7776/",
    }


def test_default_names_and_partial_cluster_spec(database):
    cluster_api = controller(controllers.StorageClustersController)
    pool_api = controller(controllers.StoragePoolsController)
    with contexts.Context().session_manager():
        cluster = cluster_api.create(
            driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"}
        )
        assert cluster.name == ""
        updated = cluster_api.update(
            cluster.uuid, driver_spec={"endpoint": "mds://core:7776/"}
        )
        assert updated.driver_spec.KIND == "rawstor"
        created = pool_api.create(
            cluster=cluster.uuid,
            tier="HOT",
            ephemeral=False,
            driver_spec={
                "kind": "rawstor",
                "mirrors": 2,
                "failure_domain": "server",
            },
        )
        assert created.name == ""
        long_cluster = cluster_api.create(
            name="a" * 255,
            driver_spec={"kind": "rawstor", "endpoint": "mds://core:7778/"},
        )
        assert all(
            len(p.name) <= 255
            for p in models.StoragePool.objects.get_all(
                filters={"cluster": dm_filters.EQ(long_cluster.uuid)}
            )
        )


def test_ready_ost_membership_survives_a_capacity_report(database, builder):
    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="storage",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    assign_cluster(cluster, builder)
    builder._iteration()
    initial = target_for(cluster, "storage_cluster")
    node = models.StorageNode(
        cluster=cluster.uuid,
        name="ready",
        status="ACTIVE",
        driver_spec=rawstor_specs.RawstorNodeDriverSpec(
            endpoint="ost://10.0.0.1:7777", failure_domain_path="server"
        ),
    )
    node.insert()
    builder._iteration()
    target = target_for(cluster, "storage_cluster")
    assert target.hash != initial.hash
    assert str(node.uuid) in target.value["driver_spec"]["nodes"]
    actual = agent_report(initial, capacity_info={"total": 42})
    actual.insert()
    builder._iteration()
    assert target_for(cluster, "storage_cluster").hash == target.hash
    saved = api.get(uuid=cluster.uuid)
    assert saved.status == "IN_PROGRESS" and saved.capacity_info == {"total": 42}
    agent_report(target).update(force=True)
    builder._iteration()
    assert api.get(uuid=cluster.uuid).status == "ACTIVE"


@pytest.fixture
def managed_database(empty_database):
    import gcl_sdk.migrations as sdk_migrations
    from restalchemy.storage.sql import migrations

    from exordos_core.storage import managed
    from exordos_core.vs.dm import models as vs

    sdk_engine = migrations.MigrationEngine(
        str(pathlib.Path(sdk_migrations.__file__).parent)
    )
    sdk_engine.apply_migration(sdk_engine.get_latest_migration())
    engine = migrations.MigrationEngine(str(ROOT / "migrations"))
    engine.apply_migration(engine.get_latest_migration())
    with contexts.Context().session_manager():
        vs.Variable(
            uuid=managed.IMAGE_VARIABLE,
            project_id=cc.EM_PROJECT_ID,
            name="rawstor_ost_image",
            setter=vs.SelectorVariableSetter(),
            value="urn:images:018ddff6-52cf-4cb9-ae73-889f47b02bb5",
        ).insert()
    return empty_database


def test_delete_before_builder_snapshot_leaves_no_vms(managed_database, builder):
    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="early",
        nodes=1,
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    assign_cluster(cluster, builder)
    scheduler = service.StorageClusterSchedulerService()
    scheduler._iteration()
    api.delete(cluster.uuid)
    builder._iteration()
    scheduler._iteration()
    assert not compute.Node.objects.get_all()
    assert not compute.Volume.objects.get_all()
    assert not ua_models.NodeEncryptionKey.objects.get_all()


def test_managed_sql_failure_isolated_per_cluster(managed_database, builder):
    api = controller(controllers.StorageClustersController)
    for port, name in enumerate(("before", "bad", "after"), start=7776):
        cluster = api.create(
            name=name,
            nodes=1,
            driver_spec={"kind": "rawstor", "endpoint": f"mds://core:{port}/"},
        )
        assign_cluster(cluster, builder)
    builder._iteration()
    with psycopg.connect(managed_database) as connection:
        connection.execute(
            "ALTER TABLE nodes ADD CONSTRAINT force_bad CHECK (name <> 'bad-ost-1')"
        )
    scheduler = service.StorageClusterSchedulerService()
    scheduler._iteration()
    assert {node.name for node in compute.Node.objects.get_all()} == {
        "before-ost-1",
        "after-ost-1",
    }
    with psycopg.connect(managed_database) as connection:
        connection.execute("ALTER TABLE nodes DROP CONSTRAINT force_bad")
    scheduler._iteration()
    assert len(compute.Node.objects.get_all()) == 3


def test_managed_ost_vm_creation_and_drained_cleanup_use_real_models(managed_database):
    from exordos_core.storage import managed

    with contexts.Context().session_manager():
        cluster = models.StorageCluster(
            name="managed",
            nodes=2,
            size=30,
            cpu=4,
            ram=4096,
            driver_spec=sdk_pool.RawstorStorageClusterDriverSpec(
                endpoint="mds://core:7776/"
            ),
        )
        cluster.insert()
        with models.StorageCluster._get_engine().session_manager() as session:
            with pytest.raises(ValueError, match="Delete managed OST clusters"):
                migration(
                    "0019-managed-ost-compute-68ba8e2d.py"
                ).migration_step.downgrade(session)
        managed.reconcile(cluster)
        nodes = compute.Node.objects.get_all()
        assert len(nodes) == 2
        assert all(node.project_id == cc.EM_HIDDEN_PROJECT_ID for node in nodes)
        assert all(node.cores == 4 and node.ram == 4096 for node in nodes)
        volumes = compute.Volume.objects.get_all()
        assert len(volumes) == 4
        assert all(v.project_id == cc.EM_HIDDEN_PROJECT_ID for v in volumes)
        assert len(ua_models.NodeEncryptionKey.objects.get_all()) == 2
        assert not models.StorageNode.objects.get_all()
        for index, node in enumerate(nodes):
            node.default_network = {"ipv4": f"10.100.0.{20 + index}"}
            node.update()
            ua_models.UniversalAgent(
                uuid=node.uuid,
                node=node.uuid,
                name=node.name,
                status="ACTIVE",
                capabilities={"capabilities": ["guest_machine", "storage_node"]},
            ).insert()
        managed.reconcile(cluster)
        managed.reconcile(cluster)
        osts = models.StorageNode.objects.get_all()
        assert len(osts) == 2
        assert all(
            ost.driver_spec.location == f"lvm://rawstor-{ost.uuid}" for ost in osts
        )
        assert len(compute.Node.objects.get_all()) == 2
        for ost in osts:
            ost.delete()
        # The builder retires the VMs once the cluster row is gone and drained.
        deleted = models.Cluster.objects.get_one(
            filters={"uuid": dm_filters.EQ(cluster.uuid)}
        ).to_ua_resource()
        service = cluster_builder.StorageClusterBuilderService(
            uuid=uuid.uuid4(), orch_client=mock.MagicMock()
        )
        service._instance_model = models.Cluster
        service.pre_delete_instance_resource(deleted)
        assert not compute.Node.objects.get_all()
        assert not compute.Volume.objects.get_all()


def test_cluster_error_status_roundtrips(database):
    with contexts.Context().session_manager():
        cluster = models.StorageCluster(
            name="failed",
            driver_spec=sdk_pool.RawstorStorageClusterDriverSpec(
                endpoint="mds://core:7776/"
            ),
        )
        cluster.insert()
        cluster.status = "ERROR"
        cluster.update()
    with contexts.Context().session_manager():
        assert (
            models.StorageCluster.objects.get_one(
                filters={"uuid": dm_filters.EQ(cluster.uuid)}
            ).status
            == "ERROR"
        )


def test_idle_assignment_savepoint_rolls_back_partial_writes(database, monkeypatch):

    from exordos_core.compute.scheduler import service
    from exordos_core.compute.scheduler.driver import base

    scheduler = service.SchedulerService([], [], [], [])
    local = sdk_pool.ThinStoragePool(name="local", pool_type="dir", capacity_usable=10)
    pool = base.MachinePoolBundle(
        pool=compute.MachinePool(
            name="pool",
            storage_pools=[local],
            driver_spec=sdk_pool.ExordosLocalHyperDriverSpec(
                connection_uri="test:///default", node=uuid.uuid4()
            ),
        ),
        volumes=[],
    )
    with contexts.Context().session_manager() as session:
        session.execute("CREATE TABLE idle_assignment_probe (uuid uuid PRIMARY KEY)")
        nodes = []
        for _ in range(2):
            identifier = uuid.uuid4()
            node = types.SimpleNamespace(
                uuid=identifier, node_type="VM", status="NEW", target_power_state="ON"
            )
            node.save = lambda identifier=identifier: session.execute(
                "INSERT INTO idle_assignment_probe VALUES (%s)", (str(identifier),)
            )
            nodes.append(
                base.NodeBundle(
                    node,
                    [
                        compute.Volume(
                            uuid=uuid.uuid4(),
                            project_id=uuid.uuid4(),
                            size=6,
                        )
                    ],
                )
            )
        machine = types.SimpleNamespace(
            uuid=uuid.uuid4(),
            pool=pool.pool.uuid,
            machine_type="VM",
            node=None,
            status="ACTIVE",
            target_power_state="OFF",
        )
        attempts = []

        def save_machine():
            session.execute(
                "INSERT INTO idle_assignment_probe VALUES (%s)", (str(machine.uuid),)
            )
            attempts.append(None)
            if len(attempts) == 1:
                raise RuntimeError("machine persistence failed")

        machine.save = save_machine
        monkeypatch.setattr(scheduler, "_get_unscheduled_nodes", lambda: nodes)
        monkeypatch.setattr(
            scheduler, "_get_idle_machines", lambda: [base.MachineBundle(machine, [])]
        )
        monkeypatch.setattr(select, "_active_clusters", lambda: [])
        scheduler._schedule_on_existing_machines([pool])
        with session.execute("SELECT uuid FROM idle_assignment_probe") as cursor:
            persisted = {str(row["uuid"]) for row in cursor.fetchall()}
        assert persisted == {str(nodes[1].node.uuid), str(machine.uuid)}
        assert nodes[0].node.status == "NEW"
        assert local.capacity_provisioned == 6


@pytest.mark.parametrize("failed_save", ["machine", "volume"])
def test_new_vm_assignment_savepoint_rolls_back_partial_writes(
    database, monkeypatch, failed_save
):

    from exordos_core.compute.scheduler import service
    from exordos_core.compute.scheduler.driver import base

    scheduler = service.SchedulerService([], [], [], [])
    local = sdk_pool.ThinStoragePool(name="local", pool_type="dir", capacity_usable=10)
    pool = base.MachinePoolBundle(
        pool=compute.MachinePool(
            name="pool",
            storage_pools=[local],
            avail_cores=8,
            avail_ram=8192,
            driver_spec=sdk_pool.ExordosLocalHyperDriverSpec(
                connection_uri="test:///default", node=uuid.uuid4()
            ),
        ),
        volumes=[],
    )
    monkeypatch.setattr(select, "_active_clusters", lambda: [])
    with contexts.Context().session_manager() as session:
        session.execute(
            "CREATE TABLE new_vm_assignment_probe (kind text, uuid uuid, PRIMARY KEY(kind, uuid))"
        )
        fail = [True]
        volume_writes = []

        def save(kind, identifier):
            session.execute(
                "INSERT INTO new_vm_assignment_probe VALUES (%s, %s)",
                (kind, str(identifier)),
            )
            if kind == "volume":
                volume_writes.append(identifier)
            if (
                fail[0]
                and kind == failed_save
                and (kind != "volume" or len(volume_writes) == 2)
            ):
                raise RuntimeError("persistence failed")

        node = types.SimpleNamespace(
            uuid=uuid.uuid4(),
            name="vm",
            cores=1,
            ram=1024,
            project_id=uuid.uuid4(),
            target_power_state="ON",
        )
        monkeypatch.setattr(
            compute.Machine, "save", lambda self: save("machine", self.uuid)
        )
        monkeypatch.setattr(
            compute.MachineVolume, "save", lambda self: save("volume", self.uuid)
        )
        bundle = base.NodeBundle(
            node,
            [
                compute.Volume(uuid=uuid.uuid4(), project_id=node.project_id, size=size)
                for size in (6, 1)
            ],
        )

        with pytest.raises(RuntimeError, match="persistence failed"):
            scheduler._place_node_into_pool(bundle, pool)
        assert session.execute("SELECT * FROM new_vm_assignment_probe").fetchall() == []
        assert not hasattr(node, "pool")
        assert local.capacity_provisioned == 0
        assert pool.pool.avail_cores == 8 and pool.pool.avail_ram == 8192

        fail[0] = False
        scheduler._place_node_into_pool(bundle, pool)
        with session.execute("SELECT * FROM new_vm_assignment_probe") as cursor:
            assert len(cursor.fetchall()) == 3
        assert local.capacity_provisioned == 7
        assert pool.pool.avail_cores == 7 and pool.pool.avail_ram == 7168


def test_object_jobs_wait_for_hypervisor_detach_acknowledgement(database, builder):
    cluster = controller(controllers.StorageClustersController).create(
        name="object-owner",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    policy = models.StoragePool.objects.get_all(filters={"cluster": cluster.uuid})[0]
    disk = compute.MachineVolume(
        uuid=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="object",
        size=8,
        storage_pool=str(policy.uuid),
        storage_backend="rawstor",
        storage_location="mds://core:7776/",
        storage_policy={"pool_uuid": str(policy.uuid), "mirrors": 2},
    )
    disk.insert()
    # The cluster is not scheduled yet: no builder owns the disk.
    builder._iteration()
    assert not ua_models.TargetResource.objects.get_all(
        filters={"uuid": disk.uuid, "kind": "storage_volume"}
    )

    assign_cluster(cluster, builder)
    builder._iteration()
    job = target_for(disk, "storage_volume")
    assert job.agent == cluster.agent
    assert job.value["cluster"] == str(cluster.uuid)
    assert job.value["storage_policy"] == {"mirrors": 2}
    assert set(job.value) == {
        "uuid",
        "cluster",
        "project_id",
        "size",
        "storage_pool",
        "storage_location",
        "storage_policy",
    }

    disk.size = 16
    disk.update()
    models.Volume.sync_disk(disk, admitted=True)
    builder._iteration()
    assert target_for(disk, "storage_volume").value["size"] == 16

    attachment = ua_models.Resource(
        uuid=disk.uuid,
        kind="pool_volume",
        value={},
        agent=cluster.agent,
        res_uuid=ua_models.Resource.gen_res_uuid(disk.uuid, "pool_volume"),
    )
    attachment.insert()
    disk.delete()
    builder._iteration()
    assert ua_models.TargetResource.objects.get_all(
        filters={"uuid": disk.uuid, "kind": "storage_volume"}
    )
    attachment.delete()
    builder._iteration()
    assert not ua_models.TargetResource.objects.get_all(
        filters={"uuid": disk.uuid, "kind": "storage_volume"}
    )


def test_storage_volume_row_follows_its_disk_and_cluster(database, builder):
    cluster = controller(controllers.StorageClustersController).create(
        name="follower",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    assign_cluster(cluster, builder)
    policy = models.StoragePool.objects.get_all(filters={"cluster": cluster.uuid})[0]
    disk = compute.MachineVolume(
        uuid=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="follower",
        size=8,
        storage_pool=str(policy.uuid),
        storage_backend="rawstor",
        storage_location="mds://core:7776/",
        storage_policy={"pool_uuid": str(policy.uuid), "mirrors": 2},
    )
    disk.insert()
    row = models.Volume.objects.get_one(filters={"uuid": disk.uuid})
    # Builder and agent come from the cluster at once.
    assert (row.builder, row.agent) == (cluster.builder, cluster.agent)
    builder._iteration()
    job = target_for(disk, "storage_volume")
    revision = models.Volume.objects.get_one(filters={"uuid": disk.uuid}).updated_at

    # A disk change that is not published does not look like a new revision.
    disk.status = "ACTIVE"
    disk.update()
    assert (
        models.Volume.objects.get_one(filters={"uuid": disk.uuid}).updated_at
        == revision
    )

    # The cluster moves to another Core agent.
    agent = ua_models.UniversalAgent(
        uuid=uuid.uuid4(),
        node=uuid.uuid4(),
        name="core-storage-agent-2",
        capabilities={"capabilities": ["storage_cluster"]},
        facts={"facts": []},
    )
    agent.insert()
    cluster.agent = agent.uuid
    cluster.update()
    builder._iteration()
    assert target_for(disk, "storage_volume").agent == agent.uuid
    assert job.agent != agent.uuid

    # Leaving RawStor drops the row; the disk row goes with its cascade.
    disk.storage_backend = "local"
    disk.update()
    assert not models.Volume.objects.get_all(filters={"uuid": disk.uuid})


def test_disk_growth_is_published_only_after_admission(database):
    cluster = controller(controllers.StorageClustersController).create(
        name="growth",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    policy = models.StoragePool.objects.get_all(filters={"cluster": cluster.uuid})[0]
    disk = compute.MachineVolume(
        uuid=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="growth",
        size=8,
        storage_pool=str(policy.uuid),
        storage_backend="rawstor",
        storage_location="mds://core:7776/",
    )
    disk.insert()

    # The user asks for more; the pool has not admitted it yet.
    disk.size = 16
    disk.update()
    row = models.Volume.objects.get_one(filters={"uuid": disk.uuid})
    assert row.size == 8

    # Other changes of the disk do not publish the unadmitted size either.
    disk.storage_location = "mds://core:7777/"
    disk.update()
    row = models.Volume.objects.get_one(filters={"uuid": disk.uuid})
    assert (row.size, row.storage_location) == (8, "mds://core:7777/")

    models.Volume.sync_disk(disk, admitted=True)
    assert models.Volume.objects.get_one(filters={"uuid": disk.uuid}).size == 16


def test_rawstor_disk_is_published_once_its_location_is_pinned(database):
    cluster = controller(controllers.StorageClustersController).create(
        name="pinned",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    policy = models.StoragePool.objects.get_all(filters={"cluster": cluster.uuid})[0]
    disk = compute.MachineVolume(
        uuid=uuid.uuid4(),
        project_id=uuid.uuid4(),
        name="pinned",
        size=8,
        storage_pool=str(policy.uuid),
        storage_backend="rawstor",
    )
    disk.insert()
    assert not models.Volume.objects.get_all()
    disk.storage_location = "mds://core:7776/"
    disk.update()
    assert models.Volume.objects.get_one(filters={"uuid": disk.uuid}).size == 8


def test_local_disks_are_not_storage_volumes(database):
    disk = compute.MachineVolume(
        uuid=uuid.uuid4(), project_id=uuid.uuid4(), name="local", size=8
    )
    disk.insert()
    assert not models.Volume.objects.get_all()


def test_cluster_delete_requires_the_delete_permission(database):
    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="protected",
        driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"},
    )
    # Reading is allowed, deleting is not.
    api._enforcer.enforce.side_effect = lambda rule, do_raise: (
        (_ for _ in ()).throw(PermissionError(rule.perm))
        if rule.perm == "delete"
        else True
    )
    with pytest.raises(PermissionError, match="delete"):
        api.delete(cluster.uuid)
    assert models.StorageCluster.objects.get_one(filters={"uuid": cluster.uuid})
    assert models.StoragePool.objects.get_all(filters={"cluster": cluster.uuid})


def test_cluster_builder_uses_explicit_agent_payload_through_lifecycle(
    database, builder
):
    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="storage", driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"}
    )
    assign_cluster(cluster, builder)
    builder._iteration()
    parent = target_for(cluster, "storage_cluster_instance")
    target = target_for(cluster, "storage_cluster")
    assert parent.agent is None and parent.master is None
    assert parent.value["driver_spec"] == cluster.driver_spec.dump_to_simple_view()
    assert target.agent == cluster.agent and target.master == cluster.uuid
    assert len(target.value["driver_spec"]["pools"]) == 2
    previous_report = agent_report(target)
    previous_report.insert()
    builder._iteration()
    assert api.get(uuid=cluster.uuid).status == "ACTIVE"
    policy = models.StoragePool.objects.get_all(filters={"cluster": cluster.uuid})[0]
    policy.driver_spec = rawstor_specs.RawstorPoolDriverSpec(
        mirrors=3, failure_domain=policy.driver_spec.failure_domain
    )
    policy.update()
    assert api.get(uuid=cluster.uuid).status == "IN_PROGRESS"

    builder._iteration()
    target = target_for(cluster, "storage_cluster")
    assert target.value["driver_spec"]["pools"][str(policy.uuid)]["mirrors"] == 3
    assert api.get(uuid=cluster.uuid).status == "IN_PROGRESS"
    previous_report.delete()
    reported_pool = sdk_pool.ThinStoragePool(
        uuid=policy.uuid, name=policy.name, pool_type="rawstor", capacity_usable=10
    ).dump_to_simple_view()
    agent_report(
        target, capacity_info={"total": 10 << 30}, storage_pools=[reported_pool]
    ).insert()
    builder._iteration()
    saved = api.get(uuid=cluster.uuid)
    assert saved.status == "ACTIVE" and saved.capacity_info == {"total": 10 << 30}
    assert [p.dump_to_simple_view() for p in saved.storage_pools] == [reported_pool]
    assert saved.driver_spec.dump_to_simple_view() == parent.value["driver_spec"]
    builder._iteration()
    assert api.get(uuid=cluster.uuid).updated_at == saved.updated_at


def test_storage_credentials_renew_without_topology_edits(
    database, builder, monkeypatch
):
    from exordos_core.storage import tls

    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="storage", driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"}
    )
    assign_cluster(cluster, builder)
    node = models.StorageNode(
        cluster=cluster.uuid,
        agent=cluster.agent,
        builder=cluster.builder,
        driver_spec=rawstor_specs.RawstorNodeDriverSpec(
            endpoint="ost://node:7777", failure_domain_path="host"
        ),
    )
    node.insert()
    builder._iteration()
    before = [target_for(cluster, "storage_cluster"), target_for(node, "storage_node")]

    def renewed(kind, uuid, agent):
        return {"service": {"generation": "renewed", "workload": kind}}

    monkeypatch.setattr(tls, "bundle", renewed)
    builder._iteration()
    for old, workload in zip(before, ("mds", "ost"), strict=False):
        new = target_for(old, old.kind)
        assert (
            new.hash != old.hash and new.master == old.uuid and new.agent == old.agent
        )
        assert new.value["driver_spec"]["tls"] == renewed(workload, old.uuid, old.agent)


@pytest.mark.parametrize("member_type", ["node", "pool"])
def test_member_writes_wake_cluster_builder(database, builder, member_type):
    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="storage", driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"}
    )
    assign_cluster(cluster, builder)
    builder._iteration()
    if member_type == "node":
        key = "nodes"
        member = models.StorageNode(
            cluster=cluster.uuid,
            driver_spec=rawstor_specs.RawstorNodeDriverSpec(
                endpoint="ost://host:7777", failure_domain_path="host"
            ),
        )
    else:
        key = "pools"
        member = models.StoragePool(
            cluster=cluster.uuid,
            driver_spec=rawstor_specs.RawstorPoolDriverSpec(
                mirrors=1, failure_domain="server"
            ),
        )

    def members():
        return target_for(cluster, "storage_cluster").value["driver_spec"][key]

    before = api.get(uuid=cluster.uuid).updated_at
    member.insert()
    inserted = api.get(uuid=cluster.uuid).updated_at
    assert inserted > before
    assert str(member.uuid) not in members()
    builder._iteration()
    initial = members()[str(member.uuid)]
    if member_type == "node":
        member.driver_spec = rawstor_specs.RawstorNodeDriverSpec(
            endpoint="ost://host:7777", failure_domain_path="rack/host"
        )
    else:
        member.name = "new-policy-name"
    member.update()
    updated = api.get(uuid=cluster.uuid).updated_at
    assert updated > inserted
    builder._iteration()
    assert members()[str(member.uuid)] != initial
    member.delete()
    assert api.get(uuid=cluster.uuid).updated_at > updated
    builder._iteration()
    assert str(member.uuid) not in members()


def test_pending_report_is_skipped_for_concurrently_deleted_cluster(
    database, builder, monkeypatch
):
    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="storage", driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"}
    )
    assign_cluster(cluster, builder)
    builder._iteration()
    agent_report(target_for(cluster, "storage_cluster")).insert()
    ready = builder.can_actualize_outdated_instance_resource

    def delete_cluster(instance):
        # The API commits after the SDK selects the instance for this report.
        assert instance.status == "IN_PROGRESS"
        with psycopg.connect(database) as connection:
            connection.execute(
                "DELETE FROM storage_pools WHERE cluster=%s", (cluster.uuid,)
            )
            connection.execute(
                "DELETE FROM storage_clusters WHERE uuid=%s", (cluster.uuid,)
            )
        return ready(instance)

    with monkeypatch.context() as patcher:
        patcher.setattr(
            builder, "can_actualize_outdated_instance_resource", delete_cluster
        )
        builder._iteration()
    builder._iteration()
    assert models.StorageCluster.objects.get_all() == []
    assert not ua_models.TargetResource.objects.get_all(filters={"uuid": cluster.uuid})


def test_capacity_reads_only_candidate_pool_disks(database):
    first, second, unrelated = (uuid.uuid4() for _ in range(3))
    cluster = types.SimpleNamespace(
        uuid=uuid.uuid4(),
        storage_pools=[types.SimpleNamespace(uuid=pool) for pool in (first, second)],
    )
    expected = {}
    for pool in (first, second, unrelated):
        disk = compute.MachineVolume(
            uuid=uuid.uuid4(),
            project_id=uuid.uuid4(),
            name="disk",
            size=3,
            storage_pool=str(pool),
            storage_backend="rawstor",
        )
        disk.insert()
        if pool != unrelated:
            expected[str(disk.uuid)] = 3 << 30
    assert select._volume_sizes_by_cluster([cluster]) == {cluster.uuid: expected}


@pytest.mark.parametrize("duplicate", ["cluster", "pool", "node", "endpoint"])
def test_storage_uniqueness_conflicts(database, duplicate):
    from restalchemy.storage import exceptions

    clusters = controller(controllers.StorageClustersController)
    cluster = clusters.create(
        name="shared", driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"}
    )
    if duplicate == "cluster":
        with pytest.raises(exceptions.ConflictRecords):
            clusters.create(
                name="shared",
                driver_spec={"kind": "rawstor", "endpoint": "mds://core:7778/"},
            )
        return
    if duplicate == "pool":
        with pytest.raises(exceptions.ConflictRecords):
            controller(controllers.StoragePoolsController).create(
                cluster=cluster.uuid, name="shared-persistent"
            )
        return

    nodes = controller(controllers.StorageNodesController)

    def create_node(index, name, host):
        agent = ua_models.UniversalAgent(
            uuid=uuid.uuid4(),
            node=uuid.uuid4(),
            name=f"agent-{index}",
            capabilities={"capabilities": ["storage_node"]},
            facts={"facts": []},
        )
        agent.insert()
        return nodes.create(
            cluster=cluster.uuid,
            agent=agent.uuid,
            name=name,
            driver_spec={
                "kind": "rawstor",
                "endpoint": f"ost://{host}:7777",
                "failure_domain_path": f"host{index}",
            },
        )

    create_node(1, "first", "host1")
    with pytest.raises(exceptions.ConflictRecords):
        create_node(
            2,
            "first" if duplicate == "node" else "second",
            "HOST1" if duplicate == "endpoint" else "host2",
        )


@pytest.mark.parametrize(
    "cls", [controllers.StorageNodesController, controllers.StoragePoolsController]
)
def test_member_delete_checks_permission_before_lookup_and_validation(database, cls):
    api = controller(cls)

    def enforce(rule, do_raise):
        if rule.perm == "delete":
            raise PermissionError(rule.perm)
        return True

    api._enforcer.enforce.side_effect = enforce
    with (
        mock.patch.object(
            api, "get", side_effect=AssertionError("unauthorized lookup")
        ) as lookup,
        mock.patch.object(api, "validate_delete") as validate,
        pytest.raises(PermissionError, match="delete"),
    ):
        api.delete(uuid.uuid4())
    lookup.assert_not_called()
    validate.assert_not_called()


def test_managed_compute_schema_upgrades_existing_clusters(database):
    identifier = uuid.uuid4()
    step = migration("0019-managed-ost-compute-68ba8e2d.py").migration_step
    with psycopg.connect(database) as connection:
        step.downgrade(connection)
        connection.execute(
            "INSERT INTO storage_clusters (uuid,name,description,driver_spec,status) "
            "VALUES (%s,'existing','',%s::jsonb,'DISABLED')",
            (
                identifier,
                json.dumps({"kind": "rawstor", "endpoint": "mds://core:7776/"}),
            ),
        )
        step.upgrade(connection)
        assert connection.execute(
            "SELECT nodes, size, cpu, ram FROM storage_clusters WHERE uuid=%s",
            (identifier,),
        ).fetchone() == (0, 10, 2, 2048)
    with contexts.Context().session_manager():
        existing = models.StorageCluster.objects.get_one(
            filters={"uuid": dm_filters.EQ(identifier)}
        )
        assert (existing.cpu, existing.ram) == (2, 2048)
        custom = models.StorageCluster(
            name="custom",
            nodes=2,
            cpu=4,
            ram=4096,
            driver_spec=sdk_pool.RawstorStorageClusterDriverSpec(
                endpoint="mds://core:7777/"
            ),
        )
        custom.insert()
    with contexts.Context().session_manager():
        stored = models.StorageCluster.objects.get_one(
            filters={"uuid": dm_filters.EQ(custom.uuid)}
        )
        assert (stored.cpu, stored.ram) == (4, 4096)


def test_managed_cluster_resize_and_scale_out(managed_database, builder):
    from exordos_core.compute.builders import node as node_builder

    api = controller(controllers.StorageClustersController)
    cluster = api.create(
        name="resize", driver_spec={"kind": "rawstor", "endpoint": "mds://core:7776/"}
    )
    assign_cluster(cluster, builder)
    scheduler = service.StorageClusterSchedulerService()
    builder._iteration()
    api.update(cluster.uuid, nodes=1)
    scheduler._iteration()
    assert not compute.Node.objects.get_all()
    builder._iteration()
    scheduler._iteration()
    (original,) = node_builder.Node.objects.get_all()
    compute.Machine(
        uuid=original.uuid,
        node=original.uuid,
        name=original.name,
        project_id=original.project_id,
        cores=original.cores,
        ram=original.ram,
    ).insert()
    snapshot = original.to_ua_resource()
    root = original.disk_spec.disks[0]
    api.update(cluster.uuid, size=30, cpu=4, ram=4096, nodes=2)
    scheduler._iteration()
    assert len(compute.Node.objects.get_all()) == 1
    builder._iteration()
    assert target_for(cluster, "storage_cluster_instance").value["nodes"] == 2
    scheduler._iteration()
    early = node_builder.Node.objects.get_one(filters={"uuid": original.uuid})
    assert early.disk_spec.disks[1]["size"] == 10
    snapshot.insert()
    scheduler._iteration()
    nodes = node_builder.Node.objects.get_all()
    assert len(nodes) == 2
    for vm in nodes:
        assert (vm.cores, vm.ram) == (4, 4096)
        assert vm.disk_spec.disks[0] == root
        assert vm.disk_spec.disks[1]["size"] == 30
        if vm.uuid != original.uuid:
            vm.to_ua_resource().insert()
    resized = next(vm for vm in nodes if vm.uuid == original.uuid)
    node_builder.NodeBuilderService().pre_update_instance_resource(resized, snapshot)
    (machine,) = compute.Machine.objects.get_all()
    assert (machine.cores, machine.ram) == (4, 4096)
    assert sorted(v.size for v in compute.Volume.objects.get_all()) == [10, 10, 30, 30]
    with mock.patch.object(compute.Node, "update") as update:
        scheduler._iteration()
        update.assert_not_called()
    api.update(cluster.uuid, cpu=1, ram=1024)
    scheduler._iteration()
    assert all((n.cores, n.ram) == (1, 1024) for n in compute.Node.objects.get_all())
    for field in ("nodes", "size"):
        with pytest.raises(models.ManagedOSTShrinkError, match=field):
            api.update(cluster.uuid, **{field: 1})
    current = api.get(uuid=cluster.uuid)
    assert (current.nodes, current.size) == (2, 30)
