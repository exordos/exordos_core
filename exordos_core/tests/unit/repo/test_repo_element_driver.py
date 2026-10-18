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

from unittest import mock
import uuid as sys_uuid

import pytest

from exordos_core.common import constants as c
from exordos_core.repo.agents.universal.drivers import repo_element as driver
from exordos_core.repo.builders import element as re_builder
from exordos_core.repo.dm import models as repo_models


def test_installed_manifest_resolves_fields_without_database_model_spec(tmp_path):
    capability = driver.RepoElementCapabilityDriver(agent_work_dir=str(tmp_path))
    resource = mock.Mock(
        kind=driver.KIND,
        value={"name": "core", "manifest": {"name": "core", "version": "1.0.0"}},
    )
    assert capability._resolve_target_fields(resource) == {
        "name": None,
        "manifest": {"name": None, "version": None},
    }


class TestMakeInstalledManifest:
    """Tests for RepoEmBackendClient._make_installed_manifest."""

    def _make_client(self):
        storage = mock.MagicMock()
        return driver.RepoEmBackendClient(tf_storage=storage)

    def _make_em_manifest(self, name="core", version="1.0.0"):
        em_manifest = mock.MagicMock()
        em_manifest.uuid = sys_uuid.uuid4()
        em_manifest.name = name
        em_manifest.version = version
        em_manifest.description = "Test manifest"
        em_manifest.project_id = c.ZERO_UUID
        em_manifest.api_version = "v1"
        em_manifest.schema_version = 1
        em_manifest.openapi_spec = None
        em_manifest.exports = {}
        em_manifest.imports = {}
        em_manifest.requirements = {}
        em_manifest.resources = {}
        em_manifest.tags = []
        return em_manifest

    def _make_em_element(self, name="core", version="1.0.0"):
        em_element = mock.MagicMock()
        em_element.uuid = sys_uuid.uuid4()
        em_element.name = name
        em_element.version = version
        return em_element

    def _make_repo_element(self, name="core", version="1.0.0"):
        repo_element = mock.MagicMock()
        repo_element.name = name
        repo_element.version = version
        repo_element.manifest = {
            "name": name,
            "version": version,
            "resources": {"test": {}},
        }
        return repo_element

    def test_with_repo_element_and_em_element(self):
        """Should use em_element when both repo_element and em_element are present."""
        client = self._make_client()
        em_manifest = self._make_em_manifest()
        em_element = self._make_em_element()

        result = client._make_installed_manifest(em_manifest, em_element.uuid)

        assert result.uuid == em_manifest.uuid
        assert result.name == em_manifest.name
        assert result.version == em_manifest.version
        assert result.description == em_manifest.description
        assert result.element == em_element.uuid
        assert result.status == repo_models.RepoElementStatus.ACTIVE.value
        assert result.project_id == em_manifest.project_id
        # Manifest should be built from em_manifest
        expected_manifest = {
            "name": em_manifest.name,
            "version": em_manifest.version,
            "api_version": em_manifest.api_version,
            "description": em_manifest.description,
            "schema_version": em_manifest.schema_version,
        }
        assert result.manifest == expected_manifest

    def test_with_repo_element_without_em_element(self):
        """Should use em_element=None when em_element is None."""
        client = self._make_client()
        em_manifest = self._make_em_manifest()

        result = client._make_installed_manifest(em_manifest, None)

        assert result.uuid == em_manifest.uuid
        assert result.element is None
        # Manifest should be built from em_manifest
        expected_manifest = {
            "name": em_manifest.name,
            "version": em_manifest.version,
            "api_version": em_manifest.api_version,
            "description": em_manifest.description,
            "schema_version": em_manifest.schema_version,
        }
        assert result.manifest == expected_manifest

    def test_without_repo_element_with_em_element(self):
        """Should use manifest from em_manifest when em_element is provided."""
        client = self._make_client()
        em_manifest = self._make_em_manifest()
        em_element = self._make_em_element()

        result = client._make_installed_manifest(em_manifest, em_element.uuid)

        assert result.uuid == em_manifest.uuid
        assert result.element == em_element.uuid
        # Manifest should be built from em_manifest
        expected_manifest = {
            "name": em_manifest.name,
            "version": em_manifest.version,
            "api_version": em_manifest.api_version,
            "description": em_manifest.description,
            "schema_version": em_manifest.schema_version,
        }
        assert result.manifest == expected_manifest

    def test_without_repo_element_without_em_element(self):
        """Should use manifest from em_manifest and element=None when em_element is None."""
        client = self._make_client()
        em_manifest = self._make_em_manifest()

        result = client._make_installed_manifest(em_manifest, None)

        assert result.uuid == em_manifest.uuid
        assert result.element is None
        # Manifest should be built from em_manifest
        expected_manifest = {
            "name": em_manifest.name,
            "version": em_manifest.version,
            "api_version": em_manifest.api_version,
            "description": em_manifest.description,
            "schema_version": em_manifest.schema_version,
        }
        assert result.manifest == expected_manifest

    def test_with_non_empty_optional_fields(self):
        """Should include non-empty optional fields in the manifest."""
        client = self._make_client()
        em_manifest = self._make_em_manifest()
        em_manifest.tags = ["env:prod"]
        em_manifest.exports = {"exp1": {}}
        em_manifest.imports = {"imp1": {}}
        em_manifest.requirements = {"dep": {"from_version": "1.0.0"}}
        em_manifest.resources = {"res1": {}}
        em_manifest.openapi_spec = {"paths": {}}
        em_element = self._make_em_element()

        result = client._make_installed_manifest(em_manifest, em_element.uuid)

        assert result.manifest["tags"] == ["env:prod"]
        assert result.manifest["exports"] == {"exp1": {}}
        assert result.manifest["imports"] == {"imp1": {}}
        assert result.manifest["requirements"] == {"dep": {"from_version": "1.0.0"}}
        assert result.manifest["resources"] == {"res1": {}}
        assert result.manifest["openapi_spec"] == {"paths": {}}


