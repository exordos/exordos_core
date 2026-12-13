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
import uuid
from unittest import mock

import pytest

from exordos_core.common.dm import targets
from exordos_core.config import service
from exordos_core.config.dm import models


@pytest.mark.parametrize(
    "change",
    [
        {"content": "old content"},
        {"path": "/etc/old"},
        {"mode": "0600"},
        {"owner": "nobody"},
        {"group": "nogroup"},
        {"on_change": models.OnChangeNoAction()},
        {"on_change": models.OnChangeShell.from_command("old-command")},
        {"status": "IN_PROGRESS"},
    ],
)
def test_render_requires_matching_active_state(change):
    fields = {"uuid": uuid.uuid4(), "path": "/etc/config", "content": "new content"}
    target = models.Render(
        **fields, on_change=models.OnChangeShell.from_command("new-command")
    )
    actual_fields = {
        **fields,
        "on_change": models.OnChangeShell.from_command("new-command"),
        "status": "ACTIVE",
    }
    assert target.is_applied_by(models.Render(**actual_fields))
    assert not target.is_applied_by(models.Render(**(actual_fields | change)))
    assert not target.is_applied_by(None)


def test_config_waits_when_no_registered_agents():
    builder = service.ConfigServiceBuilder()
    config = models.Config(
        name="waiting",
        project_id=uuid.uuid4(),
        path="/etc/waiting",
        target=targets.NodeTarget(node=uuid.uuid4()),
        body=models.TextBodyConfig(content="waiting"),
    )
    with (
        mock.patch.object(targets.NodeTarget, "are_owners_alive", return_value=True),
        mock.patch.object(targets, "registered_agents", return_value=set()),
    ):
        assert not builder.can_create_instance_resource(config)
        assert not builder.can_update_instance_resource(config, mock.Mock())
        assert not builder.can_actualize_outdated_instance_resource(config)


def test_config_deletes_when_owners_are_dead():
    builder = service.ConfigServiceBuilder()
    config = mock.Mock()
    config.target.are_owners_alive.return_value = False
    assert not builder.can_create_instance_resource(config)
    config.delete.assert_called_once()
