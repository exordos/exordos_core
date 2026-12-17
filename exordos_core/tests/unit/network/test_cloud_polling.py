#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License")

import contextlib
from types import SimpleNamespace
from unittest import mock
import uuid

from gcl_sdk.agents.universal.dm import models as ua

from exordos_core.cloud import agent
from exordos_core.cloud import links
from exordos_core.cloud import polling
from exordos_core.compute.dm import models
from exordos_core.network import routed
from exordos_core.network import service


def test_link_polling(monkeypatch):
    worker = links.CloudLinkService()
    endpoint = SimpleNamespace(uuid=uuid.uuid4(), connection=uuid.uuid4())
    link = SimpleNamespace(
        uuid=uuid.uuid4(),
        status="ACTIVE",
        endpoints=[],
        state={},
        recovery={},
        mtu=1380,
        transport={},
    )
    table = mock.Mock()
    table.get_all.return_value = [link]
    table.get_one.return_value = link
    monkeypatch.setattr(links.CloudNetworkLink, "objects", table)
    monkeypatch.setattr(
        links.locking, "provider_lock", lambda *a, **kw: contextlib.nullcontext(True)
    )
    worker._bindings = lambda link: [endpoint]
    worker.reconcile = mock.Mock()
    target = SimpleNamespace(hash="gateway", agent=uuid.uuid4())
    actual = SimpleNamespace(hash=target.hash, value={"status": "ACTIVE"})
    monkeypatch.setattr(
        ua.TargetResource, "fetch_by_uuids", lambda *_: {endpoint.uuid: target}
    )
    monkeypatch.setattr(
        ua.Resource, "fetch_by_uuids", lambda *_: {endpoint.uuid: actual}
    )
    monkeypatch.setattr(
        polling, "connection_stamps", lambda ids: {str(i): "same" for i in ids}
    )
    worker._iteration()
    worker._iteration()
    assert worker.reconcile.call_count == 1
    actual.value["status"] = "ERROR"
    worker._iteration()
    assert worker.reconcile.call_count == 2
    link.status = "IN_PROGRESS"
    worker._iteration()
    worker._iteration()
    assert worker.reconcile.call_count == 4
    table.get_one_or_none.return_value = link
    link.observed = mock.Mock()
    worker.reconcile.side_effect = [TimeoutError(), None]
    worker._iteration()
    worker._iteration()
    assert worker.reconcile.call_count == 5
    link.status = "DELETING"
    worker._iteration()
    assert worker.reconcile.call_count == 6


def _two_pools(tmp_path, monkeypatch):
    driver = agent.ControllerPoolAgentDriver(meta_file=str(tmp_path / "pool.json"))
    worker = agent.ControllerPoolAgentService(
        agent_uuid=uuid.uuid4(),
        orch_client=mock.Mock(),
        caps_drivers=[driver],
        facts_drivers=[],
        payload_path=None,
    )
    ids = [uuid.uuid4(), uuid.uuid4()]
    loads = []
    connections = {str(i): "same" for i in ids}
    monkeypatch.setattr(polling, "connection_stamps", lambda ids: connections)
    clock = mock.Mock(return_value=1000)
    monkeypatch.setattr(polling, "time", SimpleNamespace(monotonic=clock))

    failing = {}

    def restore(pool, **kwargs):
        loads.append(pool.uuid)
        if pool.uuid in failing:
            raise failing[pool.uuid]

    monkeypatch.setattr(agent.pool.MetaPool, "restore_from_dp", restore)
    payload = ua.Payload.empty()
    for kind in driver.get_capabilities():
        payload.capabilities[kind] = {"resources": []}
    for key in ids:
        value = {
            "uuid": str(key),
            "driver_spec": {"kind": "cloud", "connection": str(key)},
        }
        target = ua.Resource.from_value(value, "pool", target_fields=frozenset(value))
        meta = agent.ControllerMetaPool.from_ua_resource(target)
        driver._add_to_meta("pool", meta)
        payload.add_caps_resource(target)
        payload.add_facts_resource(meta.to_ua_resource("pool"))

    return worker, driver, payload, ids, loads, connections, clock, failing