class TestMakeEmManifest:
    """Tests for RepoEmBackendClient._make_em_manifest."""

    def _make_client(self):
        storage = mock.MagicMock()
        return driver.RepoEmBackendClient(tf_storage=storage)

    def _make_installed(self, manifest=None):
        manifest = manifest or {
            "name": "core",
            "version": "1.0.0",
            "resources": {"res1": {}},
            "requirements": {"dep": {"from_version": "1.0.0"}},
            "exports": {"exp1": {}},
            "imports": {"imp1": {}},
            "openapi_spec": None,
            "tags": ["env:prod"],
        }
        return re_builder.InstalledManifest(
            uuid=sys_uuid.uuid4(),
            name="core",
            version="1.0.0",
            description="Test",
            project_id=c.ZERO_UUID,
            manifest=manifest,
        )

    def test_extracts_all_fields(self):
        """Should extract all manifest fields from the nested dict."""
        client = self._make_client()
        installed = self._make_installed()

        result = client._make_em_manifest(installed)

        assert result.uuid == installed.uuid
        assert result.name == installed.name
        assert result.version == installed.version
        assert result.description == installed.manifest.get("description", "")
        assert result.project_id == installed.project_id
        assert result.schema_version == 1
        assert result.api_version == "v1"
        assert result.requirements == {"dep": {"from_version": "1.0.0"}}
        assert result.resources == {"res1": {}}
        assert result.exports == {"exp1": {}}
        assert result.imports == {"imp1": {}}
        assert result.tags == ["env:prod"]
        assert result.openapi_spec is None

    def test_defaults_for_missing_fields(self):
        """Should use empty dicts for missing manifest fields."""
        client = self._make_client()
        installed = re_builder.InstalledManifest(
            uuid=sys_uuid.uuid4(),
            name="core",
            version="1.0.0",
            description="Test",
            project_id=c.ZERO_UUID,
            manifest={"name": "core", "version": "1.0.0", "resources": {}},
        )

        result = client._make_em_manifest(installed)

        assert result.requirements == {}
        assert result.resources == {}
        assert result.exports == {}
        assert result.imports == {}
        assert result.tags == []
        assert result.openapi_spec is None


