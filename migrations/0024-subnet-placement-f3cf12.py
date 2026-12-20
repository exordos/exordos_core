# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0023-routed-networks-a7162c.py"]

    @property
    def migration_id(self):
        return "f3cf1201-b87b-45d5-bf42-8e2d9cb9bd6d"

    def upgrade(self, session):
        # Some development installs already used the subnet-only schema.
        # Older installs kept the effective gateway defaults only in definition.
        session.execute("""
            DO $$ BEGIN
                IF to_regclass('network_segments') IS NOT NULL THEN
                    UPDATE compute_subnets s SET gateway = n.definition->'gateway'
                    FROM network_segments n
                    WHERE s.uuid = n.subnet AND n.definition->'gateway' IS NOT NULL;
                    DROP TABLE network_segments;
                END IF;
            END $$
        """)
        session.execute(
            "CREATE INDEX IF NOT EXISTS compute_subnets_logical_network "
            "ON compute_subnets(logical_network) WHERE logical_network IS NOT NULL"
        )
        session.execute("""
            UPDATE compute_networks SET driver_state = driver_state - 'routed_segments'
            WHERE driver_state ? 'routed_segments'
        """)
        session.execute("""
            UPDATE compute_networks SET driver_state = driver_state - 'subnets'
            WHERE driver_spec->>'driver' = 'routed' AND driver_state ? 'subnets'
        """)

    def downgrade(self, session):
        session.execute("DROP INDEX compute_subnets_logical_network")
        session.execute("""CREATE TABLE network_segments (
            uuid UUID PRIMARY KEY, project_id UUID NOT NULL,
            name VARCHAR(255) NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL,
            network UUID NOT NULL REFERENCES compute_networks(uuid),
            local_network UUID NOT NULL REFERENCES compute_networks(uuid),
            subnet UUID NOT NULL UNIQUE REFERENCES compute_subnets(uuid) DEFERRABLE INITIALLY DEFERRED,
            definition JSONB NOT NULL, status VARCHAR(32) NOT NULL DEFAULT 'IN_PROGRESS',
            error TEXT NOT NULL DEFAULT ''
        )""")
        session.execute("""
            INSERT INTO network_segments (uuid, project_id, name, created_at, updated_at,
                network, local_network, subnet, definition, status, error)
            SELECT s.uuid, s.project_id, s.name, s.created_at, s.updated_at,
                s.logical_network, s.network, s.uuid,
                jsonb_build_object('driver_spec', n.driver_spec,
                    'hypervisors', s.hypervisors, 'gateway', s.gateway)
                || CASE WHEN n.owner_network IS NULL THEN jsonb_build_object('subnet', s.uuid)
                        ELSE '{}'::jsonb END,
                s.status, s.error
            FROM compute_subnets s JOIN compute_networks n ON n.uuid = s.network
            WHERE s.logical_network IS NOT NULL
        """)
        session.execute("""
            UPDATE compute_networks n SET driver_state = n.driver_state
                || jsonb_build_object('routed_segments', imports.members)
            FROM (SELECT network, jsonb_object_agg(uuid::text, logical_network) AS members
                  FROM compute_subnets WHERE logical_network IS NOT NULL GROUP BY network) imports
            WHERE n.uuid = imports.network AND n.owner_network IS NULL
        """)


migration_step = MigrationStep()
