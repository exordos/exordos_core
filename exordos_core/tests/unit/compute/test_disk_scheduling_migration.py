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

import importlib.util
import json
import os
import pathlib
import uuid

from gcl_sdk.infra import constants as ic
import psycopg
from psycopg import rows as psycopg_rows
import pytest

PATH = (
    pathlib.Path(__file__).parents[4]
    / "migrations/0006-disk-scheduling-resources-96f43b.py"
)
spec = importlib.util.spec_from_file_location("disk_scheduling_migration", PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_migration_graph_has_one_head():
    from restalchemy.storage.sql import migrations

    engine = migrations.MigrationEngine(str(PATH.parent))
    assert (PATH.parent / engine.get_latest_migration()).is_file()


def test_enrich_preserves_explicit_policy_and_adds_nested_fields():
    value = {
        "disk_spec": {
            "kind": "disks",
            "disks": [
                {"size": 10},
                {"size": 20, "tier": ic.DiskTier.WARM.value, "ephemeral": False},
            ],
        },
        "storage_pools": [{"name": "default", "available_actual": 100}],
    }
    result = migration.enrich(value)
    assert result["disk_spec"]["disks"][0] == {
        "size": 10,
        "tier": ic.DiskTier.WARM.value,
        "ephemeral": True,
    }
    assert result["disk_spec"]["disks"][1] == value["disk_spec"]["disks"][1]
    assert result["storage_pools"][0]["available_actual"] == 100
    assert "tier" not in value["disk_spec"]["disks"][0]
    assert migration.enrich(result) == result


def test_enrich_volume_and_target_fields():
    value = {"size": 10, "storage_pool": "existing", "target_fields": {"size": None}}
    result = migration.enrich(value, volume=True, pool_volume=True)
    assert result["storage_pool"] == "existing"
    assert result["ephemeral"] is True
    assert result["target_fields"]["tier"] is None
    assert "storage_pool" in result["target_fields"]
    assert "storage_pool" not in migration.enrich({"size": 10}, volume=True)


@pytest.mark.skipif(
    not os.environ.get("EXORDOS_STORAGE_TEST_DB"), reason="Requires test PostgreSQL"
)
def test_migration_updates_target_actual_and_persisted_sources():
    class Session:
        def execute(self, statement, values=None):
            return connection.execute(statement, values)

    with psycopg.connect(
        os.environ["EXORDOS_STORAGE_TEST_DB"],
        row_factory=psycopg_rows.dict_row,
        options="-c client_encoding=UTF8",
    ) as connection:
        for table, column in (
            ("nodes", "disk_spec"),
            ("compute_sets", "disk_spec"),
            ("machine_pools", "storage_pools"),
        ):
            column_type = "jsonb[]" if column == "storage_pools" else "jsonb"
            connection.execute(
                f"CREATE TEMP TABLE {table} (uuid uuid, {column} {column_type}, updated_at timestamptz)"
            )
            value = (
                [{"name": "default"}]
                if column == "storage_pools"
                else {"kind": "root_disk", "size": 10}
            )
            expression = (
                "ARRAY(SELECT jsonb_array_elements(CAST(%s AS jsonb)))"
                if column == "storage_pools"
                else "CAST(%s AS jsonb)"
            )
            connection.execute(
                f"INSERT INTO {table} (uuid, {column}) VALUES (%s, {expression})",
                (uuid.uuid4(), json.dumps(value)),
            )
        connection.execute("ALTER TABLE machine_pools ADD COLUMN driver_spec jsonb")
        connection.execute(
            "UPDATE machine_pools SET driver_spec = %s",
            (json.dumps({"kind": "exordos_local_hyper", "storage_pool": "default"}),),
        )
        connection.execute(
            "CREATE TEMP TABLE em_resources (uuid uuid, resource_link_prefix text, value jsonb, full_hash text, updated_at timestamptz)"
        )
        source = {"disk_spec": {"kind": "disks", "disks": [{"size": 10}]}}
        connection.execute(
            "INSERT INTO em_resources VALUES (%s, %s, %s, 'old', NULL)",
            (uuid.uuid4(), "$core.compute.nodes", json.dumps(source)),
        )
        for table, column in (
            ("em_manifests", "resources"),
            ("repo_elements", "manifest"),
        ):
            connection.execute(
                f"CREATE TEMP TABLE {table} (uuid uuid, {column} jsonb, updated_at timestamptz)"
            )
            resources = {"$core.compute.nodes": {"vm": source}}
            value = resources if column == "resources" else {"resources": resources}
            connection.execute(
                f"INSERT INTO {table} VALUES (%s, %s, NULL)",
                (uuid.uuid4(), json.dumps(value)),
            )
        for table in ("machines", "node_volumes", "compute_machine_volumes"):
            connection.execute(f"CREATE TEMP TABLE {table} (updated_at timestamptz)")
        for table in ("ua_target_resources", "ua_actual_resources"):
            connection.execute(
                f"CREATE TEMP TABLE {table} (res_uuid uuid, kind text, value jsonb, hash text, full_hash text, updated_at timestamptz, master_hash text, master_full_hash text)"
            )
            for kind, value in [
                (
                    "node",
                    {
                        "disk_spec": {"kind": "root_disk", "size": 10},
                        "target_fields": {"disk_spec": {"kind": None, "size": None}},
                    },
                ),
                ("pool_volume", {"size": 10}),
                ("set_agent_volume", {"size": 10, "target_fields": {"size": None}}),
                ("target_node_set", {"disk_spec": {"kind": "root_disk", "size": 10}}),
                ("machine", {"cores": 2}),
                ("pool", {"storage_pools": [{"name": "default"}]}),
                ("unrelated", {"size": 10}),
            ]:
                connection.execute(
                    f"INSERT INTO {table} VALUES (%s, %s, %s, 'old', 'old-full', NULL, 'master', 'master-full')",
                    (uuid.uuid4(), kind, json.dumps(value)),
                )
        migration.migration_step.upgrade(Session())
        assert connection.execute("SELECT driver_spec FROM machine_pools").fetchone()[
            "driver_spec"
        ]["storage_pool"] == [{"name": "default", "tier": "WARM", "ephemeral": True}]
        for table in ("ua_target_resources", "ua_actual_resources"):
            rows = {
                r["kind"]: r
                for r in connection.execute(f"SELECT * FROM {table}").fetchall()
            }
            assert rows["node"]["value"]["disk_spec"]["tier"] == ic.DiskTier.WARM.value
            assert (
                rows["node"]["value"]["target_fields"]["disk_spec"]["ephemeral"] is None
            )
            assert rows["pool_volume"]["value"]["ephemeral"] is True
            assert rows["set_agent_volume"]["value"]["ephemeral"] is True
            assert rows["set_agent_volume"]["value"]["target_fields"]["tier"] is None
            assert rows["set_agent_volume"]["hash"] == ""
            assert rows["target_node_set"]["value"]["disk_spec"]["ephemeral"] is True
            assert rows["target_node_set"]["hash"] == ""
            assert (
                rows["pool"]["value"]["storage_pools"][0]["tier"]
                == ic.DiskTier.WARM.value
            )
            assert rows["machine"]["hash"] == rows["node"]["hash"] == ""
            assert rows["unrelated"]["hash"] == "old"
        assert (
            connection.execute("SELECT disk_spec FROM nodes").fetchone()["disk_spec"][
                "ephemeral"
            ]
            is True
        )
        em = connection.execute("SELECT value, full_hash FROM em_resources").fetchone()
        assert em["value"]["disk_spec"]["disks"][0]["ephemeral"] is True
        assert em["full_hash"] == ""
        for table, column in (
            ("em_manifests", "resources"),
            ("repo_elements", "manifest"),
        ):
            value = connection.execute(f"SELECT {column} FROM {table}").fetchone()[
                column
            ]
            resources = value if column == "resources" else value["resources"]
            assert (
                resources["$core.compute.nodes"]["vm"]["disk_spec"]["disks"][0]["tier"]
                == ic.DiskTier.WARM.value
            )
        migration.migration_step.downgrade(Session())
        assert (
            connection.execute("SELECT driver_spec FROM machine_pools").fetchone()[
                "driver_spec"
            ]["storage_pool"]
            == "default"
        )
        assert (
            "tier"
            not in connection.execute("SELECT disk_spec FROM nodes").fetchone()[
                "disk_spec"
            ]
        )
        for table in ("ua_target_resources", "ua_actual_resources"):
            for row in connection.execute(
                f"SELECT * FROM {table} WHERE kind = 'pool_volume'"
            ):
                assert "tier" not in row["value"]
                assert "ephemeral" not in row["value"]
                assert "storage_pool" not in row["value"]
                assert row["hash"] == ""
        for table, column in (
            ("em_manifests", "resources"),
            ("repo_elements", "manifest"),
        ):
            value = connection.execute(f"SELECT {column} FROM {table}").fetchone()[
                column
            ]
            resources = value if column == "resources" else value["resources"]
            assert (
                "tier"
                not in resources["$core.compute.nodes"]["vm"]["disk_spec"]["disks"][0]
            )
        connection.rollback()


@pytest.mark.skipif(
    not os.environ.get("EXORDOS_STORAGE_TEST_DB"), reason="Requires test PostgreSQL"
)
@pytest.mark.parametrize(
    "previous_head",
    [
        None,
        "0002-add-repo-element-version-flags-24310b.py",
        "0005-add-managed-tokens-5b1e8c47.py",
        "0006-disk-scheduling-resources-96f43b.py",
    ],
)
def test_full_migration_graph_upgrades_legacy_schema(previous_head):
    import gcl_sdk.migrations as sdk_migrations
    from psycopg import sql
    from restalchemy.storage.sql import engines
    from restalchemy.storage.sql import migrations

    admin_dsn = os.environ["EXORDOS_STORAGE_TEST_DB"]
    name = "disk_migration_" + uuid.uuid4().hex
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(
                sql.Identifier(name)
            )
        )
    dsn = admin_dsn.rsplit("/", 1)[0] + "/" + name
    try:
        engines.engine_factory.configure_factory(db_url=dsn)
        sdk_engine = migrations.MigrationEngine(
            str(pathlib.Path(sdk_migrations.__file__).parent)
        )
        sdk_engine.apply_migration(sdk_engine.get_latest_migration())
        core_engine = migrations.MigrationEngine(str(PATH.parent))
        if previous_head:
            core_engine.apply_migration(previous_head)
        core_engine.apply_migration(core_engine.get_latest_migration())
        with psycopg.connect(dsn) as connection:
            assert (
                connection.execute(
                    "SELECT column_default FROM information_schema.columns WHERE table_name='node_volumes' AND column_name='tier'"
                ).fetchone()[0]
                == "'WARM'::character varying"
            )
        core_engine.rollback_migration("0005-volumes-tier-ephemeral-fba1de.py")
        with psycopg.connect(dsn) as connection:
            assert (
                connection.execute(
                    "SELECT count(*) FROM information_schema.columns WHERE table_name='node_volumes' AND column_name='tier'"
                ).fetchone()[0]
                == 0
            )
        core_engine.apply_migration(core_engine.get_latest_migration())
    finally:
        engines.engine_factory.destroy_engine()
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


