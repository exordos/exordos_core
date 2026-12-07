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

from pathlib import Path
from unittest import mock
import uuid as sys_uuid

import jinja2
import pytest
import yaml

from exordos_core.bootstrap import defaults
from exordos_core.common import constants as c


@pytest.mark.parametrize("from_spec", [True, False])
def test_set_realm_ingress_ipv4_inserts_value(from_spec):
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults.vs_models, "Value") as value,
    ):
        value.objects.get_one_or_none.return_value = None
        variable.objects.get_one_or_none.return_value.value = "10.20.0.2"
        spec = {"realm_ingress_ipv4": "203.0.113.2"} if from_spec else {}

        assert defaults.set_realm_ingress_ipv4_var(spec) is True

        value.assert_called_once_with(
            uuid=sys_uuid.uuid5(
                sys_uuid.UUID("5c8140af-4eca-4871-951e-4c939f94b39e"),
                "realm_ingress_ipv4",
            ),
            variable=variable.objects.get_one_or_none.return_value,
            value="203.0.113.2" if from_spec else "10.20.0.2",
            project_id=c.EM_HIDDEN_PROJECT_ID,
        )
        value.return_value.insert.assert_called_once_with()
        assert variable.objects.get_one_or_none.call_args_list[0].kwargs["filters"][
            "uuid"
        ].value == (
            c.VAR_REALM_INGRESS_IPV4_UUID if from_spec else c.VAR_CORE_IP_ADDRESS_UUID
        )


@pytest.mark.parametrize("core_ip", [None, mock.Mock(value=None)])
def test_set_realm_ingress_ipv4_waits_for_core_ip(core_ip):
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults, "set_var") as set_var,
    ):
        variable.objects.get_one_or_none.return_value = core_ip

        assert defaults.set_realm_ingress_ipv4_var({}) is False

        set_var.assert_not_called()


def test_set_realm_ingress_ipv4_waits_for_ingress_variable():
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults.vs_models, "Value") as value,
    ):
        variable.objects.get_one_or_none.return_value = None
        value.objects.get_one_or_none.return_value = None

        assert (
            defaults.set_realm_ingress_ipv4_var({"realm_ingress_ipv4": "203.0.113.2"})
            is False
        )

        value.assert_not_called()


def test_set_realm_ingress_ipv4_preserves_existing_value():
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults.vs_models, "Value") as value,
    ):
        assert (
            defaults.set_realm_ingress_ipv4_var({"realm_ingress_ipv4": "203.0.113.2"})
            is True
        )

        variable.objects.get_one_or_none.assert_not_called()
        value.assert_not_called()


def test_realm_manifest_declares_ingress_variable():
    path = Path(__file__).resolve().parents[4] / (
        "exordos/manifests/ecosystem_realm.yaml.j2"
    )
    manifest = yaml.safe_load(jinja2.Template(path.read_text()).render(version="1.0"))
    variable = manifest["resources"]["$core.vs.variables"]["realm_ingress_ipv4"]
    assert sys_uuid.UUID(variable["uuid"]) == c.VAR_REALM_INGRESS_IPV4_UUID
    assert variable["name"] == "realm_ingress_ipv4"
    assert variable["setter"] == {"kind": "selector", "selector_strategy": "latest"}
