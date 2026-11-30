#    Copyright 2026 Genesis Corporation.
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

# SECURITY MIGRATION: ROTATES THE BUILT-IN HS256 SIGNING PASSWORD.
# DO NOT REMOVE THIS MIGRATION. BOOTSTRAP APPLIES IT TO EXISTING DATABASES.

import secrets
import uuid

from gcl_iam import algorithms
from restalchemy.storage.sql import migrations


DEFAULT_CLIENT_UUID = "00000000-0000-0000-0000-000000000000"
DEFAULT_HS256_SECRET_UUID = "00000000-0000-0000-0000-000000000001"
# SHA-256 of the historical seed. Leave operator-provided values intact.
LEGACY_SEED_SHA256 = "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b"


class _SigningKeyParameters(tuple):
    def __repr__(self):
        # RestAlchemy logs SQL parameters at DEBUG level.
        return "[REDACTED]"


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0015-element-manifest-tags-324ac8.py"]

    @property
    def migration_id(self):
        return "32ecc7f5-318d-4d29-a211-ae89b7f26d9f"

    @property
    def is_manual(self):
        return True

    def upgrade(self, session):
        # Other clients may still select the built-in HS256 password.
        session.execute(
            """
            UPDATE public.secret_passwords
            SET value = %s, updated_at = CURRENT_TIMESTAMP
            WHERE uuid = %s
              AND encode(sha256(convert_to(value, 'UTF8')), 'hex') = %s
            """,
            _SigningKeyParameters(
                (
                    secrets.token_urlsafe(32),
                    DEFAULT_HS256_SECRET_UUID,
                    LEGACY_SEED_SHA256,
                )
            ),
        )

        client = session.execute(
            """
            SELECT uuid FROM public.iam_clients
            WHERE uuid = %s
              AND signature_algorithm->>'kind' = 'HS256'
              AND signature_algorithm->>'secret_uuid' = %s
            FOR UPDATE
            """,
            (DEFAULT_CLIENT_UUID, DEFAULT_HS256_SECRET_UUID),
        ).fetchone()
        if client is None:
            return

        key_uuid = str(uuid.uuid4())
        private_key = algorithms.generate_rsa_private_key_pem()
        public_key = algorithms.generate_rsa_public_key_pem(private_key)
        session.execute(
            """
            INSERT INTO public.secret_rsa_keys (
                uuid, name, description, project_id, status, constructor,
                private_key, public_key, bitness
            ) VALUES (
                %s, 'iam-default-client-rs256-key',
                'RS256 signing key for the default IAM client',
                %s, 'ACTIVE', '{"kind":"plain"}'::jsonb, %s, %s, 2048
            )
            """,
            _SigningKeyParameters(
                (key_uuid, DEFAULT_CLIENT_UUID, private_key, public_key)
            ),
        )
        session.execute(
            """
            UPDATE public.iam_clients
            SET signature_algorithm = jsonb_build_object(
                    'kind', 'RS256',
                    'secret_uuid', %s::text,
                    'previous_secret_uuid', NULL
                ),
                updated_at = CURRENT_TIMESTAMP
            WHERE uuid = %s
            """,
            (key_uuid, DEFAULT_CLIENT_UUID),
        )

    def downgrade(self, session):
        # The preceding release supports RS256. Keep the generated keys and
        # never reinstate the historical seed on a software rollback.
        pass


migration_step = MigrationStep()
