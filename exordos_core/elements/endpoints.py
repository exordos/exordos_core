#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License").

from dataclasses import dataclass
import re
import uuid

from restalchemy.dm import filters
from restalchemy.dm import types
from restalchemy.storage.sql import engines

from exordos_core.common import exceptions
from exordos_core.common.dm import targets
from exordos_core.compute.dm import models as compute
from exordos_core.elements.dm import utils


PORT_START = 20000
PORT_END = 29999
NAME = re.compile(r"[A-Za-z0-9_-]{1,63}")
HTTP = "http"
TCP = "tcp"
ENDPOINT_TARGETS = {
    targets.NodeTarget.KIND: compute.Node,
    targets.NodeSetTarget.KIND: compute.NodeSet,
}


class EndpointSpec(types.SchemeDict):
    def __init__(self):
        super().__init__(
            {
                "port": types.Integer(min_value=1, max_value=65535),
                "protocol": types.Enum([HTTP, TCP]),
            }
        )

    @staticmethod
    def with_default(value):
        return {"protocol": HTTP, **value} if isinstance(value, dict) else value

    def validate(self, value):
        return super().validate(self.with_default(value))

    def from_simple_type(self, value):
        return super().from_simple_type(self.with_default(value))

    def to_simple_type(self, value):
        return super().to_simple_type(self.with_default(value))

    def to_openapi_spec(self, prop_kwargs):
        spec = super().to_openapi_spec(prop_kwargs)
        spec["properties"]["protocol"]["default"] = HTTP
        spec["required"] = ["port"]
        return spec


def validate_endpoints(value, target):
    if value and target not in ENDPOINT_TARGETS:
        raise exceptions.ValidateException(
            err="Service endpoints require a Node or NodeSet."
        )
    if any(not NAME.fullmatch(name) for name in value):
        raise exceptions.ValidateException(err="Invalid service endpoint name.")
    protocols = {}
    for endpoint in value.values():
        port = endpoint["port"]
        if PORT_START <= port <= PORT_END:
            raise exceptions.ValidateException(
                err=f"Port {port} is reserved for dynamic endpoints."
            )
        protocol = endpoint.get("protocol", HTTP)
        if protocols.setdefault(port, protocol) != protocol:
            raise exceptions.ValidateException(
                err=f"Service port {port} cannot mix HTTP and TCP endpoints."
            )


def validate_target_protocols(service, session):
    if not service.endpoints:
        return
    kind = service.target.kind
    target = str(service.target.owners()[0])
    session.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"em_service_protocols:{target}",),
    )
    publications = session.execute(
        """
        SELECT endpoints FROM em_services
        WHERE uuid <> %s AND project_id = %s AND target->>%s = %s
        """,
        (str(service.uuid), str(service.project_id), kind, target),
    ).fetchall()
    protocols = {
        endpoint["port"]: endpoint.get("protocol", HTTP)
        for endpoint in service.endpoints.values()
    }
    for row in publications:
        for endpoint in row["endpoints"].values():
            port = endpoint["port"]
            if port in protocols and protocols[port] != endpoint.get("protocol", HTTP):
                raise exceptions.ValidateException(
                    err=f"Port {port} cannot mix HTTP and TCP endpoints on one target."
                )


def endpoint_port(target, service, endpoint, *, allocate=False, session=None):
    engine = engines.engine_factory.get_engine()
    with engine.session_manager(session=session) as session:
        key = str(target), str(service), endpoint
        query = (
            "SELECT port FROM em_endpoint_addresses "
            "WHERE target = %s AND service = %s AND endpoint = %s"
        )
        row = session.execute(query, key).fetchone()
        if row is not None:
            return row["port"]
        if not allocate:
            raise KeyError(f"Awaiting an address for endpoint {service}:{endpoint}")
        # A single reconciliation may allocate addresses on several NodeSets.
        # Consistent lock ordering avoids deadlocks with concurrent allocation.
        session.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("em_endpoint_addresses",),
        )
        row = session.execute(query, key).fetchone()
        if row is not None:
            return row["port"]
        row = session.execute(
            """
            INSERT INTO em_endpoint_addresses (target, service, endpoint, port)
            SELECT %s, %s, %s, candidate
            FROM generate_series(%s::integer, %s::integer) AS ports(candidate)
            WHERE NOT EXISTS (
                SELECT 1 FROM em_endpoint_addresses
                WHERE target = %s AND port = candidate
            )
            ORDER BY candidate LIMIT 1
            RETURNING port
            """,
            (*key, PORT_START, PORT_END, str(target)),
        ).fetchone()
        if row is None:
            raise exceptions.ValidateException(
                err=f"Dynamic endpoint port range exhausted on target {target}."
            )
        return row["port"]


@dataclass(frozen=True, order=True)
class EndpointUse:
    consumer: uuid.UUID
    consumer_kind: str
    service: uuid.UUID
    endpoint: str


