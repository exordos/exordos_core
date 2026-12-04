#    Copyright 2025 Genesis Corporation.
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
from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.status_api import controllers as ua_controllers
from restalchemy.api import controllers
from restalchemy.dm import filters

from exordos_core.common import agent_access
from exordos_core.elements.dm import res_models


class ApiEndpointController(controllers.RoutesListController):
    """Controller for /v1/ endpoint"""

    __TARGET_PATH__ = "/v1/"


class UniversalAgentsController(
    agent_access.AgentControllerMixin, ua_controllers.UniversalAgentsController
):
    pass


class ResourcesController(agent_access.AgentAccessMixin, ua_controllers.ResourcesController):
    def create(self, parent_resource, **kwargs):
        request_node = self._request_node_uuid()
        if request_node is not None and kwargs.get("node") is None:
            kwargs["node"] = request_node
        self._require_request_node(kwargs.get("node"))
        kind = parent_resource.kind
        if kwargs.get("kind", parent_resource).kind != kind:
            raise agent_access.AgentAccessDenied()
        kwargs["kind"] = parent_resource
        res_uuid = kwargs.get("res_uuid")
        target = (
            ua_models.TargetResource.objects.get_one_or_none(
                filters={"res_uuid": filters.EQ(res_uuid)}
            )
            if res_uuid is not None
            else None
        )
        if target is not None and (target.uuid, target.kind) != (kwargs.get("uuid"), kind):
            raise agent_access.AgentAccessDenied()
        if parent_resource.kind == res_models.ServiceNode.get_resource_kind():
            self._require_request_node(target.agent if target else None)
        return super().create(parent_resource=parent_resource, **kwargs)

    def get(self, uuid, parent_resource, **kwargs):
        if self._req.method == "GET":
            self._verify_encrypted_request()
        resource = super().get(uuid, parent_resource, **kwargs)
        self._require_request_node(resource.node)
        return resource

    def update(self, parent_resource, uuid, **kwargs):
        if "node" in kwargs:
            self._require_request_node(kwargs["node"])
        if kwargs.pop("kind", parent_resource).kind != parent_resource.kind:
            raise agent_access.AgentAccessDenied()
        kwargs.pop("res_uuid", None)
        return super().update(parent_resource, uuid, **kwargs)

    def delete(self, parent_resource, uuid):
        self._verify_encrypted_request()
        resource = self.get(uuid, parent_resource)
        resource.delete()
        if self._is_encryption_required():
            return resource
        return None
