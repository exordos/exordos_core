#    Copyright 2025-2026 Genesis Corporation.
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

from concurrent import futures
import logging
import time
import uuid as sys_uuid

from gcl_looper.services import basic
from gcl_sdk.agents.universal import utils as ua_utils
from gcl_sdk.agents.universal.clients.backend import db as db_back
from gcl_sdk.agents.universal.clients.orch import db as orch_db
from gcl_sdk.agents.universal.drivers import core as ua_core_drivers
from gcl_sdk.agents.universal.services import agent as ua_agent_service
from gcl_sdk.agents.universal.services import scheduler as ua_scheduler_service
from gcl_sdk.events import constants as event_c
from gcl_sdk.events.services import senders
from oslo_config import cfg
from restalchemy.dm import filters as dm_filters

from exordos_core.cloud import agent
from exordos_core.cloud import links
from exordos_core.common import features
from exordos_core.compute import constants as nc
from exordos_core.compute.builders import node as node_builder_svc
from exordos_core.compute.builders import node_set as set_builder_svc
from exordos_core.compute.builders import pool as pool_builder_svc
from exordos_core.compute.builders import volume as volume_builder_svc
from exordos_core.compute.dm import models as compute_models
from exordos_core.compute.node_set.dm import models as node_set_models
from exordos_core.compute.scheduler import service as n_scheduler_service
from exordos_core.compute.scheduler.driver.filters import affinity
from exordos_core.compute.scheduler.driver.filters import available
from exordos_core.compute.scheduler.driver.weighter import relative
from exordos_core.config import service as config_service
from exordos_core.dns_sync import service as dns_sync_service
from exordos_core.elements.builders import service as service_builder_svc
from exordos_core.elements.services import builders as em_builders
from exordos_core.iam import service as iam_service
from exordos_core.janitor import service as janitor_service
from exordos_core.metrics import opts as metrics_opts
from exordos_core.metrics import service as metrics_service
from exordos_core.network import service as n_network_service
from exordos_core.network.border.builders import iaas as net_border_iaas
from exordos_core.network.border.builders import paas as net_border_paas
from exordos_core.network.border.dm import models as border_models
from exordos_core.network.lb.builders import iaas as net_lb_iaas
from exordos_core.network.lb.builders import paas as net_lb_paas
from exordos_core.network.lb.dm import models as lb_models
from exordos_core.secret import service as secret_service
from exordos_core.secret.builders import service as secret_builder_svc
from exordos_core.storage.builders import cluster as cluster_builder_svc
from exordos_core.storage.scheduler import service as cluster_scheduler_service
from exordos_core.telemetry import service as telemetry_service
from exordos_core.vs.builders import service as vs_builder_svc

LOG = logging.getLogger(__name__)
CONF = cfg.CONF
NODE_SET_TF_STORAGE = "/var/lib/exordos/exordos_core/node_set/target_fields.json"
NODE_SET_TARGET_TF_STORAGE = (
    "/var/lib/exordos/exordos_core/target_node_set/target_fields.json"
)


