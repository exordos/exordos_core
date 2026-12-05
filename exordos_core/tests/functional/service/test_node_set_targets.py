# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import uuid

from gcl_sdk.agents.universal.dm import models as ua
from gcl_sdk.infra.dm import models as infra
from gcl_sdk.paas.dm import services
import pytest
from restalchemy.dm import filters
from restalchemy.storage.sql import utils as sql_utils

from exordos_core.common import constants
from exordos_core.common.dm import targets
from exordos_core.compute.builders import node_set as node_set_builder
from exordos_core.compute.dm import models as compute
from exordos_core.compute.node_set.dm import models as node_set_models
from exordos_core.config import service as config_service
from exordos_core.config.dm import models as config
from exordos_core.elements.builders import service as service_builder
from exordos_core.elements.dm import res_models


@pytest.fixture(params=["config", "service"])
def node_set_resource(request, user_api):
    disk = infra.RootDiskSpec(size=1, image="https://example.com/base.raw.zst")
    node_set = compute.NodeSet(
        name="target-set",
        project_id=constants.ZERO_UUID,
        cores=1,
        ram=1024,
        replicas=1,
        disk_spec=infra.SetRootDiskSpec(
            size=1, image="https://example.com/base.raw.zst"
        ),
    )
    node_set.insert()
    node_set.to_ua_resource().insert()
    ns_builder = node_set_builder.NodeSetBuilderService(
        node_set_models.NodeSet, project_id=constants.ZERO_UUID
    )

    def add_node(register=True, node_uuid=None):
        node = compute.Node(
            uuid=node_uuid or uuid.uuid4(),
            name="target-node",
            project_id=constants.ZERO_UUID,
            cores=1,
            ram=1024,
            disk_spec=disk,
            node_set=node_set.uuid,
        )
        node.insert()
        if register:
            ua.UniversalAgent(
                uuid=node.uuid, node=node.uuid, name="target-agent"
            ).insert()
        return node

    first = add_node()
    target = targets.NodeSetTarget(node_set=node_set.uuid)
    if request.param == "config":
        instance = config.Config(
            name="target-config",
            project_id=constants.ZERO_UUID,
            path="/etc/target.txt",
            target=target,
            body=config.TextBodyConfig(content="target contents"),
        )
        builder = config_service.ConfigServiceBuilder()
        kind = "render"
    else:
        instance = res_models.Service(
            name="target-service",
            project_id=constants.ZERO_UUID,
            path="/usr/bin/sleep infinity",
            target=target,
            service_type=services.ServiceTypeSimple(),
        )
        builder = service_builder.ServiceNodeBuilder()
        kind = "service_agent_node"
    instance.insert()

    def derivatives():
        return ua.TargetResource.objects.get_all(
            filters={
                "master": filters.EQ(instance.uuid),
                "kind": filters.EQ(kind),
            }
        )

    def acknowledge():
        for resource in derivatives():
            actual = ua.Resource.objects.get_one_or_none(
                filters={
                    "uuid": filters.EQ(resource.uuid),
                    "kind": filters.EQ(kind),
                }
            )
            if actual is None:
                actual = ua.Resource(
                    uuid=resource.uuid,
                    kind=kind,
                    res_uuid=resource.res_uuid,
                    node=resource.agent,
                    value={**resource.value, "status": "ACTIVE"},
                    status="ACTIVE",
                    hash=resource.hash,
                    full_hash="ack-" + resource.hash,
                )
                actual.insert()
        builder._iteration()

    orig_iteration = builder._iteration

    def run_iteration():
        ns_builder._sync_node_set_membership()
        orig_iteration()

    builder._iteration = run_iteration

    builder._iteration()
    acknowledge()
    return instance, builder, first, add_node, derivatives, acknowledge