def test_stable_pool_does_not_hide_changes_in_another_pool(tmp_path, monkeypatch):
    worker, driver, payload, ids, loads, connections, clock, failing = _two_pools(
        tmp_path, monkeypatch
    )

    def run():
        collected = ua.Payload.empty()
        worker._cap_driver_iteration(driver, payload, collected)
        assert {r.uuid for r in collected.facts_resources()} == set(ids)

    run()
    assert set(loads) == set(ids)
    loads.clear()
    clock.return_value += 299
    run()
    assert not loads
    clock.return_value += 1
    run()
    assert set(loads) == set(ids)
    loads.clear()
    connections[str(ids[1])] = "rotated"
    run()
    assert loads == [ids[1]]
    loads.clear()
    payload.facts["pool"]["resources"][0]["status"] = "IN_PROGRESS"
    run()
    run()
    assert loads == [ids[0], ids[0]]
    # The other pool must wake immediately for a new desired resource, too.
    loads.clear()
    volume = ua.Resource.from_value(
        {"uuid": str(uuid.uuid4()), "pool": str(ids[1])},
        "pool_volume",
        target_fields={"uuid", "pool"},
    )
    payload.add_caps_resource(volume)
    driver.create = mock.Mock(return_value=volume)
    failing[ids[1]] = TimeoutError
    worker._cap_driver_iteration(driver, payload, ua.Payload.empty())
    assert ids[1] in loads
    loads.clear()
    failing.clear()
    run()
    assert loads == [ids[0]]
    driver.create.assert_not_called()
    clock.return_value += 6
    loads.clear()
    collected = ua.Payload.empty()
    worker._cap_driver_iteration(driver, payload, collected)
    assert set(loads) == set(ids)
    driver.create.assert_called_once_with(volume)


def test_failed_pass_does_not_restore_an_expired_deadline(monkeypatch):
    clock = mock.Mock(return_value=0)
    monkeypatch.setattr(polling, "time", SimpleNamespace(monotonic=clock))
    schedule = polling.PollSchedule()
    assert schedule.due("net", "original")
    schedule.settled("net", "original")
    assert not schedule.due("net", "original")
    assert schedule.due("net", "changed")
    # Failure after a partial change followed by rollback of user intent.
    assert schedule.due("net", "original")
    schedule.settled("net", "original")
    schedule.retain([])
    assert schedule.due("net", "original")


def test_backoff_deadlines(monkeypatch):
    clock = mock.Mock(return_value=0)
    monkeypatch.setattr(polling, "time", SimpleNamespace(monotonic=clock))
    schedule = polling.PollSchedule()
    for maximum in (6, 12, 24, 48, 60, 60):
        assert schedule.due("net", "same")
        schedule.failed("net", "same", TimeoutError())
        clock.return_value += maximum * 0.75 - 0.1
        assert not schedule.due("net", "same")
        assert schedule.due("other", "same")
        clock.return_value += maximum * 0.25 + 0.1
    assert schedule.due("net", "same")
    schedule.failed("net", "same", TimeoutError())
    assert schedule.due("net", "changed")
    error = RuntimeError()
    error.response = SimpleNamespace(headers={"Retry-After": "120"})
    schedule.failed("net", "changed", error)
    clock.return_value += 59
    assert not schedule.due("net", "changed")
    clock.return_value += 1
    assert schedule.due("net", "changed")
    schedule.settled("net", "changed")
    clock.return_value += 300
    assert schedule.due("net", "changed")
    schedule.failed("net", "changed", TimeoutError())
    clock.return_value += 6
    assert schedule.due("net", "changed")


def test_retry_after_http_date_and_invalid_header(monkeypatch):
    monkeypatch.setattr(polling.time, "time", lambda: 0)
    response = SimpleNamespace(status_code=429, headers={})
    error = RuntimeError()
    error.cause = SimpleNamespace(response=response)
    response.headers["Retry-After"] = "Thu, 01 Jan 1970 00:00:45 GMT"
    assert polling.retry_after(error) == 45
    response.headers["Retry-After"] = "bad header"
    assert polling.retry_after(error) == 0
    response.status_code = 403
    assert polling.retry_after(error) is None


