#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License").

import types
from unittest import mock
import uuid

import pytest

from exordos_core.storage.dm import models


def volume(**overrides):
    values = {
        "uuid": uuid.uuid4(),
        "cluster": uuid.uuid4(),
        "agent": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "size": 8,
        "storage_pool": str(uuid.uuid4()),
        "storage_location": "mds://core:7776/",
        "storage_policy": {"mirrors": 2, "failure_domain": "server"},
    }
    values.update(overrides)
    return models.Volume(**values)


@pytest.fixture
def resources(monkeypatch):
    """Resources stored per model, keyed by kind."""
    data = types.SimpleNamespace(target=[], actual=[])

    def getter(items):
        def get_all(filters):
            return [
                r
                for r in items
                if r.kind == filters["kind"].value
                and ("uuid" not in filters or r.uuid == filters["uuid"].value)
            ]

        return mock.Mock(
            get_all=mock.Mock(side_effect=get_all),
            get_one_or_none=mock.Mock(
                side_effect=lambda filters: next(iter(get_all(filters)), None)
            ),
        )

    monkeypatch.setattr(
        models.ua_models.TargetResource,
        "objects",
        types.SimpleNamespace(
            get_all=lambda filters: getter(data.target).get_all(filters),
            get_one_or_none=lambda filters: getter(data.target).get_one_or_none(
                filters
            ),
        ),
    )
    monkeypatch.setattr(
        models.ua_models.Resource,
        "objects",
        types.SimpleNamespace(
            get_all=lambda filters: getter(data.actual).get_all(filters),
            get_one_or_none=lambda filters: getter(data.actual).get_one_or_none(
                filters
            ),
        ),
    )
    return data


def stored_revision(monkeypatch, found=True):
    monkeypatch.setattr(
        models.Volume,
        "objects",
        mock.Mock(get_one_or_none=mock.Mock(return_value=object() if found else None)),
    )


def attachment(disk, **value):
    return types.SimpleNamespace(kind="pool_volume", uuid=disk.uuid, value=value)


def test_job_payload_keeps_only_agent_facing_fields():
    disk = volume()
    resource = disk.to_ua_resource()
    assert resource.kind == "storage_volume"
    assert set(resource.value) == {
        "uuid",
        "cluster",
        "project_id",
        "size",
        "storage_pool",
        "storage_location",
        "storage_policy",
    }
    assert disk.schedule_to_ua_agent() == disk.agent
    assert list(disk.get_filter_clause("b")) == ["builder"]


def test_waits_for_the_cluster_agent(resources, monkeypatch):
    stored_revision(monkeypatch)
    assert volume(agent=None).is_ready_to_actualize() is False
    assert volume().is_ready_to_actualize() is True


def test_skips_a_revision_that_is_no_longer_stored(resources, monkeypatch):
    stored_revision(monkeypatch, found=False)
    assert volume().is_ready_to_actualize() is False


def test_moved_disk_retires_the_old_object_before_publishing(resources, monkeypatch):
    stored_revision(monkeypatch)
    disk = volume()
    old_job = types.SimpleNamespace(
        kind="storage_volume",
        uuid=disk.uuid,
        value={"cluster": str(uuid.uuid4())},
        delete=mock.Mock(),
    )
    resources.target.append(old_job)

    # The old job is retired, not retargeted in place.
    assert disk.is_ready_to_actualize() is False
    old_job.delete.assert_called_once_with()

    # The new job waits until the old cluster has deleted the object.
    resources.target.clear()
    resources.actual.append(
        types.SimpleNamespace(
            kind="storage_volume", uuid=disk.uuid, value=dict(old_job.value)
        )
    )
    assert disk.is_ready_to_actualize() is False
    resources.actual.clear()
    assert disk.is_ready_to_actualize() is True


def test_moved_disk_keeps_the_old_object_while_attached(resources, monkeypatch):
    stored_revision(monkeypatch)
    disk = volume()
    old_value = {
        "cluster": str(uuid.uuid4()),
        "storage_pool": disk.storage_pool,
        "storage_location": "mds://old:7776/",
    }
    old_job = types.SimpleNamespace(
        kind="storage_volume", uuid=disk.uuid, value=old_value, delete=mock.Mock()
    )
    resources.target.append(old_job)
    resources.actual.append(
        attachment(disk, storage_location="mds://old:7776/", storage_pool="p")
    )
    resources.target.append(
        attachment(disk, storage_location="mds://old:7776/", storage_pool="p")
    )
    assert disk.is_ready_to_actualize() is False
    old_job.delete.assert_not_called()


@pytest.mark.parametrize("where", ["target", "actual"])
def test_object_is_retained_until_hypervisor_confirms_detach(resources, where):
    disk = volume()
    # The row is gone: the SDK restores the instance from the job value.
    deleted = models.Volume.restore_from_simple_view(**disk.to_ua_resource().value)
    references = resources.target if where == "target" else resources.actual
    references.append(attachment(disk))
    assert deleted.is_ready_to_delete() is False
    references.clear()
    assert deleted.is_ready_to_delete() is True


@pytest.mark.parametrize("where", ["target", "actual"])
@pytest.mark.parametrize("same_location", [False, True])
def test_only_matching_rawstor_attachment_retains_object(
    resources, where, same_location
):
    disk = volume()
    deleted = models.Volume.restore_from_simple_view(**disk.to_ua_resource().value)
    value = {
        "storage_backend": "rawstor" if same_location else "local",
        "storage_pool": disk.storage_pool,
        "storage_location": disk.storage_location if same_location else None,
    }
    references = resources.target if where == "target" else resources.actual
    references.append(attachment(disk, **value))
    assert deleted.is_ready_to_delete() is (not same_location)


def test_other_disks_attachments_do_not_retain_the_object(resources):
    disk = volume()
    deleted = models.Volume.restore_from_simple_view(**disk.to_ua_resource().value)
    resources.target.append(attachment(volume()))
    assert deleted.is_ready_to_delete() is True