class GeneralService(basic.BasicService):
    def __init__(self, iter_min_period=3, iter_pause=0.1):
        super().__init__(iter_min_period=iter_min_period, iter_pause=iter_pause)

        # TODO(akremenetsky): Form a pipliene from the configuration
        # and entry points
        pool_filters = [
            available.CoresRamAvailableFilter(),
            affinity.DummySoftAntiAffinityFilter(),
        ]
        pool_weighters = [
            relative.RelativeCoreRamWeighter(),
        ]
        machine_filters = [
            available.HWCoresRamAvailableFilter(),
        ]
        machine_weighters = [
            relative.SimpleMachineWeighter(),
        ]

        # The simplest way to enable the nested services
        # It will be reworked in the future
        n_scheduler = n_scheduler_service.SchedulerService(
            pool_filters=pool_filters,
            pool_weighters=pool_weighters,
            machine_filters=machine_filters,
            machine_weighters=machine_weighters,
            iter_min_period=iter_min_period,
        )
        n_network = n_network_service.NetworkService(iter_min_period=iter_min_period)
        node_builder = node_builder_svc.NodeBuilderService(
            iter_min_period=iter_min_period
        )
        volume_builder = volume_builder_svc.VolumeBuilderService(
            iter_min_period=iter_min_period
        )
        pool_driver = agent.ControllerPoolAgentDriver(
            meta_file="/var/lib/exordos/exordos_core/pool_agent_meta.json"
        )
        pool_agent_uuid = sys_uuid.uuid5(ua_utils.system_uuid(), "machine_pool_agent")
        self._pool_agent = agent.ControllerPoolAgentService(
            agent_uuid=pool_agent_uuid,
            system_uuid=pool_agent_uuid,
            verify_node_on_register=False,
            orch_client=orch_db.DatabaseOrchClient(),
            caps_drivers=[pool_driver],
            facts_drivers=[],
            iter_min_period=iter_min_period,
            payload_path=None,
        )

        set_builder = set_builder_svc.NodeSetBuilderService(
            instance_model=node_set_models.NodeSet,
            project_id=nc.NODE_SET_PROJECT,
        )
        service_builder = service_builder_svc.ServiceNodeBuilder()
        net_lb_iaas_builder = net_lb_iaas.LBBuilder(
            instance_model=lb_models.IaasLB,
            project_id=nc.NODE_SET_PROJECT,
        )
        net_lb_paas_builder = net_lb_paas.LBBuilder()
        net_border_iaas_builder = net_border_iaas.BorderIaasBuilder(
            instance_model=border_models.IaasBorder,
            project_id=nc.NODE_SET_PROJECT,
        )
        net_border_paas_builder = net_border_paas.BorderBuilder()

        # Infra scheduler
        infra_scheduler = ua_scheduler_service.UniversalAgentSchedulerService(
            capabilities=["set_agent_node", "target_node_set"],
            iter_min_period=iter_min_period,
        )

        # Infra agent
        orch_client = orch_db.DatabaseOrchClient()
        agent_uuid = sys_uuid.uuid5(ua_utils.system_uuid(), "set_agent")

        spec = db_back.ModelSpec(
            kind="set_agent_node",
            model=compute_models.Node,
            filters={"project_id": dm_filters.EQ(str(nc.NODE_SET_PROJECT))},
        )
        db_core_driver = ua_core_drivers.DatabaseCapabilityDriver(
            model_specs=[spec],
            target_fields_storage_path=NODE_SET_TF_STORAGE,
        )

        node_spec = db_back.ModelSpec(
            kind="target_node_set",
            model=compute_models.NodeSet,
            filters={"project_id": dm_filters.EQ(str(nc.NODE_SET_PROJECT))},
        )
        node_db_core_driver = ua_core_drivers.DatabaseCapabilityDriver(
            model_specs=[node_spec],
            target_fields_storage_path=NODE_SET_TARGET_TF_STORAGE,
        )

        caps_drivers = [
            db_core_driver,
            node_db_core_driver,
        ]

        facts_drivers = []

        infra_agent = ua_agent_service.UniversalAgentService(
            agent_uuid=agent_uuid,
            orch_client=orch_client,
            caps_drivers=caps_drivers,
            facts_drivers=facts_drivers,
            iter_min_period=iter_min_period,
            payload_path=None,
        )

        pool_builder_service = pool_builder_svc.PoolBuilderService(
            uuid=sys_uuid.uuid5(ua_utils.system_uuid(), "pool_builder"),
            orch_client=orch_db.DatabaseOrchClient(),
            iter_min_period=iter_min_period,
        )

        storage_services = []
        if features.rawstor_enabled():
            storage_services = [
                cluster_builder_svc.StorageClusterBuilderService(
                    uuid=sys_uuid.uuid5(
                        ua_utils.system_uuid(), "storage_cluster_builder"
                    ),
                    orch_client=orch_db.DatabaseOrchClient(),
                    iter_min_period=iter_min_period,
                ),
                cluster_scheduler_service.StorageClusterSchedulerService(
                    iter_min_period=iter_min_period,
                ),
            ]

        # ValuesStore
        vs_builder_service = vs_builder_svc.VSBuilderService(
            iter_min_period=iter_min_period,
        )

        cfg_service = config_service.ConfigServiceBuilder(
            iter_min_period=iter_min_period,
        )
        secret_svc = secret_service.SecretServiceBuilder(
            iter_min_period=iter_min_period,
        )
        secret_builder = secret_builder_svc.SecretBuilder(
            iter_min_period=iter_min_period
        )
        password_builder = secret_builder_svc.PasswordBuilder(
            iter_min_period=iter_min_period
        )
        cert_builder = secret_builder_svc.CertificateBuilder(
            iter_min_period=iter_min_period
        )
        # Build the event sender only when event delivery is enabled (the
        # exordos_notification element drops an [events] override into the
        # config dir). When disabled, build_from_config would receive a None
        # event_type_mapping_filepath and crash, so skip it entirely.
        if CONF[event_c.DOMAIN].enabled:
            event_sender = senders.EventSenderService.build_from_config()
        else:
            event_sender = None
        em_builder = em_builders.ElementManagerBuilder(iter_min_period=iter_min_period)
        token_renewal = iam_service.TokenRenewalService(
            iter_min_period=iter_min_period,
        )
        janitor = janitor_service.ExpiredEmailConfirmationCodeJanitorService(
            iter_min_period=60 * 60,
        )

        # Telemetry
        telemetry = telemetry_service.TelemetryService(
            iter_min_period=60 * 60,
        )

        # DNS Sync
        dns_sync = dns_sync_service.DNSSyncService(
            iter_min_period=iter_min_period * 2,
        )

        # Platform state metrics for the observability dashboards
        if CONF[metrics_opts.DOMAIN].enabled:
            state_metrics = metrics_service.StateMetricsService(
                textfile_path=CONF[metrics_opts.DOMAIN].textfile_path,
                iter_min_period=CONF[metrics_opts.DOMAIN].period,
            )
        else:
            state_metrics = None

        self._services = [
            vs_builder_service,
            set_builder,
            infra_scheduler,
            infra_agent,
            n_scheduler,
            n_network,
            links.CloudLinkService(iter_min_period=iter_min_period),
            pool_builder_service,
            *storage_services,
            node_builder,
            volume_builder,
            self._pool_agent,
            cfg_service,
            service_builder,
            net_lb_iaas_builder,
            net_lb_paas_builder,
            net_border_iaas_builder,
            net_border_paas_builder,
            secret_svc,
            secret_builder,
            password_builder,
            cert_builder,
            token_renewal,
            em_builder,
            dns_sync,
            # non-essential services should be last
            janitor,
            telemetry,
        ]
        if state_metrics is not None:
            self._services.append(state_metrics)
        if event_sender is not None:
            self._services.append(event_sender)
        # Glance uploads can take minutes. Keep one pool pass in flight
        # without delaying unrelated builders or queuing stale passes.
        self._pool_worker = futures.ThreadPoolExecutor(max_workers=1)
        self.add_finishes(self._pool_worker.shutdown)
        self._pool_pass = None
        self._next_run_times = {id(s): 0 for s in self._services}

    def _setup(self):
        LOG.info("Setup all services")
        for service in self._services:
            service._setup()

    def _iteration(self):
        now = time.monotonic()
        for service in self._services:
            svc_id = id(service)
            if now >= self._next_run_times[svc_id]:
                self._next_run_times[svc_id] = now + service._iter_min_period
                if service is not self._pool_agent:
                    service._loop_iteration()
                elif self._pool_pass is None or self._pool_pass.done():
                    self._pool_pass = self._pool_worker.submit(service._loop_iteration)
