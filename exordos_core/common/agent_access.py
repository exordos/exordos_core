#    Copyright 2026 Genesis Corporation.
#    Licensed under the Apache License, Version 2.0 (the "License").

import http

from cryptography import exceptions as crypto_exceptions
from gcl_sdk.agents.universal.api import packers
from restalchemy.common import exceptions


class AgentAccessDenied(exceptions.RestAlchemyException):
    code = http.HTTPStatus.FORBIDDEN
    message = "The resource is not owned by the requesting node."


class AgentAccessMixin:
    def _encryption_info(self):
        context = getattr(self._req, "context", None)
        info = getattr(context, "encryption_information", None)
        if isinstance(info, packers.BaseEncryptionInformation):
            return info
        return None

    def _request_node_uuid(self):
        info = self._encryption_info()
        if info is None or isinstance(info, packers.NoEncryptionInformation):
            return None
        return info.node_uuid

    def _require_request_node(self, node):
        request_node = self._request_node_uuid()
        if request_node is not None and str(request_node) != str(node):
            raise AgentAccessDenied()

    def _is_encryption_required(self):
        info = self._encryption_info()
        return (
            info is not None
            and not isinstance(info, packers.NoEncryptionInformation)
            and info.is_requires_encryption()
        )

    def _verify_encrypted_request(self):
        if not self._is_encryption_required():
            return
        if self._req.content_type != packers.ENCRYPTED_JSON_CONTENT_TYPE:
            raise AgentAccessDenied()
        # RestAlchemy does not unpack the encrypted body on GET or DELETE.
        packer = packers.ExordosAgentEncryptedJsonPacker(None, request=self._req)
        try:
            packer.unpack(self._req.body)
        except (crypto_exceptions.InvalidTag, ValueError) as error:
            raise AgentAccessDenied() from error


class AgentControllerMixin(AgentAccessMixin):
    def get(self, uuid, **kwargs):
        if self._req.method == "GET":
            self._verify_encrypted_request()
        agent = super().get(uuid, **kwargs)
        self._require_request_node(agent.node)
        return agent

    def create(self, **kwargs):
        if "node" in kwargs:
            self._require_request_node(kwargs["node"])
        return super().create(**kwargs)

    def update(self, uuid, **kwargs):
        if "node" in kwargs:
            self._require_request_node(kwargs["node"])
        return super().update(uuid, **kwargs)

    def delete(self, uuid):
        self._verify_encrypted_request()
        agent = self.get(uuid)
        agent.delete()
        if self._is_encryption_required():
            return agent
        return None
