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

from exordos_core.config import service


def test_config_waits_when_no_registered_agents():
    builder = service.ConfigServiceBuilder()
    config = mock.Mock()
    config.target.are_owners_alive.return_value = True
    config.target.is_tracked_ready.return_value = True
    config.target_nodes.return_value = [uuid.uuid4()]
    with mock.patch.object(service.targets, "registered_agents", return_value=set()):
        assert not builder.can_create_instance_resource(config)


def test_config_deletes_when_owners_are_dead():
    builder = service.ConfigServiceBuilder()
    config = mock.Mock()
    config.target.are_owners_alive.return_value = False
    assert not builder.can_create_instance_resource(config)
    config.delete.assert_called_once()
