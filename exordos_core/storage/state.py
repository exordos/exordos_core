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

"""Storage policy and capacity inventory snapshots sent to the core agent."""

from gcl_sdk.agents.universal.drivers import pool


def agent_driver_spec(cluster, nodes, policies):
    """Build the typed aggregate from already fetched domain objects."""
    spec = cluster.driver_spec.dump_to_simple_view()
    from exordos_core.storage import tls

    spec["tls"] = tls.bundle("mds", cluster.uuid, cluster.agent)
    spec["nodes"] = {
        str(node.uuid): {
            "endpoint": node.driver_spec.endpoint,
            "failure_domain_path": node.driver_spec.failure_domain_path,
        }
        for node in nodes
        if node.agent is None or node.status == "ACTIVE"
    }
    spec["pools"] = {
        str(policy.uuid): {
            **{
                field: getattr(policy, field) for field in ("name", "tier", "ephemeral")
            },
            **{
                field: getattr(policy.driver_spec, field)
                for field in ("mirrors", "failure_domain")
            },
        }
        for policy in policies
    }
    return pool.RawstorStorageClusterAgentSpec.restore_from_simple_view(**spec)
