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

import pathlib
import runpy
from unittest import mock
import uuid

from gcl_sdk.agents.universal.dm import models as ua
from gcl_sdk.infra.dm import models as infra
from gcl_sdk.paas.dm import services
import pytest
from restalchemy.dm import filters
from restalchemy.storage.sql import engines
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
    node_set = compute.NodeSet(
        name="target-set",
        project_id=constants.ZERO_UUID,
        cores=1,
        ram=1024,
        replicas=0,
        disk_spec=infra.SetRootDiskSpec(
            size=1, image="https://example.com/base.raw.zst"
        ),
    )
    node_set.insert()
    ns_builder = node_set_builder.NodeSetBuilderService(
        node_set_models.NodeSet, project_id=constants.ZERO_UUID
    )

    ns_builder._iteration()

    def scale(replicas):
        current = compute.NodeSet.objects.get_one({"uuid": node_set.uuid})
        current.replicas = replicas
        current.update()
        ns_builder._iteration()
        return ua.TargetResource.objects.get_all(
            filters={"master": node_set.uuid, "kind": "set_agent_node"}
        )

    def add_node(register=True, node_uuid=None):
        current = compute.NodeSet.objects.get_one({"uuid": node_set.uuid})
        with mock.patch.object(node_set_models, "sys_uuid", wraps=uuid) as ids:
            ids.uuid4.return_value = node_uuid or uuid.uuid4()
            resources = scale(current.replicas + 1)
        resource = next(r for r in resources if str(r.uuid) not in current.nodes)
        ua.Resource(
            uuid=resource.uuid,
            kind=resource.kind,
            res_uuid=resource.res_uuid,
            value={**resource.value, "status": "ACTIVE", "default_network": {}},
            status="ACTIVE",
            hash=resource.hash,
            full_hash="ack-" + resource.hash,
        ).insert()
        ns_builder._iteration()
        if register:
            ua.UniversalAgent(
                uuid=resource.uuid, node=resource.uuid, name="target-agent"
            ).insert()
        return resource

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

    builder._iteration()
    acknowledge()
    return instance, builder, first, add_node, derivatives, acknowledge, scale


def test_node_set_growth_updates_existing_targets(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge, _ = node_set_resource
    original = derivatives()[0]
    second = add_node()

    with mock.patch.object(
        targets.NodeSetTarget,
        "registered_target_nodes",
        side_effect=AssertionError("Tracked rebuild must reuse the loaded NodeSet"),
    ) as load_nodes:
        builder._iteration()
    load_nodes.assert_not_called()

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


def test_update_retries_if_agent_readiness_changes_after_check(node_set_resource):
    instance, builder, _, _, derivatives, _, _ = node_set_resource
    original = derivatives()[0]
    instance = type(instance).objects.get_one({"uuid": instance.uuid})
    instance.path = "/updated-target"
    instance.update()

    with mock.patch.object(
        targets, "all_agents_registered", side_effect=[True, False]
    ) as agents:
        builder._iteration()
    assert agents.call_count == 2
    assert [resource.uuid for resource in derivatives()] == [original.uuid]

    builder._iteration()
    assert [resource.value["path"] for resource in derivatives()] == [instance.path]


def test_upgrade_registers_existing_node_set_targets(node_set_resource):
    instance, builder, first, add_node, derivatives, _, _ = node_set_resource
    # Simulate an existing installation with derivatives but no subscription.
    watcher = instance.to_ua_resource().res_uuid
    ua.PlainTrackedResource.objects.get_one({"watcher": watcher}).delete()
    second = add_node()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid}

    path = (
        pathlib.Path(__file__).parents[4]
        / "migrations/0018-track-node-set-targets-e83917.py"
    )
    with engines.engine_factory.get_engine().session_manager() as session:
        runpy.run_path(str(path))["migration_step"].upgrade(session)
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid, second.uuid}

    third = add_node()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid, second.uuid, third.uuid}


def test_update_waits_if_node_set_is_in_another_project(node_set_resource):
    instance, builder, first, _, derivatives, _, _ = node_set_resource
    original = derivatives()[0]
    node_set = compute.NodeSet.objects.get_one(
        filters={"uuid": filters.EQ(first.master)}
    )
    node_set.properties["project_id"].set_value_force(uuid.uuid4())
    node_set.update()

    instance = type(instance).objects.get_one({"uuid": instance.uuid})
    instance.path = "/updated-target"
    instance.update()
    builder._iteration()

    assert [resource.uuid for resource in derivatives()] == [original.uuid]


@pytest.mark.parametrize("target_kind", ["node", "node_set"])
def test_old_node_set_is_ignored_while_new_target_is_unready(
    node_set_resource, target_kind
):
    instance, builder, first, add_node, derivatives, _, _ = node_set_resource
    add_node()
    instance = type(instance).objects.get_one({"uuid": instance.uuid})
    if target_kind == "node":
        instance.target = targets.NodeTarget(node=uuid.uuid4())
    else:
        old_set = compute.NodeSet.objects.get_one({"uuid": first.master})
        new_set = compute.NodeSet(
            name="pending-target-set",
            project_id=old_set.project_id,
            cores=old_set.cores,
            ram=old_set.ram,
            disk_spec=old_set.disk_spec,
        )
        new_set.insert()
        instance.target = targets.NodeSetTarget(node_set=new_set.uuid)
    instance.update()

    builder._iteration()

    assert {resource.agent for resource in derivatives()} == {first.uuid}


