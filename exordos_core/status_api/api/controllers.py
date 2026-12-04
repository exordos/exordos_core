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

from exordos_core.elements.dm import res_models


class ApiEndpointController(controllers.RoutesListController):
    """Controller for /v1/ endpoint"""

    __TARGET_PATH__ = "/v1/"


class ResourcesController(ua_controllers.ResourcesController):
    def create(self, parent_resource, **kwargs):
        if parent_resource.kind == res_models.ServiceNode.get_resource_kind():
            res_uuid = kwargs.get("res_uuid")
            target = (
                ua_models.TargetResource.objects.get_one_or_none(
                    filters={"res_uuid": filters.EQ(res_uuid)}
                )
                if res_uuid is not None
                else None
            )
            self._require_request_node(target.agent if target else None)
        return super().create(parent_resource=parent_resource, **kwargs)
