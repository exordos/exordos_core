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

import logging
from unittest import mock

import pytest

from exordos_core.elements.dm import models
from exordos_core.elements.services import builders


@pytest.mark.parametrize("current", list(models.Status))
@pytest.mark.parametrize(
    ("actual", "expected"),
    [
        (None, models.Status.NEW),
        ("ACTIVE", models.Status.ACTIVE),
        ("NEW", models.Status.IN_PROGRESS),
        ("IN_PROGRESS", models.Status.IN_PROGRESS),
        ("ERROR", models.Status.IN_PROGRESS),
    ],
)
def test_status_mapping_skips_unchanged_resources(current, actual, expected):
    view = models.ResourceIncorrectStatusesView(
        current_status=current,
        actual_status=actual,
    )
    session = mock.Mock()
    result = view.actualize_status(session)
    if current == expected:
        assert result is None
        session.execute.assert_not_called()
    else:
        assert result == expected
        session.execute.assert_called_once_with(
            'UPDATE em_resources SET status=%s WHERE "uuid"=%s;',
            (expected, view.uuid),
        )
        # A fresh snapshot on the next cycle must not write the same status.
        view.current_status = expected
        session.reset_mock()
        assert view.actualize_status(session) is None
        session.execute.assert_not_called()


@pytest.mark.parametrize("current", ["NEW", "ACTIVE"])
def test_builder_logs_only_effective_status_changes(current, caplog):
    view = models.ResourceIncorrectStatusesView(
        current_status=current, actual_status=None
    )
    session = mock.Mock()
    with (
        mock.patch.object(
            models.orm.ObjectCollection, "get_all", side_effect=[[view], []]
        ),
        caplog.at_level(logging.INFO),
    ):
        builders.ElementManagerBuilder()._actualize_statuses(session)
    if current == "NEW":
        session.execute.assert_not_called()
        assert "Actualizing status for resource" not in caplog.text
    else:
        session.execute.assert_called_once()
        assert "ACTIVE -> NEW" in caplog.text
        assert "-> None" not in caplog.text
