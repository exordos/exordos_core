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
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.infra import constants as ic
from gcl_sdk.infra.dm import models as infra_models
import pytest
from restalchemy.common import exceptions

from exordos_core.compute.dm import models
from exordos_core.quota.dm import models as quota_models


class TestNodeInsert:
    def test_reuses_an_existing_key(self):
        # A key may already exist for this uuid (e.g. it's also a local
        # hypervisor's node, which provisions its own key the same way) -
        # go through get_or_create instead of blindly inserting a fresh
        # one and conflicting on the unique node uuid.
        node = models.Node(
            cores=1,
            ram=1024,
            disk_spec=infra_models.RootDiskSpec(image="ubuntu_24.04"),
            project_id=sys_uuid.uuid4(),
        )

        with (
            mock.patch.object(quota_models.QuotaModelMixin, "insert"),
            mock.patch.object(models.Volume, "insert"),
            mock.patch.object(
                ua_models.NodeEncryptionKey, "get_or_create"
            ) as get_or_create,
        ):
            node._insert_node()

        get_or_create.assert_called_once_with(node.uuid, session=None)


class TestVolumeSpeedEphemeralReadOnly:
    """Changing a disk's tier/ephemeral policy after creation would mean
    migrating it to a different storage pool, which isn't implemented -
    updates fail loudly instead of being silently accepted with no actual effect.
    """

    def test_tier_and_ephemeral_are_settable_at_creation(self):
        volume = models.Volume(
            size=10,
            project_id=sys_uuid.uuid4(),
            tier=ic.DiskTier.HOT.value,
            ephemeral=True,
        )

        assert volume.tier == ic.DiskTier.HOT.value
        assert volume.ephemeral is True

    def test_tier_cannot_be_changed_after_creation(self):
        volume = models.Volume(size=10, project_id=sys_uuid.uuid4())

        with pytest.raises(exceptions.ReadOnlyProperty):
            volume.tier = ic.DiskTier.HOT.value

    def test_ephemeral_cannot_be_changed_after_creation(self):
        volume = models.Volume(size=10, project_id=sys_uuid.uuid4())

        with pytest.raises(exceptions.ReadOnlyProperty):
            volume.ephemeral = False


@pytest.mark.parametrize("model", [models.Node, models.NodeSet])
@pytest.mark.parametrize("field,new_value", [("tier", "COLD"), ("ephemeral", False)])
def test_node_policy_update_is_rejected_before_mutating_other_fields(
    model, field, new_value
):
    original = {
        "kind": "root_disk",
        "image": "https://example.com/root.raw",
        "size": 10,
    }
    node = model.restore_from_simple_view(
        name="original",
        project_id=sys_uuid.uuid4(),
        cores=1,
        ram=512,
        disk_spec=original,
    )
    with pytest.raises(models.ImmutableDiskPolicyError):
        node.update_dm(
            {
                "name": "changed",
                "disk_spec": node.disk_spec.__class__.restore_from_simple_view(
                    **{**original, field: new_value}
                ),
            }
        )
    assert node.name == "original"
    assert node.disk_spec.size == 10


@pytest.mark.parametrize("model", [models.Node, models.NodeSet])
def test_node_disk_resize_preserves_policy(model):
    original = {
        "kind": "disks",
        "disks": [
            {
                "size": 10,
                "image": "https://example.com/root.raw",
                "tier": "COLD",
                "ephemeral": False,
            }
        ],
    }
    node = model.restore_from_simple_view(
        name="node", project_id=sys_uuid.uuid4(), cores=1, ram=512, disk_spec=original
    )
    node.update_dm(
        {
            "disk_spec": node.disk_spec.__class__.restore_from_simple_view(
                **{
                    "kind": "disks",
                    "disks": [
                        {
                            "size": 12,
                            "image": "https://example.com/root.raw",
                            "tier": "COLD",
                            "ephemeral": False,
                        }
                    ],
                }
            )
        }
    )
    assert node.disk_spec.disks[0]["size"] == 12


@pytest.mark.parametrize("model", [models.Node, models.NodeSet])
@pytest.mark.parametrize("kind", ["root_disk", "disks"])
def test_disk_shrink_is_rejected_before_other_mutations(model, kind):
    disk = {"image": "https://example.com/root.raw", "size": 10}
    spec = (
        {"kind": kind, **disk}
        if kind == "root_disk"
        else {"kind": kind, "disks": [disk]}
    )
    node = model.restore_from_simple_view(
        name="original", project_id=sys_uuid.uuid4(), cores=1, ram=512, disk_spec=spec
    )
    smaller = (
        {**spec, "size": 9}
        if kind == "root_disk"
        else {"kind": kind, "disks": [{**disk, "size": 9}]}
    )
    with pytest.raises(models.DiskShrinkNotSupportedError):
        node.update_dm({"name": "changed", "disk_spec": smaller})
    assert node.name == "original"


