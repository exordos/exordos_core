# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0

import pathlib

from restalchemy.storage.sql import migrations

MIGRATIONS = pathlib.Path(__file__).parents[4] / "migrations"


def test_sdn_migrations_follow_master():
    engine = migrations.MigrationEngine(migrations_path=str(MIGRATIONS))
    chain = [
        "0006-disk-scheduling-resources-96f43b.py",
        "0007-repo-manual-refresh-a2b9da.py",
        "0008-backfill-volume-storage-pool-4a14df.py",
        "0009-add-managed-token-metadata-8c42f019.py",
        "0010-node-power-state-8c74f270.py",
        "0011-backfill-pool-machine-power-state-f1ad94.py",
        "0012-iam-pkce-3e8a1472.py",
        "0013-realm-scoped-dns-5bd99b.py",
        "0014-manifest-description-4e83cda1.py",
        "0015-element-manifest-tags-324ac8.py",
        "0016-iam-email-change-132dfbf1.py",
        "0017-spiffe-authorities-2f5766.py",
        "0018-rawstor-storage-0b42fe.py",
        "0019-network-sdn-9e41c7.py",
        "0020-paas-networking-485e71.py",
        "0021-evpn-egress-policy-c3a4f1.py",
        "0022-cloud-connections-74db81.py",
        "0023-routed-networks-a7162c.py",
        "0024-subnet-placement-f3cf12.py",
    ]
    assert engine.get_latest_migration() == chain[-1]
    steps = engine.get_all_migrations()
    for parent, child in zip(chain, chain[1:], strict=False):
        assert steps[child]["depends"] == [parent]