class TestList:
    """Tests for RepoEmBackendClient._list."""

    def _make_client(self):
        storage = mock.MagicMock()
        return driver.RepoEmBackendClient(tf_storage=storage)

    def _make_em_manifest(self, name="core", version="1.0.0", project_id=c.ZERO_UUID):
        em_manifest = mock.MagicMock()
        em_manifest.uuid = sys_uuid.uuid4()
        em_manifest.name = name
        em_manifest.version = version
        em_manifest.description = "Test manifest"
        em_manifest.project_id = project_id
        em_manifest.api_version = "v1"
        em_manifest.schema_version = 1
        em_manifest.openapi_spec = None
        em_manifest.exports = {}
        em_manifest.imports = {}
        em_manifest.requirements = {}
        em_manifest.resources = {}
        return em_manifest

    def _make_em_element(self, em_manifest):
        em_element = mock.MagicMock()
        em_element.uuid = sys_uuid.uuid4()
        em_element.name = em_manifest.name
        em_element.version = em_manifest.version
        em_element.manifest = em_manifest
        return em_element

    def _list(self, client, em_manifests, em_elements):
        session = mock.MagicMock()
        session.execute.return_value.fetchall.return_value = [
            {"uuid": e.uuid, "manifest": e.manifest.uuid}
            for e in em_elements
            if e.manifest is not None
        ]
        with (
            mock.patch.object(
                driver.em_models.Manifest, "objects", new=mock.MagicMock()
            ) as manifest_objects,
            mock.patch.object(
                driver.em_models.Element, "objects", new=mock.MagicMock()
            ) as element_objects,
        ):
            manifest_objects.get_all.return_value = em_manifests
            result = client._list(session, driver.KIND)
            element_objects.get_all.assert_not_called()
            manifest_objects.get_all.assert_called_once_with(session=session)
            session.execute.assert_called_once_with(
                "SELECT uuid, manifest FROM em_elements WHERE manifest IS NOT NULL"
            )
            return result

    def test_unsupported_kind(self):
        """Should reject a kind the driver does not serve."""
        client = self._make_client()

        with pytest.raises(ValueError, match="Unsupported kind some_other_kind"):
            client._list(None, "some_other_kind")

    def test_same_name_and_version_in_several_projects(self):
        """Should return every manifest sharing a name and version."""
        client = self._make_client()
        first = self._make_em_manifest(
            name="dbaas", version="2.4.0", project_id=c.ZERO_UUID
        )
        second = self._make_em_manifest(
            name="dbaas",
            version="2.4.0",
            project_id=sys_uuid.uuid4(),
        )

        result = self._list(client, [first, second], [])

        assert {i.uuid for i in result} == {first.uuid, second.uuid}

    def test_element_matched_by_manifest_link(self):
        """Should attach the element to the manifest it was installed from."""
        client = self._make_client()
        installed = self._make_em_manifest(name="dbaas", version="2.4.0")
        other = self._make_em_manifest(name="dbaas", version="2.4.0")
        em_element = self._make_em_element(installed)

        result = self._list(client, [installed, other], [em_element])

        by_uuid = {i.uuid: i for i in result}
        assert by_uuid[installed.uuid].element == em_element.uuid
        assert by_uuid[other.uuid].element is None

    def test_manifest_without_element(self):
        """Should return manifests that have no installed element."""
        client = self._make_client()
        em_manifest = self._make_em_manifest()

        result = self._list(client, [em_manifest], [])

        assert len(result) == 1
        assert result[0].element is None

    def test_element_without_manifest_skipped(self):
        """Should skip legacy elements that have no manifest link."""
        client = self._make_client()
        em_manifest = self._make_em_manifest()
        legacy = self._make_em_element(em_manifest)
        legacy.manifest = None

        result = self._list(client, [em_manifest], [legacy])

        assert len(result) == 1
        assert result[0].element is None


class TestRepoElementCapabilityDriver:
    """Tests for RepoElementCapabilityDriver."""

    def test_get_capabilities(self, tmp_path):
        """Should return the repo_proxy_installed_element capability."""
        d = driver.RepoElementCapabilityDriver(agent_work_dir=str(tmp_path))
        assert d.get_capabilities() == [driver.KIND]
        assert driver.KIND == "repo_proxy_installed_element"


@pytest.mark.parametrize("description", ["original", "updated"])
def test_update_reused_manifest_uuid_applies_tags_to_runtime(description):
    manifest = driver.em_models.Manifest(
        name="app",
        version="1.0.0",
        description="original",
        tags=["existing"],
        project_id=c.ZERO_UUID,
    )
    element = driver.em_models.Element(
        name="app",
        version="1.0.0",
        manifest=manifest,
        tags=["existing"],
    )
    desired = re_builder.InstalledManifest(
        uuid=manifest.uuid,
        name="app",
        version="1.0.0",
        project_id=c.ZERO_UUID,
        manifest={
            "name": "app",
            "version": "1.0.0",
            "description": description,
            "tags": ["existing", "new"],
        },
    )
    resource = driver.ua_models.Resource.from_value(
        desired.dump_to_simple_view(),
        kind=driver.KIND,
    )
    session = mock.MagicMock()
    client = driver.RepoEmBackendClient(tf_storage=mock.MagicMock(), session=session)
    with (
        mock.patch.object(driver.em_models.Manifest, "objects") as manifests,
        mock.patch.object(driver.em_models.Element, "objects") as elements,
        mock.patch.object(driver.em_models.Manifest, "update") as update,
        mock.patch.object(driver.em_models.Element, "save"),
        mock.patch.object(driver.em_models.element_engine, "load_from_database"),
        mock.patch.object(
            driver.em_models.Manifest,
            "apply_element",
            side_effect=lambda runtime: (manifest, runtime),
        ),
    ):
        manifests.get_one_or_none.return_value = manifest
        elements.get_one_or_none.return_value = element
        result = client.update(resource)
        update.assert_called_once_with(session=session)

    actual = client._make_installed_manifest(manifest, element.uuid)
    assert manifest.uuid == desired.uuid
    assert manifest.tags == element.tags == desired.manifest["tags"]
    assert manifest.description == element.description == description
    assert result.element == element.uuid
    assert actual.version == desired.version
    assert actual.manifest["tags"] == desired.manifest["tags"]
