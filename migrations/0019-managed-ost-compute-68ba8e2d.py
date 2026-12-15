#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0018-rawstor-storage-0b42fe.py"]

    @property
    def migration_id(self):
        return "68ba8e2d-14f3-4c28-b264-1e425879217a"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute(
            "ALTER TABLE storage_clusters "
            "ADD COLUMN nodes integer NOT NULL DEFAULT 0 CHECK (nodes >= 0), "
            "ADD COLUMN size integer NOT NULL DEFAULT 10 CHECK (size > 0), "
            "ADD COLUMN cpu integer NOT NULL DEFAULT 2 CHECK (cpu BETWEEN 1 AND 4096), "
            "ADD COLUMN ram integer NOT NULL DEFAULT 2048 CHECK (ram > 0)"
        )

        session.execute(
            "ALTER TABLE node_volumes ADD COLUMN local_only boolean NOT NULL DEFAULT false"
        )

    def downgrade(self, session):
        if session.execute(
            "SELECT 1 FROM storage_clusters WHERE nodes > 0 LIMIT 1"
        ).fetchone():
            raise ValueError("Delete managed OST clusters before downgrading")
        session.execute("ALTER TABLE node_volumes DROP COLUMN local_only")
        session.execute(
            "ALTER TABLE storage_clusters DROP COLUMN nodes, DROP COLUMN size, "
            "DROP COLUMN cpu, DROP COLUMN ram"
        )


migration_step = MigrationStep()
