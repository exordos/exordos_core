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

from restalchemy.storage.sql import migrations

POOL_STATUSES = (
    "ACTIVE",
    "DISABLED",
    "MAINTENANCE",
    "IN_PROGRESS",
    "DELETING",
    "ERROR",
)
POOL_STATUS_CHECK = "('" + "', '".join(POOL_STATUSES) + "')"


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0017-spiffe-authorities-2f5766.py"]

    @property
    def migration_id(self):
        return "0b42fe70-dc81-4d01-9804-b4899cf18781"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute(
            f"""
            CREATE TABLE public.storage_clusters (
                uuid uuid NOT NULL,
                name character varying(255) NOT NULL,
                description character varying(255) NOT NULL,
                driver_spec jsonb NOT NULL,
                status character varying(32) NOT NULL,
                nodes integer NOT NULL DEFAULT 0 CHECK (nodes >= 0),
                size integer NOT NULL DEFAULT 10 CHECK (size > 0),
                capacity_info jsonb NOT NULL DEFAULT '{{}}'::jsonb,
                storage_pools jsonb[] DEFAULT '{{}}'::jsonb[],
                builder uuid,
                agent uuid,
                created_at timestamp without time zone
                    DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at timestamp without time zone
                    DEFAULT CURRENT_TIMESTAMP NOT NULL,
                CONSTRAINT storage_clusters_pkey PRIMARY KEY (uuid),
                CONSTRAINT storage_clusters_status_check
                    CHECK (status IN {POOL_STATUS_CHECK})
            );
            """
        )

        session.execute("""
            CREATE TABLE storage_nodes (
                uuid uuid PRIMARY KEY, name varchar(255) NOT NULL,
                description varchar(255) NOT NULL DEFAULT '',
                cluster uuid NOT NULL REFERENCES storage_clusters(uuid),
                driver_spec jsonb NOT NULL,
                agent uuid,
                builder uuid,
                status varchar(32) NOT NULL DEFAULT 'NEW',
                created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(cluster, name)
            );
            CREATE TABLE storage_pools (
                uuid uuid PRIMARY KEY, name varchar(255) NOT NULL,
                description varchar(255) NOT NULL DEFAULT '',
                cluster uuid NOT NULL REFERENCES storage_clusters(uuid),
                tier varchar(16) NOT NULL CHECK (tier IN ('COLD','WARM','HOT')),
                ephemeral boolean NOT NULL,
                driver_spec jsonb NOT NULL,
                created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(cluster, name)
            );
            CREATE UNIQUE INDEX storage_nodes_endpoint_unique ON storage_nodes ((driver_spec->>'endpoint'));
            CREATE UNIQUE INDEX storage_clusters_name_unique ON storage_clusters(name);
        """)

        session.execute(
            "ALTER TABLE compute_machine_volumes ADD COLUMN storage_backend "
            "varchar(16) NOT NULL DEFAULT 'local' "
            "CHECK (storage_backend IN ('local', 'rawstor'))"
        )
        # Pinned at placement so the pool_volume target never reads storage.
        session.execute(
            "ALTER TABLE compute_machine_volumes "
            "ADD COLUMN storage_location varchar(255) DEFAULT NULL, "
            "ADD COLUMN storage_policy jsonb NOT NULL DEFAULT '{}'::jsonb"
        )

        # The RawStor disks as builder instances: a row exists exactly while
        # the disk is placed on a RawStor pool, so the SDK finds new, changed
        # and deleted objects by SQL. The rows are kept by storage.Volume.
        session.execute("""
            CREATE TABLE storage_volumes (
                uuid uuid PRIMARY KEY
                    REFERENCES compute_machine_volumes(uuid) ON DELETE CASCADE,
                cluster uuid NOT NULL,
                builder uuid,
                agent uuid,
                project_id uuid NOT NULL,
                size integer NOT NULL,
                storage_pool varchar(255) NOT NULL,
                storage_location varchar(255) NOT NULL,
                storage_policy jsonb NOT NULL,
                status varchar(32) NOT NULL DEFAULT 'NEW',
                created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX storage_volumes_builder_idx ON storage_volumes(builder);
            CREATE INDEX storage_volumes_cluster_idx ON storage_volumes(cluster);
        """)

        # Rebuild existing volume resources with the RawStor-capable payload.
        session.execute(
            "UPDATE compute_machine_volumes SET updated_at=CURRENT_TIMESTAMP"
        )

    def downgrade(self, session):
        if session.execute(
            "SELECT 1 FROM storage_clusters WHERE nodes > 0 LIMIT 1"
        ).fetchone():
            raise ValueError("Delete managed OST clusters before downgrading")
        session.execute(
            "DROP TABLE storage_volumes; "
            "ALTER TABLE compute_machine_volumes DROP COLUMN storage_policy, "
            "DROP COLUMN storage_location, DROP COLUMN storage_backend; "
            "DROP TABLE storage_pools; DROP TABLE storage_nodes; DROP TABLE storage_clusters;"
        )


migration_step = MigrationStep()
