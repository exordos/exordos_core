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

import types
from unittest import mock
import uuid

from gcl_sdk.agents.universal.drivers import pool
import pytest
from restalchemy.api import constants as ra_c
from restalchemy.common import exceptions as ra_e

from exordos_core.storage import managed
from exordos_core.storage.builders import cluster as builder_module
from exordos_core.storage.dm import models
from exordos_core.user_api.storage.api import controllers


def cluster(nodes=2, size=20, cpu=2, ram=2048):
    return models.StorageCluster(
        uuid=uuid.uuid4(),
        name="storage",
        nodes=nodes,
        size=size,
        cpu=cpu,
        ram=ram,
        driver_spec=pool.RawstorStorageClusterDriverSpec(endpoint="mds://core:7776/"),
    )


@pytest.mark.parametrize(
    "field,valid,invalid",
    [
        ("nodes", 0, -1),
        ("size", 1, 0),
        ("size", 1000000, 1000001),
        ("cpu", 1, 0),
        ("cpu", 4096, 4097),
        ("ram", 1, 0),
    ],
)
def test_managed_cluster_limits(field, valid, invalid):
    assert getattr(cluster(**{field: valid}), field) == valid
    with pytest.raises(ra_e.TypeError):
        cluster(**{field: invalid})


def test_zero_nodes_does_not_create_anything():
    with mock.patch.object(managed.vs.Variable, "objects") as objects:
        managed.reconcile(cluster(nodes=0))
    objects.get_one_or_none.assert_not_called()


@pytest.mark.parametrize("cpu,ram", [(2, 2048), (4, 4096)])
def test_managed_vms_wait_for_storage_agent_and_reconcile_idempotently(cpu, ram):
    target = cluster(cpu=cpu, ram=ram)
    vms, osts, agents = {}, {}, []

    with (
        mock.patch.object(
            managed.vs.Variable,
            "objects",
            mock.Mock(
                get_one_or_none=mock.Mock(
                    return_value=types.SimpleNamespace(value="urn:images:ost")
                )
            ),
        ),
        mock.patch.object(
            managed.compute.Node,
            "objects",
            mock.Mock(
                get_all=mock.Mock(side_effect=lambda **kwargs: list(vms.values()))
            ),
        ) as node_objects,
        mock.patch.object(
            managed.compute.Node,
            "insert",
            new=lambda self, local_disks_only: vms.setdefault(self.uuid, self),
        ),
        mock.patch.object(
            models.StorageNode,
            "objects",
            mock.Mock(
                get_all=mock.Mock(side_effect=lambda **kwargs: list(osts.values()))
            ),
        ),
        mock.patch.object(
            models.StorageNode,
            "insert",
            new=lambda self: osts.setdefault(self.uuid, self),
        ),
        mock.patch.object(
            managed.ua.UniversalAgent,
            "objects",
            mock.Mock(
                get_all=lambda **kwargs: [
                    a for a in agents if a.node in kwargs["filters"]["node"].value
                ]
            ),
        ),
    ):
        managed.reconcile(target)
        assert len(vms) == 2 and not osts
        for index, node in enumerate(vms.values()):
            assert node.cores == cpu
            assert node.ram == ram
            disks = node.disk_spec.disks
            assert disks[0]["image"] == "urn:images:ost"
            assert disks[0]["size"] == 10
            assert disks[1]["size"] == 20
            assert all(d["tier"] == "WARM" and d["ephemeral"] for d in disks)
            node.default_network = {"ipv4": f"10.100.0.{20 + index}"}
            agents.append(
                types.SimpleNamespace(
                    uuid=uuid.uuid4(),
                    node=node.uuid,
                    status="ACTIVE",
                    list_capabilities=["guest_machine"],
                )
            )
        managed.reconcile(target)
        assert not osts
        for agent in agents:
            agent.list_capabilities.append("storage_node")
        managed.reconcile(target)
        node_objects.get_all.reset_mock()
        managed.reconcile(target)
        node_objects.get_all.assert_called_once()
        assert set(
            node_objects.get_all.call_args.kwargs["filters"]["uuid"].value
        ) == set(vms)
        assert len(vms) == len(osts) == 2
        assert len({n.driver_spec.failure_domain_path for n in osts.values()}) == 2
        for ost in osts.values():
            assert ost.driver_spec.location == f"lvm://rawstor-{ost.uuid}"
            assert ost.driver_spec.endpoint == f"ost://{ost.driver_spec.bind_address}"
            assert ost.agent in {a.uuid for a in agents}


def test_managed_node_cleanup_uses_only_deterministic_vm_ids():
    target = cluster()
    nodes = [mock.Mock() for _ in range(target.nodes)]
    with mock.patch.object(managed.compute.Node, "objects") as objects:
        objects.get_all.return_value = nodes
        managed.delete_nodes(target)
    objects.get_all.assert_called_once()
    assert objects.get_all.call_args.kwargs["filters"]["uuid"].value == [
        managed.vm_uuid(target, i) for i in range(target.nodes)
    ]
    for node in nodes:
        node.delete.assert_called_once()


def test_cluster_deletion_retires_managed_vms_from_its_snapshot():
    target = cluster()
    resource = models.Cluster.restore_from_simple_view(
        **target.dump_to_simple_view()
    ).to_ua_resource()
    service = builder_module.StorageClusterBuilderService(
        uuid=uuid.uuid4(), orch_client=mock.MagicMock()
    )
    service._instance_model = models.Cluster
    with mock.patch.object(builder_module.managed, "delete_nodes") as delete:
        service.pre_delete_instance_resource(resource)
    (retired,) = delete.call_args.args
    assert (retired.uuid, retired.nodes) == (target.uuid, target.nodes)


def test_node_deletion_does_not_retire_vms():
    service = builder_module.StorageClusterBuilderService(
        uuid=uuid.uuid4(), orch_client=mock.MagicMock()
    )
    service._instance_model = models.Node
    with mock.patch.object(builder_module.managed, "delete_nodes") as delete:
        service.pre_delete_instance_resource(mock.MagicMock())
    delete.assert_not_called()


@pytest.mark.parametrize(
    "field,default", [("nodes", 0), ("size", 10), ("cpu", 2), ("ram", 2048)]
)
def test_managed_cluster_fields_are_create_only(field, default):
    resource = controllers.StorageClustersController.__resource__
    create = resource.generate_schema_object(ra_c.CREATE, "3.0.3")
    assert create["properties"][field]["default"] == default
    assert not create["properties"][field].get("readOnly")
    update = resource.generate_schema_object(ra_c.UPDATE, "3.0.3")
    assert update["properties"][field]["readOnly"]
