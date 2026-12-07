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

import ipaddress
import pathlib
from unittest import mock
import uuid as sys_uuid

import jinja2
import pytest
import yaml

from exordos_core.bootstrap import defaults
from exordos_core.common import constants as c


@pytest.mark.parametrize(
    "spec",
    [
        {"realm_ingress_ipv4": "203.0.113.2"},
        {},
        {"realm_ingress_ipv4": None},
        {"realm_ingress_ipv4": ""},
    ],
)
def test_set_realm_ingress_ipv4_inserts_value(spec):
    source = mock.Mock(value="10.20.0.2")
    destination = mock.Mock()
    expected_lookups = [c.VAR_REALM_INGRESS_IPV4_UUID] * 2
    if not spec.get("realm_ingress_ipv4"):
        expected_lookups.insert(0, c.VAR_CORE_IP_ADDRESS_UUID)
    variables = {
        c.VAR_CORE_IP_ADDRESS_UUID: source,
        c.VAR_REALM_INGRESS_IPV4_UUID: destination,
    }
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults.vs_models, "Value") as value,
    ):
        value.objects.get_all.return_value = []
        value.objects.get_one_or_none.return_value = None
        variable.objects.get_one_or_none.side_effect = lambda *, filters: variables[
            filters["uuid"].value
        ]

        assert defaults.set_realm_ingress_ipv4_var(spec) is True

        value.assert_called_once_with(
            uuid=sys_uuid.uuid5(
                sys_uuid.UUID("5c8140af-4eca-4871-951e-4c939f94b39e"),
                "realm_ingress_ipv4",
            ),
            variable=destination,
            value=spec.get("realm_ingress_ipv4") or "10.20.0.2",
            project_id=c.EM_HIDDEN_PROJECT_ID,
        )
        value.return_value.insert.assert_called_once_with()
        assert [
            call.kwargs["filters"]["uuid"].value
            for call in variable.objects.get_one_or_none.call_args_list
        ] == expected_lookups


@pytest.mark.parametrize("core_ip", [None, mock.Mock(value=None)])
def test_set_realm_ingress_ipv4_waits_for_core_ip(core_ip):
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults.vs_models.Value, "objects") as values,
        mock.patch.object(defaults, "set_var") as set_var,
    ):
        values.get_all.return_value = []
        variable.objects.get_one_or_none.return_value = core_ip
        assert defaults.set_realm_ingress_ipv4_var({}) is False
        set_var.assert_not_called()


def test_set_realm_ingress_ipv4_creates_variable_for_old_realm_manifest():
    with (
        mock.patch.object(defaults.vs_models.Variable, "objects") as variables,
        mock.patch.object(
            defaults.vs_models.Variable, "insert", autospec=True
        ) as insert,
        mock.patch.object(defaults.vs_models.Value, "objects") as values,
        mock.patch.object(defaults, "set_var", return_value=True) as set_var,
    ):
        variables.get_one_or_none.return_value = None
        values.get_all.return_value = []
        spec = {"realm_ingress_ipv4": "203.0.113.2"}
        assert defaults.set_realm_ingress_ipv4_var(spec) is True
        created = insert.call_args.args[0]
        assert created.uuid == c.VAR_REALM_INGRESS_IPV4_UUID
        assert created.name == "realm_ingress_ipv4"
        assert created.project_id == c.EM_HIDDEN_PROJECT_ID
        assert created.setter.selector_strategy == "latest"
        set_var.assert_called_once_with(
            "realm_ingress_ipv4", "203.0.113.2", c.VAR_REALM_INGRESS_IPV4_UUID
        )


@pytest.mark.parametrize("spec", [{}, {"realm_ingress_ipv4": "203.0.113.2"}])
def test_set_realm_ingress_ipv4_preserves_any_existing_value(spec):
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults.vs_models, "Value") as value,
    ):
        existing = mock.Mock(uuid=sys_uuid.uuid4(), value="198.51.100.1")
        value.objects.get_all.return_value = [existing]
        assert defaults.set_realm_ingress_ipv4_var(spec) is True
        variable.objects.get_one_or_none.assert_not_called()
        value.assert_not_called()
        assert value.objects.get_all.call_args.kwargs["filters"]["variable"].value == (
            c.VAR_REALM_INGRESS_IPV4_UUID
        )


@pytest.mark.parametrize("address", ["invalid", "2001:db8::1", "256.1.2.3"])
def test_set_realm_ingress_ipv4_rejects_invalid_override(address):
    with (
        mock.patch.object(defaults.vs_models, "Variable") as variable,
        mock.patch.object(defaults.vs_models, "Value") as value,
    ):
        value.objects.get_all.return_value = []
        with pytest.raises(ipaddress.AddressValueError):
            defaults.set_realm_ingress_ipv4_var({"realm_ingress_ipv4": address})
        variable.assert_not_called()
        value.assert_not_called()


def test_realm_manifest_declares_ingress_variable():
    path = pathlib.Path(__file__).resolve().parents[4] / (
        "exordos/manifests/ecosystem_realm.yaml.j2"
    )
    manifest = yaml.safe_load(jinja2.Template(path.read_text()).render(version="1.0"))
    variable = manifest["resources"]["$core.vs.variables"]["realm_ingress_ipv4"]
    assert sys_uuid.UUID(variable["uuid"]) == c.VAR_REALM_INGRESS_IPV4_UUID
    assert variable["name"] == "realm_ingress_ipv4"
    assert variable["setter"] == {"kind": "selector", "selector_strategy": "latest"}
