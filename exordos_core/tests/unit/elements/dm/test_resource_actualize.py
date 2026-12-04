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

import datetime
from unittest import mock

import pytest

from exordos_core.elements.dm import models as em


@pytest.fixture
def resource():
    element = em.Element(name="test", version="1.0.0", status="ACTIVE", link="$test")
    resource = em.Resource(
        element=element,
        name="test",
        resource_link_prefix="$test.types.test",
        value={"name": "test"},
    )
    state = resource.render_target_state()
    hash_value = em.sdk_utils.calculate_hash(state)
    target = em.sdk_models.TargetResource(
        uuid=resource.uuid,
        kind="test",
        value=state,
        hash=hash_value,
        full_hash=hash_value,
        tracked_at=resource.updated_at,
    )
    resource.target_resource = target
    resource.full_hash = hash_value
    return em.Resource.restore_row(dict(resource))


@pytest.mark.parametrize(
    "change", [None, "status", "full_hash", "target_hash", "tracked_at"]
)
def test_actualize_preserves_updates(resource, change):
    if change == "status":
        resource.status = "ACTIVE"
    elif change == "full_hash":
        resource.full_hash = "old"
    elif change == "target_hash":
        resource.target_resource.hash = "old"
    elif change == "tracked_at":
        resource.target_resource.tracked_at = resource.updated_at - datetime.timedelta(
            seconds=1
        )
    before = resource.updated_at
    with (
        mock.patch.object(em.Resource, "_find_actual_resource", return_value=None),
        mock.patch.object(em.Resource, "update") as update,
        mock.patch.object(em.sdk_models.TargetResource, "update") as target_update,
    ):
        resource.actualize()
    assert update.call_count == (change == "status")
    assert target_update.call_count == (change in ("target_hash", "tracked_at"))
    assert resource.updated_at == before


@pytest.mark.parametrize("orphan", [False, True])
def test_actualize_saves_new_target_link_once(resource, orphan):
    target = resource.target_resource
    resource.target_resource = None
    with (
        mock.patch.object(
            em.Resource, "kind", new_callable=mock.PropertyMock, return_value="test"
        ),
        mock.patch.object(em.Resource, "_find_actual_resource", return_value=None),
        mock.patch.object(em.Resource, "update") as update,
        mock.patch.object(
            em.orm.ObjectCollection, "get_all", return_value=[target] if orphan else []
        ),
        mock.patch.object(em.sdk_models.TargetResource, "insert") as insert,
    ):
        resource.actualize()
    update.assert_called_once_with()
    assert insert.call_count == (not orphan)
    assert resource.target_resource is not None


@pytest.mark.parametrize("already_linked", [False, True])
def test_actualize_saves_actual_changes(resource, already_linked):
    actual = em.sdk_models.Resource(
        uuid=resource.uuid,
        kind="test",
        value={},
        full_hash="actual-hash",
    )
    if already_linked:
        resource.actual_resource = actual
        resource = em.Resource.restore_row(dict(resource))
    with (
        mock.patch.object(em.Resource, "_find_actual_resource", return_value=actual),
        mock.patch.object(em.Resource, "update") as update,
        mock.patch.object(em.sdk_models.TargetResource, "update") as target_update,
    ):
        resource.actualize()
    update.assert_called_once_with()
    target_update.assert_called_once_with()
    assert resource.actual_resource is actual
    assert resource.full_hash == "actual-hash"