class EndpointReferences:
    def __init__(self, resource, engine):
        self.resource = resource
        self.engine = engine
        self.links = {}
        self.uses = set()
        self._consumer = {}
        for value in dict.fromkeys(utils.iter_link_references(resource.value)):
            link = utils.ResourceLink(value)
            _, _, parameter = link.parameter.partition(":")
            method = utils.LINK_METHOD.fullmatch(parameter)
            if method is None or method[1] != "endpoint":
                continue
            if method[2] is None:
                # A bare parameter may also be an ordinary field on another kind.
                try:
                    provider = self._service_resource(link.location)
                except exceptions.ValidateException:
                    pass
                else:
                    if provider.resource_link_prefix != "$core.em.services":
                        continue
            self.links[value] = (link.location, (method[2] or "default").strip())

    def resolve_link(self, value, fallback, *, allocate=False):
        if value not in self.links:
            return fallback(value)
        location, name = self.links[value]
        service, consumer_target = self._resolve_pair(
            location, name, allow_pending=False
        )
        consumer_kind, consumer_uuid = consumer_target
        port = endpoint_port(consumer_uuid, service.uuid, name, allocate=allocate)
        if allocate:
            self.uses.add(EndpointUse(consumer_uuid, consumer_kind, service.uuid, name))
        return f"127.0.0.1:{port}"

    def validate(self):
        for location, name in self.links.values():
            self._resolve_pair(location, name, allow_pending=True)

    def _service_resource(self, location):
        return self.engine.get_resource_by_link(
            element=self.resource.element, link=location
        ).original

    def _resolve_pair(self, location, name, *, allow_pending):
        service = self._service_resource(location)
        if service.resource_link_prefix != "$core.em.services":
            raise exceptions.ValidateException(err=f"{service.link} is not a Service.")
        if name not in service.value.get("endpoints", {}):
            raise exceptions.ValidateException(
                err=f"Service {service.link} has no endpoint {name!r}."
            )
        if allow_pending not in self._consumer:
            self._consumer[allow_pending] = self._party(
                self.resource, allow_pending=allow_pending
            )
        consumer_target, consumer_projects = self._consumer[allow_pending]
        _, provider_projects = self._party(service, allow_pending=allow_pending)
        if len(consumer_projects | provider_projects) > 1:
            raise exceptions.ValidateException(
                err="Endpoint must be in the consumer's project."
            )
        return service, consumer_target

    def _party(self, resource, *, allow_pending):
        value = resource.value
        target = self._target(resource, value, allow_pending)
        if value.get("project_id") is None:
            raise exceptions.ValidateException(
                err=f"{resource.link} requires a project_id."
            )
        project = self._render(resource, value["project_id"], allow_pending)
        if project is None and not allow_pending:
            raise exceptions.ValidateException(
                err=f"{resource.link} requires a project_id."
            )
        projects = {str(project)} if project is not None else set()
        if target is not None:
            kind, target_uuid = target
            owner = ENDPOINT_TARGETS[kind].objects.get_one_or_none(
                filters={"uuid": filters.EQ(target_uuid)}
            )
            if owner is not None:
                projects.add(str(owner.project_id))
                if kind == targets.NodeTarget.KIND and owner.node_set is not None:
                    raise exceptions.ValidateException(
                        err="Endpoint targets must be standalone Nodes or NodeSets."
                    )
        return target, projects

    def _target(self, resource, value, allow_pending):
        raw_target = value.get("target")
        if raw_target is None:
            raise exceptions.ValidateException(
                err=f"{resource.link} must target a Node or NodeSet."
            )
        if resource is self.resource and self.links.keys() & set(
            utils.iter_link_references([raw_target, value.get("project_id")])
        ):
            raise exceptions.ValidateException(
                err="Endpoint references require an independent project and target."
            )
        target = self._render(resource, raw_target, allow_pending)
        if target is None and allow_pending:
            return None
        if (
            not isinstance(target, dict)
            or (kind := target.get("kind")) not in ENDPOINT_TARGETS
        ):
            raise exceptions.ValidateException(
                err=f"{resource.link} must target a Node or NodeSet."
            )
        try:
            return kind, uuid.UUID(str(target.get(kind)))
        except ValueError as error:
            raise exceptions.ValidateException(
                err=f"{resource.link} has an invalid endpoint target."
            ) from error

    def _render(self, resource, value, allow_pending):
        try:
            return resource._recursive_render(value, self.engine)
        except KeyError:
            if not allow_pending:
                raise
            return None


def sync_resource_uses(resource, uses):
    engine = engines.engine_factory.get_engine()
    with engine.session_manager() as session:
        rows = session.execute(
            "SELECT consumer, consumer_kind, service, endpoint "
            "FROM em_endpoint_uses WHERE resource = %s",
            (str(resource),),
        ).fetchall()
        current = {EndpointUse(**row) for row in rows}
        for use in sorted(current - uses):
            session.execute(
                "DELETE FROM em_endpoint_uses "
                "WHERE resource = %s AND service = %s AND endpoint = %s",
                (str(resource), str(use.service), use.endpoint),
            )
        for use in sorted(uses - current):
            session.execute(
                "INSERT INTO em_endpoint_uses "
                "(resource, consumer, consumer_kind, service, endpoint) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    str(resource),
                    str(use.consumer),
                    use.consumer_kind,
                    str(use.service),
                    use.endpoint,
                ),
            )
