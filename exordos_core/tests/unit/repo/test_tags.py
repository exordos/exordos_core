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
import uuid

import pytest
from restalchemy.common import exceptions as ra_exc
from restalchemy.storage.sql import orm

from exordos_core.elements.dm import models as em
from exordos_core.repo.agents.universal.drivers import repo_element as driver
from exordos_core.repo.builders import element as builder
from exordos_core.repo.dm import models


def make_repository(**kwargs):
    return models.Repository.restore_from_simple_view(
        name="repo",
        project_id=str(uuid.uuid4()),
        driver_spec={"kind": "nginx", "url": "https://repo.example/"},
        **kwargs,
    )


@pytest.mark.parametrize("tags", [[], ["env:prod", "platform"]])
def test_repository_and_repo_element_tags_round_trip(tags):
    repository = make_repository(tags=tags)
    element = models.RepoElement(
        name="app",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
        tags=tags,
    )
    element.published_at = element.created_at
    for instance in (repository, element):
        data = instance.dump_to_simple_view()
        if isinstance(instance, models.RepoElement):
            data["repository"] = repository
        restored = type(instance).restore_from_simple_view(**data)
        assert restored.tags == tags
        assert data["tags"] == tags
        restored.tags = ["updated"]
        assert restored.dump_to_simple_view()["tags"] == ["updated"]


def test_repository_tags_default_to_empty():
    assert make_repository().tags == []


@pytest.mark.parametrize("tags", [[], ["env:prod", "platform"]])
@pytest.mark.parametrize("operation", ["install", "upgrade"])
def test_manifest_tags_survive_repository_installation(monkeypatch, tags, operation):
    repository = make_repository()
    repo_element = models.RepoElement(
        name="app",
        version="2.0.0",
        repository=repository,
        project_id=repository.project_id,
        manifest={"name": "app", "version": "2.0.0", "tags": tags},
    )
    installed = builder.InstalledManifest.from_repo_element(repo_element)
    client = driver.RepoEmBackendClient(tf_storage=mock.MagicMock())
    manifest = client._make_em_manifest(installed)
    old_element = em.Element(name="app", version="1.0.0", tags=["old"])
    monkeypatch.setattr(
        orm.ObjectCollection,
        "get_one_or_none",
        lambda *args, **kwargs: old_element if operation == "upgrade" else None,
    )
    monkeypatch.setattr(em.element_engine, "load_from_database", lambda: None)
    monkeypatch.setattr(em.element_engine, "add_element", lambda element: None)
    monkeypatch.setattr(em.Element, "save", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        em.Manifest, "apply_element", lambda self, element: (self, element)
    )

    _, element = getattr(manifest, operation)()

    assert manifest.tags == tags
    assert element.tags == tags
    actual = client._make_installed_manifest(manifest, element.uuid)
    assert actual.manifest.get("tags", []) == tags


@pytest.mark.parametrize("operation", ["install", "upgrade"])
def test_action_add_tags_reaches_runtime_element(operation):
    repository = make_repository()
    target = models.RepoElement(
        name="app",
        version="2.0.0",
        repository=repository,
        project_id=repository.project_id,
        manifest={"name": "app", "version": "2.0.0", "tags": ["manifest", "shared"]},
    )
    current = models.RepoElement(
        name="app",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
        element=uuid.uuid4(),
        installation_state=models.RepoElementInstallationState.INSTALLED.value,
    )
    runtime = em.Element(name="app", version="1.0.0", tags=["operator", "shared"])
    with (
        mock.patch.object(models.RepoElement, "objects") as repo_objects,
        mock.patch.object(em.Element, "objects") as em_objects,
        mock.patch.object(models, "collect_dependencies"),
        mock.patch.object(models.RepoElement, "update"),
    ):
        repo_objects.get_all.return_value = []
        repo_objects.get_one.return_value = target
        em_objects.get_one.return_value = runtime
        if operation == "install":
            target.install(add_tags=["new", "shared", "new"])
            em_objects.get_one.assert_not_called()
        else:
            current.upgrade(str(target.uuid), add_tags=["new", "shared", "new"])
            assert target.element == current.element
            assert current.installation_state == "UNINSTALLED"

    expected = ["manifest", "shared"]
    if operation == "upgrade":
        expected.append("operator")
    expected.append("new")
    installed = builder.InstalledManifest.from_repo_element(target)
    client = driver.RepoEmBackendClient(tf_storage=mock.MagicMock())
    manifest = client._make_em_manifest(installed)
    with (
        mock.patch.object(em.Element, "objects") as objects,
        mock.patch.object(em.element_engine, "load_from_database"),
        mock.patch.object(em.element_engine, "add_element"),
        mock.patch.object(em.Element, "save"),
        mock.patch.object(
            em.Manifest, "apply_element", side_effect=lambda e: (manifest, e)
        ),
    ):
        objects.get_one_or_none.return_value = (
            runtime if operation == "upgrade" else None
        )
        _, element = getattr(manifest, operation)()
    assert element.tags == expected
    assert target.manifest["tags"] == expected


@pytest.mark.parametrize("tags", ["invalid", "", [1], {}, {"tag": "value"}])
def test_install_rejects_invalid_add_tags_before_saving(tags):
    repository = make_repository()
    element = models.RepoElement(
        name="app",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
    )
    with (
        mock.patch.object(models.RepoElement, "objects") as objects,
        mock.patch.object(models.RepoElement, "update") as update,
    ):
        objects.get_all.return_value = []
        with pytest.raises(ra_exc.TypeError):
            element.install(add_tags=tags)
        update.assert_not_called()
        assert element.installation_state == "UNINSTALLED"
        assert element.manifest == {}