def test_standalone_disk_grow_and_shrink():
    volume = models.Volume(project_id=sys_uuid.uuid4(), size=10)
    volume.update_dm({"size": 12})
    assert volume.size == 12
    with pytest.raises(models.DiskShrinkNotSupportedError):
        volume.update_dm({"size": 11})
    assert volume.size == 12


@pytest.mark.parametrize("size", [None, "12", 12.5, True, False, [], {}, 0, -1])
def test_invalid_resize_is_validation_error_without_mutation(size):
    volume = models.Volume(project_id=sys_uuid.uuid4(), size=10)
    with pytest.raises(models.InvalidDiskSizeError):
        volume.update_dm({"size": size})
    assert volume.size == 10


@pytest.mark.parametrize("model", [models.Node, models.NodeSet])
@pytest.mark.parametrize("size", [None, "12", 12.5, True, [], {}])
def test_invalid_nested_resize_does_not_change_other_fields(model, size):
    disk = {"image": "https://example.com/root.raw", "size": 10}
    node = model.restore_from_simple_view(
        name="original",
        project_id=sys_uuid.uuid4(),
        cores=1,
        ram=512,
        disk_spec={"kind": "disks", "disks": [disk]},
    )
    with pytest.raises(models.InvalidDiskSizeError):
        node.update_dm(
            {
                "name": "changed",
                "disk_spec": {
                    "kind": "disks",
                    "disks": [{**disk, "size": size}],
                },
            }
        )
    assert node.name == "original"
    assert node.disk_spec.disks[0]["size"] == 10


@pytest.mark.parametrize("model", [models.Node, models.NodeSet])
@pytest.mark.parametrize(
    "disk_spec",
    [None, [], {"kind": "disks", "disks": None}, {"kind": "disks", "disks": {}}],
)
def test_invalid_disk_spec_container_is_validation_error(model, disk_spec):
    node = model.restore_from_simple_view(
        name="original",
        project_id=sys_uuid.uuid4(),
        cores=1,
        ram=512,
        disk_spec={
            "kind": "disks",
            "disks": [{"image": "https://example.com/root.raw", "size": 10}],
        },
    )
    with pytest.raises(models.InvalidDiskSpecError):
        node.update_dm({"name": "changed", "disk_spec": disk_spec})
    assert node.name == "original"


@pytest.mark.parametrize("model", [models.Node, models.NodeSet])
def test_root_disk_update_without_size_uses_sdk_default(model):
    spec = {"kind": "root_disk", "image": "https://example.com/root.raw"}
    node = model.restore_from_simple_view(
        name="vm", project_id=sys_uuid.uuid4(), cores=1, ram=512, disk_spec=spec
    )
    restore = type(node.disk_spec).restore_from_simple_view
    node.update_dm({"disk_spec": restore(**spec)})
    assert node.disk_spec.size == ic.DEF_ROOT_DISK_SIZE
    node.update_dm({"disk_spec": restore(**spec, size=ic.DEF_ROOT_DISK_SIZE + 1)})
    with pytest.raises(models.DiskShrinkNotSupportedError):
        node.update_dm({"disk_spec": restore(**spec)})


@pytest.mark.parametrize("model", [models.Node, models.NodeSet])
@pytest.mark.parametrize("change", ["shrink", "policy", "grow"])
def test_reordered_disks_follow_labels(model, change):
    root = {"size": 10, "image": "https://example.com/root.raw"}
    a = {"size": 30, "label": "a"}
    b = {"size": 20, "label": "b"}
    node = model.restore_from_simple_view(
        name="vm",
        project_id=sys_uuid.uuid4(),
        cores=1,
        ram=512,
        disk_spec={"kind": "disks", "disks": [root, a, b]},
    )
    updated_a = dict(a)
    if change == "shrink":
        updated_a["size"] = 20
    elif change == "policy":
        updated_a["tier"] = "COLD"
    spec = type(node.disk_spec).restore_from_simple_view(
        kind="disks",
        disks=[root, {**b, "size": 25 if change == "grow" else 30}, updated_a],
    )
    if change == "grow":
        node.update_dm({"disk_spec": spec})
        assert node.disk_spec.disks[1]["label"] == "b"
        return
    error = (
        models.DiskShrinkNotSupportedError
        if change == "shrink"
        else models.ImmutableDiskPolicyError
    )
    with pytest.raises(error):
        node.update_dm({"disk_spec": spec, "name": "changed"})
    assert node.name == "vm"
