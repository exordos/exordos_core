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

from gcl_sdk.agents.universal.status_api import routes as status_routes
from restalchemy.api import routes

from exordos_core.status_api.api import controllers


class UniversalAgentsRoute(status_routes.UniversalAgentsRoute):
    __controller__ = controllers.UniversalAgentsController


class ResourcesRoute(status_routes.ResourcesRoute):
    __controller__ = controllers.ResourcesController


class KindRoute(status_routes.KindRoute):
    resources = routes.route(ResourcesRoute, resource_route=True)


class ApiEndpointRoute(routes.Route):
    """Handler for /v1/ endpoint"""

    __controller__ = controllers.ApiEndpointController
    __allow_methods__ = [routes.FILTER]

    agents = routes.route(UniversalAgentsRoute)
    node_verifiers = routes.route(status_routes.NodeVerifiersRoute)
    kind = routes.route(KindRoute)