@pytest.mark.parametrize("add_tags", [None, ["env:private", "manifest"]])
def test_install_remembers_tags_in_repo_element(add_tags):
    repository = make_repository()
    element = models.RepoElement(
        name="privatebin",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
        manifest={"name": "privatebin", "version": "1.0.0", "tags": ["manifest"]},
    )
    saved_tags = []
    with (
        mock.patch.object(models.RepoElement, "objects") as objects,
        mock.patch.object(
            models.RepoElement,
            "update",
            side_effect=lambda: saved_tags.append(list(element.tags)),
        ),
    ):
        objects.get_all.return_value = []
        element.install(add_tags=add_tags)
    expected = ["manifest", "env:private"] if add_tags else ["manifest"]
    assert element.tags == expected
    assert saved_tags == [expected]


@pytest.mark.parametrize("legacy_install", [False, True])
def test_ui_upgrades_keep_installation_tags_without_add_tags(legacy_install):
    repository = make_repository()
    current = models.RepoElement(
        name="privatebin",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
        manifest={"name": "privatebin", "version": "1.0.0", "tags": ["manifest"]},
    )
    saved_tags = []
    with (
        mock.patch.object(models.RepoElement, "objects") as objects,
        mock.patch.object(
            models.RepoElement,
            "update",
            autospec=True,
            side_effect=lambda e: saved_tags.append((e.uuid, list(e.tags))),
        ),
        mock.patch.object(models, "collect_dependencies"),
        mock.patch.object(em.Element, "objects") as runtime_objects,
    ):
        objects.get_all.return_value = []
        current.install(add_tags=["env:private", "manifest"])
        if legacy_install:
            current.tags = []
        current.element = uuid.uuid4()
        for version in ("2.0.0", "3.0.0"):
            target = models.RepoElement(
                name="privatebin",
                version=version,
                repository=repository,
                project_id=repository.project_id,
                manifest={
                    "name": "privatebin",
                    "version": version,
                    "tags": ["upstream"],
                },
            )
            objects.get_one.return_value = target
            result = current.upgrade(str(target.uuid))
            assert result is target
            assert target.tags == ["upstream", "manifest", "env:private"]
            assert (target.uuid, target.tags) in saved_tags
            installed = builder.InstalledManifest.from_repo_element(target)
            client = driver.RepoEmBackendClient(tf_storage=mock.MagicMock())
            manifest = client._make_em_manifest(installed)
            runtime = em.Element(name="privatebin", version=current.version)
            with (
                mock.patch.object(em.Element, "objects") as elements,
                mock.patch.object(em.element_engine, "load_from_database"),
                mock.patch.object(em.Element, "save"),
                mock.patch.object(
                    em.Manifest,
                    "apply_element",
                    side_effect=lambda e, manifest=manifest: (manifest, e),
                ),
            ):
                elements.get_one_or_none.return_value = runtime
                _, runtime = manifest.upgrade()
            assert runtime.tags == target.tags
            assert runtime.version == version
            current = target
        runtime_objects.get_one.assert_not_called()


def test_lazy_install_remembers_downloaded_and_requested_tags():
    repository = make_repository()
    element = models.RepoElement(
        name="privatebin",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
        tags=["catalog"],
    )
    manifest = {"name": "privatebin", "version": "1.0.0", "tags": ["manifest"]}
    with (
        mock.patch.object(models.RepoElement, "objects") as objects,
        mock.patch.object(models.RepoElement, "update"),
        mock.patch.object(
            models.Repository,
            "actualize_element",
            side_effect=lambda e: setattr(e, "manifest", manifest),
        ) as actualize,
    ):
        objects.get_all.return_value = []
        element.install(add_tags=["env:private"])
    actualize.assert_called_once_with(element)
    assert element.tags == ["manifest", "catalog", "env:private"]
    assert element.manifest["tags"] == element.tags


@pytest.mark.parametrize("operation", ["install", "edit"])
def test_authorize_network_before_queueing(operation):
    from restalchemy.common import contexts

    repository = make_repository()
    manifest = {
        "name": "privatebin",
        "version": "1.0.0",
        "resources": {"$core.network.networks": {"net": {"access": "public"}}},
    }
    element = models.RepoElement(
        name="privatebin",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
        manifest=manifest,
    )
    with (
        mock.patch.object(models.RepoElement, "objects") as objects,
        mock.patch.object(models.RepoElement, "update") as save,
        mock.patch.object(contexts, "get_context") as context,
    ):
        objects.get_all.return_value = []
        context.return_value.iam_context.enforcer.enforce.side_effect = PermissionError
        with pytest.raises(PermissionError):
            if operation == "install":
                element.install()
            else:
                element.edit(manifest)
        save.assert_not_called()


def test_install_authorizes_uninstalled_dependencies():
    from restalchemy.common import contexts

    repository = make_repository()
    element = models.RepoElement(
        name="app",
        version="1.0.0",
        repository=repository,
        project_id=repository.project_id,
        manifest={"requirements": {"dep": {"version": "1.0.0"}}},
    )
    dep = mock.Mock(
        installation_state="UNINSTALLED",
        manifest={
            "resources": {"$core.network.networks": {"net": {"access": "public"}}}
        },
    )
    with (
        mock.patch.object(models.RepoElement, "objects") as objects,
        mock.patch.object(models, "collect_dependencies", return_value=[dep, element]),
        mock.patch.object(models.RepoElement, "update") as save,
        mock.patch.object(contexts, "get_context") as context,
    ):
        objects.get_all.return_value = []
        context.return_value.iam_context.enforcer.enforce.side_effect = PermissionError
        with pytest.raises(PermissionError):
            element.install()
        save.assert_not_called()
