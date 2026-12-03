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

import logging
import typing as tp
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed448
from cryptography.hazmat.primitives.asymmetric import ed25519
from gcl_certbot_plugin import acme
from gcl_certbot_plugin import clients as dns_clients
from gcl_certbot_plugin.acme import acme_lib_client
from gcl_sdk.agents.universal.clients.backend import base
from gcl_sdk.agents.universal.clients.backend import exceptions
from gcl_sdk.agents.universal.dm import models
from restalchemy.dm import filters as dm_filters
from restalchemy.storage import exceptions as ra_exc

from exordos_core.agent.universal.drivers.secret.dm import models as driver_dm
from exordos_core.common import rawstor_pki
from exordos_core.common import spiffe
from exordos_core.secret import constants as sc
from exordos_core.secret.dm import models as secret_dm

LOG = logging.getLogger(__name__)


class CertBotBackendClient(base.AbstractBackendClient):
    """Cert bot backend client."""

    def __init__(
        self,
        dns_client: dns_clients.TinyDNSCoreClient,
        admin_email: str,
        private_key_path: str,
        directory_url: str = acme.DIRECTORY_URL_PROD,
    ) -> None:
        self._dns_client = dns_client
        self._admin_email = admin_email
        self._client_acme: tp.Optional[acme_lib_client.ClientV2] = None
        self._private_key_path = private_key_path
        self._directory_url = directory_url

    def _get_or_create_acme_client(self) -> acme_lib_client.ClientV2:
        if self._client_acme is None:
            self._client_acme = acme.get_acme_client(
                private_client_key=acme.get_or_create_client_private_key(
                    self._private_key_path
                ),
                email=self._admin_email,
                directory_url=self._directory_url,
            )
        return self._client_acme

    def get(self, resource: models.Resource) -> tp.Dict[str, tp.Any]:
        """Get the resource value in dictionary format."""
        try:
            cert = driver_dm.Certificate.objects.get_one(
                filters={
                    "uuid": dm_filters.EQ(resource.uuid),
                },
            )
        except ra_exc.RecordNotFound:
            raise exceptions.ResourceNotFound(resource=resource)

        return cert.to_resource_value()

    @staticmethod
    def _manual_certificate(resource: models.Resource) -> driver_dm.Certificate:
        value = resource.value
        certificate = secret_dm.Certificate.validate_manual_certificate(
            value.get("key"), value.get("cert")
        )
        private_key = serialization.load_pem_private_key(
            value["key"].encode(), password=None
        )
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(certificate.subject)
            .sign(
                private_key,
                None
                if isinstance(
                    private_key, (ed25519.Ed25519PrivateKey, ed448.Ed448PrivateKey)
                )
                else hashes.SHA256(),
            )
        )
        return driver_dm.Certificate.from_cert_resource(
            resource,
            value["key"].encode(),
            csr.public_bytes(serialization.Encoding.PEM),
            value["cert"],
            certificate.not_valid_after_utc,
        )

    @staticmethod
    def _spiffe_certificate(resource: models.Resource) -> driver_dm.Certificate:
        value = resource.value
        method = value["method"]
        domain = spiffe.trust_domain(method["spiffe_id"])
        extensions = ()
        if method["kind"] == "rawstor":
            if uuid.UUID(str(value["project_id"])) != rawstor_pki.AUTHORITY_PROJECT:
                raise ValueError("RawStor authority requires the administrator project")
            extensions = rawstor_pki.permissions(
                method["spiffe_id"], method.get("object_id")
            )
        project = uuid.UUID(str(value["project_id"]))
        authority_id = uuid.uuid5(project, f"spiffe://{domain}")
        try:
            authority = driver_dm.SPIFFEAuthority.objects.get_one(
                filters={"uuid": dm_filters.EQ(authority_id)}
            )
        except ra_exc.RecordNotFound:
            issued = spiffe.create_authority(domain)
            authority = driver_dm.SPIFFEAuthority(
                uuid=authority_id,
                project_id=project,
                trust_domain=domain,
                key=issued.key.decode(),
                cert=issued.cert,
            )
            # INSERT, not an upsert: concurrent issuers must never replace a CA.
            # A conflicting transaction rolls back and reconciliation retries.
            authority.insert()
        issued = spiffe.issue_certificate(
            authority.key.encode(),
            authority.cert,
            method["spiffe_id"],
            method.get("validity_days", 30),
            extensions=extensions,
        )
        return driver_dm.Certificate.from_cert_resource(
            resource, issued.key, issued.csr, issued.cert, issued.expiration_at
        )

    def create(self, resource: models.Resource) -> tp.Dict[str, tp.Any]:
        """Creates the resource. Returns the created resource."""
        try:
            self.get(resource)
        except exceptions.ResourceNotFound:
            pass
        else:
            raise exceptions.ResourceAlreadyExists(resource=resource)

        kind = resource.value.get("method", {}).get("kind")
        if kind in ("manual", "spiffe", "rawstor"):
            driver_cert = (
                self._manual_certificate(resource)
                if kind == "manual"
                else self._spiffe_certificate(resource)
            )
            driver_cert.save()
            return driver_cert.to_resource_value()

        cert = secret_dm.Certificate.from_ua_resource(resource)

        # Create cert via DNS
        pkey_pem, csr_pem, fullchain_pem = acme.create_cert(
            self._get_or_create_acme_client(),
            self._dns_client,
            cert.domains,
        )
        cert_x509 = x509.load_pem_x509_certificate(fullchain_pem.encode())
        expiration_at = cert_x509.not_valid_after_utc

        # Build storage_cert and save
        driver_cert = driver_dm.Certificate.from_cert_resource(
            resource, pkey_pem, csr_pem, fullchain_pem, expiration_at
        )

        driver_cert.save()
        return driver_cert.to_resource_value()

    def update(self, resource: models.Resource) -> tp.Dict[str, tp.Any]:
        """Update the resource. Returns the updated resource."""
        try:
            cert = driver_dm.Certificate.objects.get_one(
                filters={
                    "uuid": dm_filters.EQ(resource.uuid),
                },
            )
        except ra_exc.RecordNotFound:
            raise exceptions.ResourceNotFound(resource=resource)

        if resource.value.get("method", {}).get("kind") in ("spiffe", "rawstor"):
            value = resource.value
            if (
                cert.meta.get("method") != value["method"]
                or str(cert.meta.get("project_id")) != str(value["project_id"])
                or cert.is_under_threshold()
            ):
                issued = self._spiffe_certificate(resource)
                for field in (
                    "pkey",
                    "csr",
                    "fullchain",
                    "expiration_at",
                    "meta",
                    "status",
                ):
                    setattr(cert, field, getattr(issued, field))
            else:
                cert.meta = value.copy()
                cert.meta["status"] = sc.SecretStatus.ACTIVE.value
            cert.update()
            return cert.to_resource_value()

        if resource.value.get("method", {}).get("kind") == "manual":
            driver_cert = self._manual_certificate(resource)
            # Update the existing row atomically so a failed write keeps the old pair.
            for field in (
                "pkey",
                "csr",
                "fullchain",
                "expiration_at",
                "meta",
                "status",
            ):
                setattr(cert, field, getattr(driver_cert, field))
            cert.update()
            return cert.to_resource_value()

        # If switching from manual or changing domains, issue a new certificate.
        # We use create_cert (not renew_cert) because the domain set is
        # fundamentally different – the old key/CSR may not cover the
        # new domains.
        if cert.meta.get("method", {}).get("kind") in (
            "manual",
            "spiffe",
            "rawstor",
        ) or set(cert["meta"]["domains"]) != set(resource.value["domains"]):
            LOG.info(
                "Certificate %s requires re-issuing: method %s -> %s, domains %s -> %s",
                resource.uuid,
                cert.meta.get("method", {}).get("kind"),
                resource.value.get("method", {}).get("kind"),
                cert["meta"]["domains"],
                resource.value["domains"],
            )
            pkey_pem, csr_pem, fullchain_pem = acme.create_cert(
                self._get_or_create_acme_client(),
                self._dns_client,
                resource.value["domains"],
            )
            cert_x509 = x509.load_pem_x509_certificate(fullchain_pem.encode())
            expiration_at = cert_x509.not_valid_after_utc

            driver_cert = driver_dm.Certificate.from_cert_resource(
                resource, pkey_pem, csr_pem, fullchain_pem, expiration_at
            )

            # Keep the previous pair in storage if replacement persistence fails.
            for field in (
                "pkey",
                "csr",
                "fullchain",
                "expiration_at",
                "meta",
                "status",
            ):
                setattr(cert, field, getattr(driver_cert, field))
            cert.update()
            return cert.to_resource_value()

        # Should the cert be renewed?
        if not cert.is_under_threshold():
            # The certificate itself is untouched, but the other target
            # fields live in meta and the agent compares the hash of what
            # is returned here against the target resource, so a stale
            # field never converges.
            meta = resource.value.copy()
            meta["status"] = sc.SecretStatus.ACTIVE.value
            if meta != cert.meta:
                cert.meta = meta
                cert.save()

            return cert.to_resource_value()

        pkey_pem, csr_pem, fullchain_pem = acme.renew_cert(
            self._get_or_create_acme_client(),
            self._dns_client,
            resource.value["domains"],
            cert.pkey.encode(),
        )
        cert_x509 = x509.load_pem_x509_certificate(fullchain_pem.encode())
        expiration_at = cert_x509.not_valid_after_utc

        driver_cert = driver_dm.Certificate.from_cert_resource(
            resource, pkey_pem, csr_pem, fullchain_pem, expiration_at
        )

        cert.delete()
        driver_cert.save()
        return driver_cert.to_resource_value()

    def list(self, kind: str, **kwargs) -> tp.List[tp.Dict[str, tp.Any]]:
        """Lists all resources by kind."""
        certs = driver_dm.Certificate.objects.get_all()

        return [cert.to_resource_value() for cert in certs]

    def delete(self, resource: models.Resource) -> None:
        """Delete the resource."""
        try:
            self.get(resource)
        except exceptions.ResourceNotFound:
            raise exceptions.ResourceNotFound(resource=resource)

        cert = driver_dm.Certificate.objects.get_one(
            filters={
                "uuid": dm_filters.EQ(resource.uuid),
            }
        )
        if cert.meta.get("method", {}).get("kind") not in (
            "manual",
            "spiffe",
            "rawstor",
        ):
            acme.revoke_cert(self._get_or_create_acme_client(), cert.fullchain)
        cert.delete()
