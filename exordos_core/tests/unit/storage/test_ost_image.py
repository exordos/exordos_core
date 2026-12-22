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

import importlib.util
import json
import pathlib
import types
from unittest import mock

import pytest

PATH = pathlib.Path(__file__).parents[4] / "exordos/images/ost/prepare.py"
spec = importlib.util.spec_from_file_location("prepare_ost", PATH)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


OST_UUID = "f0aa9354-dfa3-5280-b1f9-33d351edc655"
VG = f"rawstor-{OST_UUID}"


def data_pv(group=VG, size=10):
    return {
        "pv_name": "/dev/vdb",
        "vg_name": group,
        "dev_size": str(size * 2**30),
        "pe_start": "1048576",
        "pv_pe_count": "2559",
        "vg_extent_size": "4194304",
    }


def commands(physical_volumes=(), mounted=False, signature=False):
    def run(command, **kwargs):
        return types.SimpleNamespace(
            returncode=(0 if signature else 2) if command[0] == "blkid" else 0
        )

    def output(command, **kwargs):
        if command[0] == "lsblk":
            return json.dumps(
                {
                    "blockdevices": [
                        {
                            "name": "vdb",
                            "type": "disk",
                            "mountpoints": ["/"] if mounted else [None],
                        }
                    ]
                }
            )
        assert command[0] == "pvs"
        return json.dumps({"report": [{"pv": list(physical_volumes)}]})

    return run, output


def test_first_boot_creates_lvm_on_data_disk():
    run, output = commands()
    with (
        mock.patch.object(prepare.subprocess, "run", side_effect=run) as invoked,
        mock.patch.object(prepare.subprocess, "check_output", side_effect=output),
    ):
        prepare.prepare(OST_UUID)
    assert [call.args[0] for call in invoked.call_args_list] == [
        ["blkid", "-p", "/dev/vdb"],
        ["pvcreate", "/dev/vdb"],
        ["vgcreate", VG, "/dev/vdb"],
        ["vgchange", "--activate", "y", VG],
    ]


@pytest.mark.parametrize("group", [VG, ""])
def test_existing_pv_is_preserved_and_partial_initialization_can_resume(group):
    run, output = commands(physical_volumes=[data_pv(group)])
    with (
        mock.patch.object(prepare.subprocess, "run", side_effect=run) as invoked,
        mock.patch.object(prepare.subprocess, "check_output", side_effect=output),
    ):
        prepare.prepare(OST_UUID)
    expected = [] if group else [["vgcreate", VG, "/dev/vdb"]]
    assert [call.args[0] for call in invoked.call_args_list] == [
        *expected,
        ["vgchange", "--activate", "y", VG],
    ]


@pytest.mark.parametrize("mounted,signature", [(True, False), (False, True)])
def test_preparation_refuses_mounted_or_nonempty_disks(mounted, signature):
    run, output = commands(mounted=mounted, signature=signature)
    with (
        mock.patch.object(prepare.subprocess, "run", side_effect=run) as invoked,
        mock.patch.object(prepare.subprocess, "check_output", side_effect=output),
    ):
        with pytest.raises(RuntimeError):
            prepare.prepare(OST_UUID)
    assert all(call.args[0][0] == "blkid" for call in invoked.call_args_list)


@pytest.mark.parametrize(
    "physical_volumes",
    [
        [{"pv_name": "/dev/vdb", "vg_name": "other"}],
        [{"pv_name": "/dev/vdc", "vg_name": VG}],
        [
            {"pv_name": "/dev/vdb", "vg_name": VG},
            {"pv_name": "/dev/vdc", "vg_name": VG},
        ],
    ],
)
def test_preparation_rejects_wrong_volume_group_devices(physical_volumes):
    run, output = commands(physical_volumes=physical_volumes)
    with (
        mock.patch.object(prepare.subprocess, "run", side_effect=run) as invoked,
        mock.patch.object(prepare.subprocess, "check_output", side_effect=output),
    ):
        with pytest.raises(RuntimeError):
            prepare.prepare(OST_UUID)
    invoked.assert_not_called()


@pytest.mark.parametrize("suffix", ["raw_zst", "raw_gz", "raw", "qcow2"])
def test_build_configuration_contains_ost_provisioner_and_manifest_reference(suffix):
    import jinja2
    import yaml

    root = PATH.parents[3]
    configuration = yaml.safe_load((root / "exordos/exordos.yaml").read_text())
    images = configuration["build"]["elements"][0]["images"]
    ost = next(image for image in images if image["name"] == "rawstor-ost")
    assert ost["script"] == "images/install_rawstor_ost.sh"
    core = next(image for image in images if image["name"] == "exordos-core")
    assert ost["profile"] == core["profile"]
    assert ost["profile_version"] == core["profile_version"]
    assert ost["format"] == "GEN_IMG_FORMAT_RAWSTOR_OST="
    template = jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(
        (root / "exordos/manifests/core.yaml.j2").read_text()
    )
    disabled = yaml.safe_load(template.render(version="0.3.3", images={}))
    resources = disabled["resources"]
    assert "rawstor_ost_image" not in resources["$core.vs.variables"]
    assert "rawstor_ost_image" not in resources.get("$core.vs.values", {})
    assert "default_replicas" in resources["$core.vs.variables"]
    manifest = yaml.safe_load(
        template.render(
            version="0.3.3",
            images={
                "exordos_core_raw_zst": "urn:images:core",
                f"rawstor_ost_{suffix}": "urn:images:ost",
            },
        )
    )
    assert (
        manifest["resources"]["$core.vs.values"]["rawstor_ost_image"]["value"]
        == "urn:images:ost"
    )


@pytest.mark.parametrize("size", [9, 10, 20])
def test_live_growth_only_resizes_a_larger_device(size):
    run, output = commands(physical_volumes=[data_pv(size=size)])
    with (
        mock.patch.object(prepare.subprocess, "run", side_effect=run) as invoked,
        mock.patch.object(prepare.subprocess, "check_output", side_effect=output),
    ):
        prepare.prepare(OST_UUID, grow_only=True)
    if size > 10:
        invoked.assert_called_once_with(["pvresize", "/dev/vdb"], check=True)
    else:
        invoked.assert_not_called()


@pytest.mark.parametrize("pvs", [[], [data_pv("")], [data_pv("another")]])
def test_live_growth_never_initializes_disks(pvs):
    run, output = commands(physical_volumes=pvs)
    with (
        mock.patch.object(prepare.subprocess, "run", side_effect=run) as invoked,
        mock.patch.object(prepare.subprocess, "check_output", side_effect=output),
    ):
        with pytest.raises(RuntimeError, match="volume group"):
            prepare.prepare(OST_UUID, grow_only=True)
    invoked.assert_not_called()