def test_manifest_enrichment_preserves_policy_links_and_unrelated_resources():
    resources = {
        "$core.compute.nodes": {
            "vm": {
                "disk_spec": {
                    "kind": "disks",
                    "disks": [
                        {
                            "size": 10,
                            "tier": "$core.vs.variables.$tier:value",
                            "ephemeral": False,
                        },
                        "$core.vs.variables.$disk:value",
                    ],
                }
            }
        },
        "$core.compute.sets": {"set": {"disk_spec": {"kind": "root_disk", "size": 10}}},
        "$core.compute.hypervisors": {"host": {"storage_pools": [{"name": "default"}]}},
        "$core.compute.volumes": {"disk": {"size": 10}},
        "$other.compute.nodes": {
            "vm": {"disk_spec": {"kind": "root_disk", "size": 10}}
        },
    }
    result = migration.enrich_resources(resources)
    assert result["$core.compute.nodes"] == resources["$core.compute.nodes"]
    assert result["$other.compute.nodes"] == resources["$other.compute.nodes"]
    assert (
        result["$core.compute.sets"]["set"]["disk_spec"]["tier"]
        == ic.DiskTier.WARM.value
    )
    assert (
        result["$core.compute.hypervisors"]["host"]["storage_pools"][0]["ephemeral"]
        is True
    )
    assert result["$core.compute.volumes"]["disk"]["ephemeral"] is True
    assert migration.enrich_resources(result) == result