def test_node_set_shrink_removes_only_departed_targets(node_set_resource):
    _, builder, first, add_node, derivatives, acknowledge, scale = node_set_resource
    second = add_node()
    builder._iteration()
    acknowledge()
    assert {r.agent for r in derivatives()} == {first.uuid, second.uuid}
    retained = scale(1)[0]
    original = next(r for r in derivatives() if r.agent == retained.uuid)

    builder._iteration()

    children = derivatives()
    assert {r.agent for r in children} == {retained.uuid}
    assert children[0].uuid == original.uuid
    assert children[0].created_at == original.created_at


def test_node_set_target_retries_after_agent_registration(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge, _ = node_set_resource
    original = derivatives()[0]
    second = add_node(register=False)
    third = add_node()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid}
    assert derivatives()[0].created_at == original.created_at
    ua.UniversalAgent(uuid=second.uuid, node=second.uuid, name="late-agent").insert()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {first.uuid, second.uuid, third.uuid}
    assert (
        type(instance).objects.get_one({"uuid": instance.uuid}).status == "IN_PROGRESS"
    )
    acknowledge()
    assert (
        type(instance)
        .objects.get_one(filters={"uuid": filters.EQ(instance.uuid)})
        .status
        == "ACTIVE"
    )


def test_node_set_target_survives_zero_members(node_set_resource):
    instance, builder, _, add_node, derivatives, acknowledge, scale = node_set_resource
    scale(0)
    builder._iteration()
    assert derivatives() == []
    stored = type(instance).objects.get_one(filters={"uuid": filters.EQ(instance.uuid)})
    assert stored.status == "IN_PROGRESS"

    second = add_node()
    builder._iteration()
    assert {r.agent for r in derivatives()} == {second.uuid}
    acknowledge()


@pytest.mark.parametrize("node_set_resource", ["service"], indirect=True)
@pytest.mark.parametrize(
    "field, value", [("user", "nobody"), ("target_status", "disabled")]
)
def test_service_waits_for_current_version_to_be_applied(
    node_set_resource, field, value
):
    instance, builder, _, _, derivatives, _, _ = node_set_resource
    original = derivatives()[0]
    instance = res_models.Service.objects.get_one({"uuid": instance.uuid})
    assert instance.status == "ACTIVE"

    setattr(instance, field, value)
    instance.update()
    builder._iteration()

    updated = derivatives()[0]
    assert updated.uuid == original.uuid
    assert updated.value[field] == value
    assert (
        res_models.Service.objects.get_one({"uuid": instance.uuid}).status
        == "IN_PROGRESS"
    )

    actual = ua.Resource.objects.get_one({"uuid": updated.uuid, "kind": updated.kind})
    actual.value = {**updated.value, "status": "ACTIVE"}
    actual.hash = updated.hash
    actual.full_hash = "ack-" + updated.hash
    actual.update()
    builder._iteration()

    assert (
        res_models.Service.objects.get_one({"uuid": instance.uuid}).status == "ACTIVE"
    )


@pytest.mark.parametrize("node_set_resource", ["service"], indirect=True)
def test_monopoly_service_keeps_one_existing_member(node_set_resource):
    instance, builder, first, add_node, derivatives, acknowledge, scale = (
        node_set_resource
    )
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

    scale(1)
    builder._iteration()
    assert {r.agent for r in derivatives()} == {second.uuid}


@pytest.mark.parametrize("node_set_resource", ["config"], indirect=True)
def test_new_config_waits_for_empty_node_set(node_set_resource):
    _, builder, first, add_node, _, _, scale = node_set_resource
    node_set_uuid = first.master
    scale(0)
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
    third = add_node()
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
    assert {r.agent for r in children} == {second.uuid, third.uuid}


@pytest.mark.parametrize("node_set_resource", ["config"], indirect=True)
def test_config_recovers_active_status_when_unready_member_leaves(node_set_resource):
    instance, builder, first, add_node, derivatives, _, scale = node_set_resource
    # The NodeSet builder retains the lowest UUID on shrink.
    add_node(node_uuid=uuid.UUID(int=2**128 - 1))
    builder._iteration()
    assert (
        config.Config.objects.get_one({"uuid": instance.uuid}).status == "IN_PROGRESS"
    )

    retained = scale(1)[0]
    builder._iteration()
    assert {render.agent for render in derivatives()} == {retained.uuid}
    assert config.Config.objects.get_one({"uuid": instance.uuid}).status == "ACTIVE"


def test_unchanged_membership_skips_savepoint(node_set_resource, monkeypatch):
    _, builder, *_ = node_set_resource
    monkeypatch.setattr(
        sql_utils,
        "savepoint",
        lambda: pytest.fail("Unchanged membership opened a savepoint"),
    )
    builder._iteration()


@pytest.mark.parametrize("node_set_resource", ["config"], indirect=True)
def test_outdated_retained_render_does_not_mark_growing_config_active(
    node_set_resource,
):
    instance, builder, first, add_node, derivatives, _, _ = node_set_resource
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