def test_provider_wrapped_timeout():
    try:
        try:
            raise TimeoutError
        except TimeoutError as cause:
            raise RuntimeError("provider unavailable") from cause
    except RuntimeError as error:
        assert polling.retry_after(error) == 0


def test_bad_pool_does_not_block_healthy_pool(tmp_path, monkeypatch):
    worker, driver, payload, ids, loads, _, _, failing = _two_pools(
        tmp_path, monkeypatch
    )
    failing[ids[0]] = ValueError("invalid provider configuration")
    volumes = [
        ua.Resource.from_value(
            {"uuid": str(uuid.uuid4()), "pool": str(key)},
            "pool_volume",
            target_fields={"uuid", "pool"},
        )
        for key in ids
    ]
    for volume in volumes:
        payload.add_caps_resource(volume)
    # A pending deletion must wait for a successful inventory, too.
    existing = agent.pool.MetaVolume(
        uuid=uuid.uuid4(), pool=ids[0], project_id=uuid.uuid4(), size=10, name="disk"
    )
    driver._add_to_meta("pool_volume", existing)
    payload.add_facts_resource(existing.to_ua_resource("pool_volume"))
    driver.delete = mock.Mock()
    driver.create = mock.Mock(side_effect=lambda resource: resource)
    for _ in range(2):
        collected = ua.Payload.empty()
        worker._cap_driver_iteration(driver, payload, collected)
        driver.create.assert_called_once_with(volumes[1])
        driver.create.reset_mock()
        driver.delete.assert_not_called()
        assert {r.uuid for r in collected.facts_resources()} == {
            *ids,
            volumes[1].uuid,
            existing.uuid,
        }
    assert loads.count(ids[0]) == 2


def test_routed_segment_respects_provider_backoff(monkeypatch):
    worker = service.NetworkService()
    local = mock.Mock(uuid=uuid.uuid4(), driver_spec={"driver": "cloud"})
    root = mock.Mock(uuid=uuid.uuid4(), driver_state={}, connectivity={})
    part = mock.Mock(
        status="IN_PROGRESS",
        subnet=uuid.uuid4(),
        local_network=local.uuid,
        definition={"hypervisors": []},
        error="",
    )
    monkeypatch.setattr(service.contexts, "Context", mock.MagicMock())
    worker._get_subnet_map = mock.Mock(return_value={})
    worker._collect_orphan_nf_targets = mock.Mock()
    worker._get_new_hw_ports = mock.Mock(return_value=[])
    worker._build_network_map = mock.Mock(return_value={local: {}})
    monkeypatch.setattr(polling, "network_stamps", lambda _: {local.uuid: "same"})
    monkeypatch.setattr(routed, "parts", lambda _: [part])
    monkeypatch.setattr(
        routed, "reconcile_all", lambda networks, **kw: routed._reconcile(root, **kw)
    )
    monkeypatch.setattr(
        links.CloudNetworkLink,
        "objects",
        mock.Mock(get_one_or_none=mock.Mock(return_value=None)),
    )
    monkeypatch.setattr(
        models.Network, "objects", mock.Mock(get_one=mock.Mock(return_value=local))
    )
    monkeypatch.setattr(models.Subnet, "objects", mock.Mock())
    monkeypatch.setattr(routed.orm.SQLStorableMixin, "update", mock.Mock())
    clock = mock.Mock(return_value=0)
    monkeypatch.setattr(polling, "time", SimpleNamespace(monotonic=clock))
    local.load_driver.side_effect = TimeoutError()
    worker._iteration()
    worker._iteration()
    assert local.load_driver.call_count == 1
    assert part.status == "IN_PROGRESS"
    clock.return_value = 6
    worker._iteration()
    assert local.load_driver.call_count == 2