def test_migration_normalizes_local_driver_pool_list_and_target_shape():
    original = {
        "driver_spec": {"kind": "exordos_local_hyper", "storage_pool": "default"},
        "target_fields": {"driver_spec": {"kind": None, "storage_pool": None}},
    }
    result = migration.enrich(original)
    assert result["driver_spec"]["storage_pool"] == [
        {"name": "default", "tier": "WARM", "ephemeral": True}
    ]
    assert result["target_fields"]["driver_spec"]["storage_pool"] == [
        {"name": None, "tier": None, "ephemeral": None}
    ]
    assert migration.enrich(result) == result
    assert original["driver_spec"]["storage_pool"] == "default"


@pytest.mark.parametrize("pool_name", ["default", ""])
def test_bootstrap_converts_local_pool_before_typed_restore(pool_name):
    from unittest import mock

    from exordos_core.bootstrap import defaults

    host = {
        "kind": "exordos_local_hyper",
        "connection_uri": "test:///default",
        "node": str(uuid.uuid4()),
        "storage_pool": pool_name,
    }
    captured = []
    with (
        mock.patch.object(defaults, "apply_flat_network"),
        mock.patch.object(
            defaults.compute_models.MachinePool,
            "objects",
            mock.Mock(get_all=mock.Mock(return_value=[])),
        ),
        mock.patch.object(
            defaults.compute_models.MachinePool,
            "insert",
            new=lambda self: captured.append(self.driver_spec.storage_pool),
        ),
        mock.patch.object(defaults.ua_models.NodeEncryptionKey, "get_or_create"),
    ):
        defaults.apply_startup_db({"stand": {"hypervisors": [host]}})
        assert captured == [([{"name": pool_name}] if pool_name else [])]


