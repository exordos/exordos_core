#    Copyright 2026 Genesis Corporation.
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#        https://www.apache.org/licenses/LICENSE-2.0

import base64
from contextlib import contextmanager
import threading
import uuid
from wsgiref.simple_server import make_server

from bazooka import exceptions
from gcl_sdk.agents.universal.clients.http.orch import OrchAPI
from gcl_sdk.agents.universal.clients.http.status import StatusAPI
from gcl_sdk.agents.universal.dm import models as ua
from gcl_sdk.clients.http.base import Encryptor
import pytest
from restalchemy.api import resources

from exordos_core.elements.dm.res_models import ServiceNode
from exordos_core.orch_api.api import app
from exordos_core.orch_api.api import controllers as orch_controllers
from exordos_core.orch_api.api import routes as orch_routes
from exordos_core.status_api.api import app as status_app
from exordos_core.tests.functional import utils


@contextmanager
def serve(builder):
    original_routes = dict(resources.ResourceMap.resource_map)
    try:
        with make_server("127.0.0.1", 0, utils.build_app(builder)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                thread.join()
    finally:
        resources.ResourceMap.set_resource_map(original_routes)


def test_agent_and_payload_access_are_bound_to_node(user_api):
    assert (
        orch_routes.UniversalAgentsRoute.get_action("get_payload").get_controller_class()
        is orch_controllers.UniversalAgentsController
    )

    def provision():
        node = uuid.uuid4()
        key = ua.NodeEncryptionKey.get_or_create(node)
        agent = ua.UniversalAgent(
            uuid=uuid.uuid4(),
            node=node,
            name="fixture",
            capabilities={"capabilities": ["render"]},
            facts={"facts": []},
        )
        agent.insert()
        resource_uuid = uuid.uuid4()
        ua.TargetResource(
            uuid=resource_uuid,
            kind="render",
            res_uuid=ua.TargetResource.gen_res_uuid(resource_uuid, "render"),
            agent=agent.uuid,
            value={"uuid": str(resource_uuid), "content": "test configuration"},
        ).insert()
        return agent, key, resource_uuid

    own_agent, key, resource_uuid = provision()
    other_agent, _, _ = provision()
    encryptor = Encryptor(base64.b64decode(key.private_key), own_agent.node)
    with serve(app.build_wsgi_application) as endpoint:
        client = OrchAPI(endpoint, encryptor=encryptor).agents
        payload = client.get_payload(own_agent.uuid, ua.Payload.empty())
        payload_resources = payload.capabilities["render"]["resources"]
        assert [r["uuid"] for r in payload_resources] == [str(resource_uuid)]
        with pytest.raises(exceptions.ForbiddenError):
            client.get_payload(other_agent.uuid, ua.Payload.empty())
        assert client.get(own_agent.uuid).uuid == own_agent.uuid
        with pytest.raises(exceptions.ForbiddenError):
            client.get(other_agent.uuid)


def test_agent_registration_is_bound_to_node(user_api):
    owner = uuid.uuid4()
    key = ua.NodeEncryptionKey.get_or_create(owner)
    encryptor = Encryptor(base64.b64decode(key.private_key), owner)
    with serve(status_app.build_wsgi_application) as endpoint:
        client = StatusAPI(endpoint, encryptor=encryptor).agents
        foreign = ua.UniversalAgent(
            uuid=uuid.uuid4(), node=uuid.uuid4(), name="foreign"
        )
        foreign.insert()
        own = ua.UniversalAgent(uuid=uuid.uuid4(), node=owner, name="own")
        with pytest.raises(exceptions.ForbiddenError):
            client.create(
                ua.UniversalAgent(
                    uuid=uuid.uuid4(), node=foreign.node, name="foreign claim"
                )
            )
        assert client.create(own).node == owner
        assert client.update(own.uuid, node=owner, name="updated").name == "updated"
        with pytest.raises(exceptions.ForbiddenError):
            client.update(own.uuid, node=foreign.node)
        with pytest.raises(exceptions.ForbiddenError):
            client.update(foreign.uuid, node=owner)
        with pytest.raises(exceptions.ForbiddenError):
            client.update(foreign.uuid, name="changed")
        assert (
            ua.UniversalAgent.objects.get_one({"uuid": foreign.uuid}).name == "foreign"
        )

        invalid_key = StatusAPI(
            endpoint,
            encryptor=Encryptor(
                base64.b64decode(
                    ua.NodeEncryptionKey.get_or_create(foreign.node).private_key
                ),
                owner,
            ),
        ).agents
        with pytest.raises(exceptions.ForbiddenError):
            invalid_key.get(own.uuid)


def test_service_reports_are_bound_to_node_assignment(user_api):
    owner, other_node, unit = (uuid.uuid4() for _ in range(3))
    kind = ServiceNode.get_resource_kind()
    key = ua.NodeEncryptionKey.get_or_create(owner)
    other_key = ua.NodeEncryptionKey.get_or_create(other_node)
    ua.UniversalAgent(uuid=owner, node=owner, name="service agent").insert()
    report = ua.Resource(
        uuid=unit,
        kind=kind,
        res_uuid=ua.Resource.gen_res_uuid(unit, kind),
        node=owner,
        value={},
        status="ACTIVE",
    )
    ua.TargetResource(
        uuid=unit, kind=kind, res_uuid=report.res_uuid, agent=owner, value={}
    ).insert()

    with serve(status_app.build_wsgi_application) as endpoint:
        own = StatusAPI(
            endpoint,
            encryptor=Encryptor(base64.b64decode(key.private_key), owner),
        ).resources(kind)
        other = StatusAPI(
            endpoint,
            encryptor=Encryptor(base64.b64decode(other_key.private_key), other_node),
        ).resources(kind)
        report.node = other_node
        with pytest.raises(exceptions.ForbiddenError):
            other.create(report)
        report.node = owner
        report.kind = kind
        assert own.create(report).node == owner
        assert own.get(unit).node == owner
        with pytest.raises(exceptions.BaseHTTPException) as error:
            other.filter()
        assert error.value.code == 405
        with pytest.raises(exceptions.ForbiddenError):
            other.get(unit)
        with pytest.raises(exceptions.ForbiddenError):
            other.update(unit, status="ERROR")
        assert ua.Resource.objects.get_one({"uuid": unit}).status == "ACTIVE"
        with pytest.raises(exceptions.ForbiddenError):
            other.delete(unit)
        with pytest.raises(exceptions.ForbiddenError):
            own.update(unit, node=other_node)
        assert own.update(unit, status="ERROR").status == "ERROR"
        invalid_key = StatusAPI(
            endpoint,
            encryptor=Encryptor(base64.b64decode(other_key.private_key), owner),
        ).resources(kind)
        with pytest.raises(exceptions.ForbiddenError):
            invalid_key.delete(unit)
        own.delete(unit)
        with pytest.raises(exceptions.NotFoundError):
            own.get(unit)
