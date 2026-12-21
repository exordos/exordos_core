#    Copyright 2026 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstarctMigrationStep):
    def __init__(self):
        self._depends = ["0018-rawstor-storage-0b42fe.py"]

    @property
    def migration_id(self):
        return "52a41a1b-fdaa-41be-8dc0-5b7411ba29cb"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            ALTER TABLE public.iam_idp_authorization_info
                ALTER COLUMN state TYPE character varying(4096)
        """)

    def downgrade(self, session):
        session.execute("""
            DO $$
            BEGIN
                LOCK TABLE public.iam_idp_authorization_info
                    IN ACCESS EXCLUSIVE MODE NOWAIT;

                DELETE FROM public.iam_idp_authorization_info
                WHERE length(state) > 256
                  AND expiration_time_at <= (now() AT TIME ZONE 'UTC');

                IF EXISTS (
                    SELECT 1 FROM public.iam_idp_authorization_info
                    WHERE length(state) > 256
                ) THEN
                    RAISE EXCEPTION 'Cannot downgrade IAM: long OIDC states remain';
                END IF;

                ALTER TABLE public.iam_idp_authorization_info
                    ALTER COLUMN state TYPE varchar(256);
            END $$;
        """)


migration_step = MigrationStep()
