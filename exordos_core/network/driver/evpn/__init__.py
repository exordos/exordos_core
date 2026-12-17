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


from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.storage import exceptions as ra_storage_exc
from restalchemy.storage.sql import utils as sql_utils

from exordos_core.compute.dm import models
from exordos_core.network import ipam
from exordos_core.network.driver.evpn import common
from exordos_core.network.driver.evpn import driver
from exordos_core.network.driver.evpn.common import LOG
from exordos_core.network.evpn.dm import models as evpn_models
from exordos_core.vs.dm import models as vs_models

ACTIVE_STATUS = common.ACTIVE_STATUS
CONF = common.CONF
DEFAULT_NETBOOT_URL = common.DEFAULT_NETBOOT_URL
NF_SLICE_NS = common.NF_SLICE_NS
SUBNET_KIND = common.SUBNET_KIND
VXLAN_OVERHEAD = common.VXLAN_OVERHEAD
EvpnVniExhausted = common.EvpnVniExhausted
InvalidEvpnDriverSpec = common.InvalidEvpnDriverSpec
_COMPARISON_READS = common._COMPARISON_READS
_RECONCILE_READS = common._RECONCILE_READS
_cached_read = common._cached_read
_comparison_read = common._comparison_read
_default_proxy_forwards = common._default_proxy_forwards
_granted_image_origins = common._granted_image_origins
_image_origins = common._image_origins
_origin_prefix = common._origin_prefix
_platform_ports = common._platform_ports
_proxy_service_domains = common._proxy_service_domains
_proxy_service_ports = common._proxy_service_ports
_proxy_service_rows = common._proxy_service_rows
_proxy_services = common._proxy_services
_published_addresses = common._published_addresses
_refused_image_origins = common._refused_image_origins
effective_underlay_mtu = common.effective_underlay_mtu
evpn_opts = common.evpn_opts
unreachable_origin = common.unreachable_origin
OvsEvpnNetworkDriver = driver.OvsEvpnNetworkDriver

__all__ = [
    "ACTIVE_STATUS",
    "CONF",
    "DEFAULT_NETBOOT_URL",
    "EvpnVniExhausted",
    "InvalidEvpnDriverSpec",
    "LOG",
    "NF_SLICE_NS",
    "OvsEvpnNetworkDriver",
    "SUBNET_KIND",
    "VXLAN_OVERHEAD",
    "_COMPARISON_READS",
    "_RECONCILE_READS",
    "_cached_read",
    "_comparison_read",
    "_default_proxy_forwards",
    "_granted_image_origins",
    "_image_origins",
    "_origin_prefix",
    "_platform_ports",
    "_proxy_service_domains",
    "_proxy_service_ports",
    "_proxy_service_rows",
    "_proxy_services",
    "_published_addresses",
    "_refused_image_origins",
    "effective_underlay_mtu",
    "evpn_models",
    "evpn_opts",
    "ipam",
    "models",
    "ra_storage_exc",
    "sql_utils",
    "ua_models",
    "unreachable_origin",
    "vs_models",
]