def test_downgrade_restores_local_driver_and_target_shape():
    original = {
        "driver_spec": {"kind": "exordos_local_hyper", "storage_pool": "default"},
        "target_fields": {"driver_spec": {"kind": None, "storage_pool": None}},
        "disk_spec": {"kind": "root_disk", "size": 10},
    }
    assert migration.strip(migration.enrich(original)) == original
    assert (
        migration.strip(
            {"driver_spec": {"kind": "exordos_local_hyper", "storage_pool": []}}
        )["driver_spec"]["storage_pool"]
        is None
    )
    assert migration.strip(migration.strip(original)) == original


def test_downgrade_refuses_to_discard_multiple_local_pools():
    with pytest.raises(ValueError, match="multiple storage pools"):
        migration.strip(
            {
                "driver_spec": {
                    "kind": "exordos_local_hyper",
                    "storage_pool": [{"name": "one"}, {"name": "two"}],
                }
            }
        )


@pytest.mark.parametrize("kind", ["libvirt", "exordos_local_hyper"])
@pytest.mark.parametrize("explicit", [False, True])
def test_bootstrap_restores_hypervisor_entity_fields(kind, explicit):
    from unittest import mock

    from exordos_core.bootstrap import defaults

    fields = {
        "name": "compute-host",
        "description": "Bootstrap host",
        "avail_cores": 12,
        "avail_ram": 32768,
        "cores_ratio": 4.0,
        "ram_ratio": 1.5,
    }
    host = {
        "kind": kind,
        "connection_uri": "test:///default",
        "storage_pool": "default",
        "node": str(uuid.uuid4()) if kind == "exordos_local_hyper" else None,
        **(fields if explicit else {key: None for key in fields}),
    }
    original = host.copy()
    captured = []
    with (
        mock.patch.object(defaults, "apply_flat_network"),
        mock.patch.object(
            defaults.compute_models.MachinePool,
            "objects",
            mock.Mock(get_all=mock.Mock(return_value=[])),
        ),
        mock.patch.object(
            defaults.compute_models.MachinePool,
            "insert",
            new=lambda self: captured.append(self),
        ),
        mock.patch.object(defaults.ua_models.NodeEncryptionKey, "get_or_create"),
    ):
        defaults.apply_startup_db({"stand": {"hypervisors": [host]}})

    assert host == original
    assert len(captured) == 1
    pool = captured[0]
    expected = fields if explicit else {
        "name": "hypervisor",
        "description": "",
        "avail_cores": 0,
        "avail_ram": 0,
        "cores_ratio": 1.0,
        "ram_ratio": 1.0,
    }
    for key, value in expected.items():
        assert getattr(pool, key) == value
    assert not (fields.keys() & pool.driver_spec.dump_to_simple_view().keys())
