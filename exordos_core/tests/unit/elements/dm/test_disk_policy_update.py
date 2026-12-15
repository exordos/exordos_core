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

from unittest import mock
import uuid

import pytest

from exordos_core.compute.dm import models as compute
from exordos_core.elements.dm import models as em


@pytest.mark.parametrize(
    "prefix,model",
    [("$core.compute.nodes", compute.Node), ("$core.compute.sets", compute.NodeSet)],
)
def test_em_rejects_policy_change_before_saving_target(prefix, model):
    spec = {"kind": "root_disk", "image": "https://example.com/root.raw", "size": 10}
    node = model.restore_from_simple_view(
        name="vm", project_id=uuid.uuid4(), cores=1, ram=512, disk_spec=spec
    )
    resource = em.Resource(
        uuid=node.uuid,
        name="vm",
        element=em.Element(name="core", version="1.0.0", link="$core"),
        resource_link_prefix=prefix,
        value={"disk_spec": spec},
    )
    with mock.patch.object(
        model, "objects", mock.Mock(get_one_or_none=mock.Mock(return_value=node))
    ):
        with pytest.raises(compute.ImmutableDiskPolicyError):
            resource.update_dm({"value": {"disk_spec": {**spec, "ephemeral": False}}})
        assert resource.value["disk_spec"] == spec
        with pytest.raises(compute.DiskShrinkNotSupportedError):
            resource.update_dm({"value": {"disk_spec": {**spec, "size": 9}}})
        assert resource.value["disk_spec"] == spec
        default_disk = {"kind": "root_disk", "image": spec["image"]}
        resource.update_dm({"value": {"disk_spec": default_disk}})
        assert resource.value["disk_spec"] == default_disk
        resource.update_dm({"value": {"disk_spec": {**spec, "size": 12}}})
        assert resource.value["disk_spec"]["size"] == 12

        manifest = em.Manifest(
            name="core",
            version="1.0.0",
            resources={prefix: {"vm": {"disk_spec": {**spec, "ephemeral": False}}}},
        )
        engine = mock.MagicMock()
        table = mock.Mock()
        table.select.return_value.rows = [dict(resource)]
        with (
            mock.patch.object(
                em.engines.engine_factory, "get_engine", return_value=engine
            ),
            mock.patch.object(em._EngineResource, "get_table", return_value=table),
            mock.patch.object(
                em, "LinkResolver", return_value=mock.Mock(full_link_original=prefix)
            ),
            mock.patch.object(em.Resource, "save") as save,
        ):
            with pytest.raises(compute.ImmutableDiskPolicyError):
                manifest.apply_resources(resource.element)
            save.assert_not_called()
            assert resource.value["disk_spec"]["size"] == 12


@pytest.mark.parametrize("size", [None, 0, -1, True, "10"])
def test_invalid_updated_disk_size_is_a_validation_error(size):
    from restalchemy.common import exceptions

    old = {"kind": "root_disk", "size": 10}
    new = {"kind": "root_disk", "size": size}
    with pytest.raises(exceptions.ValidationErrorException):
        compute.validate_disk_policy_update(old, new)