def test_node_set_growth_updates_existing_targets(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge = node_set_resource
    original = derivatives()[0]
    second = add_node()

    builder._iteration()

    children = derivatives()
    assert {r.agent for r in children} == {first.uuid, second.uuid}
    assert (
        next(r for r in children if r.agent == first.uuid).created_at
        == original.created_at
    )
    assert (
        type(instance)
        .objects.get_one(filters={"uuid": filters.EQ(instance.uuid)})
        .status
        == "IN_PROGRESS"
    )

    acknowledge()
    assert (
        type(instance)
        .objects.get_one(filters={"uuid": filters.EQ(instance.uuid)})
        .status
        == "ACTIVE"
    )
    unchanged = {r.uuid: r.updated_at for r in derivatives()}
    builder._iteration()
    assert {r.uuid: r.updated_at for r in derivatives()} == unchanged


def test_foreign_node_set_growth_does_not_add_targets(node_set_resource):
    _, builder, first, add_node, derivatives, _ = node_set_resource
    node_set = compute.NodeSet.objects.get_one(
        filters={"uuid": filters.EQ(first.node_set)}
    )
    node_set.properties["project_id"].set_value_force(uuid.uuid4())
    node_set.update()

    add_node()
    builder._iteration()

    assert {resource.agent for resource in derivatives()} == {first.uuid}


def test_node_set_shrink_removes_only_departed_targets(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge = node_set_resource
    second = add_node()
    builder._iteration()
    acknowledge()
    assert {r.agent for r in derivatives()} == {first.uuid, second.uuid}
    original = next(r for r in derivatives() if r.agent == first.uuid)
    second.node_set = None
    second.update()

    builder._iteration()

    children = derivatives()
    assert {r.agent for r in children} == {first.uuid}
    assert children[0].uuid == original.uuid
    assert children[0].created_at == original.created_at


def test_node_set_target_retries_after_agent_registration(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge = node_set_resource
    original = derivatives()[0]
    second = add_node(register=False)
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid}
    assert derivatives()[0].created_at == original.created_at
    assert (
        type(instance)
        .objects.get_one(filters={"uuid": filters.EQ(instance.uuid)})
        .status
        == "IN_PROGRESS"
    )

    ua.UniversalAgent(uuid=second.uuid, node=second.uuid, name="late-agent").insert()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid, second.uuid}
    acknowledge()
    assert (
        type(instance)
        .objects.get_one(filters={"uuid": filters.EQ(instance.uuid)})
        .status
        == "ACTIVE"
    )


def test_node_set_target_survives_zero_members(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge = node_set_resource
    first.node_set = None
    first.update()
    builder._iteration()
    assert derivatives() == []
    stored = type(instance).objects.get_one(filters={"uuid": filters.EQ(instance.uuid)})
    assert stored.status == "IN_PROGRESS"

    second = add_node()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {second.uuid}
    acknowledge()


@pytest.mark.parametrize("node_set_resource", ["service"], indirect=True)
def test_monopoly_service_keeps_one_existing_member(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge = node_set_resource
    instance = type(instance).objects.get_one(
        filters={"uuid": filters.EQ(instance.uuid)}
    )
    instance.service_type = services.ServiceTypeMonopoly()
    instance.update()
    builder._iteration()
    acknowledge()
    original = derivatives()[0]

    second = add_node(node_uuid=uuid.UUID(int=1))
    builder._iteration()
    assert len(derivatives()) == 1
    assert derivatives()[0].agent == first.uuid
    assert derivatives()[0].created_at == original.created_at

    instance = type(instance).objects.get_one(
        filters={"uuid": filters.EQ(instance.uuid)}
    )
    instance.path = "/usr/bin/sleep 42"
    instance.update()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid}

    first.node_set = None
    first.update()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {second.uuid}


@pytest.mark.parametrize("node_set_resource", ["config"], indirect=True)
def test_new_config_waits_for_empty_node_set(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge = node_set_resource
    node_set_uuid = first.node_set
    first.node_set = None
    first.update()
    builder._iteration()
    waiting = config.Config(
        name="waiting-config",
        project_id=constants.ZERO_UUID,
        path="/etc/waiting.txt",
        target=targets.NodeSetTarget(node_set=node_set_uuid),
        body=config.TextBodyConfig(content="waiting"),
    )
    waiting.insert()
    builder._iteration()
    assert config.Config.objects.get_one({"uuid": waiting.uuid}).status == "NEW"

    second = add_node(register=False)
    builder._iteration()
    stored = config.Config.objects.get_one(filters={"uuid": filters.EQ(waiting.uuid)})
    assert stored.status == "NEW"
    ua.UniversalAgent(uuid=second.uuid, node=second.uuid, name="late-agent").insert()
    builder._iteration()
    children = ua.TargetResource.objects.get_all(
        filters={
            "master": filters.EQ(waiting.uuid),
            "kind": filters.EQ("render"),
        }
    )
    assert {r.agent for r in children} == {second.uuid}


@pytest.mark.parametrize("node_set_resource", ["config"], indirect=True)
def test_config_recovers_active_status_when_unready_member_leaves(node_set_resource):
    instance, builder, first, add_node, derivatives, _ = node_set_resource
    second = add_node()
    builder._iteration()
    assert (
        config.Config.objects.get_one({"uuid": instance.uuid}).status == "IN_PROGRESS"
    )

    second.delete()
    builder._iteration()
    assert {render.agent for render in derivatives()} == {first.uuid}
    assert config.Config.objects.get_one({"uuid": instance.uuid}).status == "ACTIVE"


@pytest.mark.parametrize("node_set_resource", ["config"], indirect=True)
def test_unchanged_config_membership_skips_savepoint(node_set_resource, monkeypatch):
    _, builder, _, _, _, _ = node_set_resource
    monkeypatch.setattr(
        sql_utils,
        "savepoint",
        lambda: pytest.fail("Unchanged config membership opened a savepoint"),
    )
    builder._iteration()


@pytest.mark.parametrize("node_set_resource", ["config"], indirect=True)
def test_outdated_retained_render_does_not_mark_growing_config_active(
    node_set_resource,
):
    instance, builder, first, add_node, derivatives, _ = node_set_resource
    first_render = derivatives()[0]
    actual = ua.Resource.objects.get_one(
        filters={"uuid": filters.EQ(first_render.uuid), "kind": filters.EQ("render")}
    )
    actual.full_hash = "outdated-" + first_render.hash
    actual.update()

    second = add_node()
    builder._iteration()

    assert {render.agent for render in derivatives()} == {first.uuid, second.uuid}
    assert (
        config.Config.objects.get_one({"uuid": instance.uuid}).status == "IN_PROGRESS"
    )
