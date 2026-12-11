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
import types
from unittest import mock
import uuid

import pytest

from exordos_core.user_api.iam.dm import models


def test_project_list_my_returns_each_project_once():
    first_project = types.SimpleNamespace(uuid="project-1")
    duplicate_project = types.SimpleNamespace(uuid="project-1")
    second_project = types.SimpleNamespace(uuid="project-2")
    role_bindings = [
        types.SimpleNamespace(project=first_project),
        types.SimpleNamespace(project=duplicate_project),
        types.SimpleNamespace(project=second_project),
    ]

    with (
        mock.patch.object(models.User, "me"),
        mock.patch.object(
            type(models.RoleBinding.objects),
            "get_all",
            return_value=role_bindings,
        ),
    ):
        projects = models.Project.list_my()

    assert projects == [first_project, second_project]


@pytest.mark.parametrize(
    "method",
    ["send_registration_event", "send_reset_password_event"],
)
def test_user_notification_includes_recipient_and_template_user(method):
    user = SimpleNamespace(
        uuid=uuid.uuid4(),
        username="realm-user",
        email="realm-user@example.com",
        confirmation_code=uuid.uuid4(),
        create_confirmation_code=mock.Mock(),
    )
    event_client = mock.Mock()
    ctx = SimpleNamespace(
        context_storage={models.iam_c.STORAGE_KEY_EVENTS_CLIENT: event_client}
    )

    with mock.patch.object(models.contexts, "get_context", return_value=ctx):
        getattr(models.User, method)(user, app_endpoint="https://realm.example")

    call = event_client.build_user_event.call_args.kwargs
    assert call["user"] is user
    assert call["payload"].recipient == user.email
    assert call["payload"].user == {
        "uuid": str(user.uuid),
        "username": user.username,
        "email": user.email,
    }
    assert call["payload"].site_endpoint == "https://realm.example"
    event_client.send_event.assert_called_once()


@pytest.mark.parametrize("model", [models.ManagedToken, models.Token])
def test_renewal_issuance_time(model, monkeypatch):
    monkeypatch.setattr(models.ModelWithSecret, "_global_salt", "test-salt")
    created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    lifetime = datetime.timedelta(hours=1)
    token = model(
        user=models.User(
            name="token_user", email="token@example.com", secret="test-password"
        ),
        iam_client=models.IamClient(
            name="client", client_id="client", secret="test-secret"
        ),
        issuer="https://issuer.example",
        created_at=created_at,
        expiration_at=created_at + lifetime,
        expiration_delta=lifetime,
    )
    assert token._get_access_token_info()["iat"] == int(created_at.timestamp())

    with mock.patch.object(model, "update"):
        for elapsed in (datetime.timedelta(minutes=40), datetime.timedelta(days=30)):
            issued_at = created_at + elapsed
            token.renew(issued_at)
            claims = token._get_access_token_info()
            assert claims["auth_time"] == int(created_at.timestamp())
            if model is models.ManagedToken:
                assert claims["iat"] == int(issued_at.timestamp())
                assert claims["exp"] - claims["iat"] == int(lifetime.total_seconds())
            else:
                assert claims["iat"] == int(created_at.timestamp())
