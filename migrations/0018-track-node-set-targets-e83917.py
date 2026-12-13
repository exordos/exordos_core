#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0017-spiffe-authorities-2f5766.py"]

    @property
    def migration_id(self):
        return "e83917cb-840b-4acb-b314-042d4a507891"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        # Existing targets predate NodeSet tracking. A regular builder update
        # registers the dependency and reconciles any missed membership changes.
        for table in ("config_configs", "em_services"):
            session.execute(
                f"UPDATE {table} SET updated_at = CURRENT_TIMESTAMP "
                "WHERE target->>'kind' = 'node_set'",
                None,
            )

    def downgrade(self, session):
        # No schema or desired state was changed.
        pass


migration_step = MigrationStep()
