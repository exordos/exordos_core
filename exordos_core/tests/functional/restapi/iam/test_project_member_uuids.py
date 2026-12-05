# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

from bazooka import exceptions as bazooka_exc
from gcl_iam.tests.functional import clients as iam_clients
import pytest


def test_project_roster_requires_current_membership_and_deduplicates_bindings(
    user_api, user_api_client, auth_user_admin, auth_test1_user, auth_test2_user
):
    admin = user_api_client(auth_user_admin)
    organization = admin.create_organization(name="Roster test organization")
    project = admin.create_project(
        organization_uuid=organization["uuid"], name="Roster test project"
    )["uuid"]
    other_project = admin.create_project(
        organization_uuid=organization["uuid"], name="Other roster test project"
    )["uuid"]
    role = admin.create_role(name="roster-test-member")["uuid"]
    second_role = admin.create_role(name="roster-test-second-role")["uuid"]
    actor_binding = admin.create_role_binding(
        role_uuid=role, user_uuid=auth_test1_user.uuid, project_id=project
    )["uuid"]
    admin.create_role_binding(
        role_uuid=role, user_uuid=auth_test2_user.uuid, project_id=other_project
    )

    project_auth = iam_clients.GenesisCoreAuth(
        username=auth_test1_user.username,
        password=auth_test1_user.password,
        client_uuid=auth_test1_user.client_uuid,
        client_id=auth_test1_user.client_id,
        client_secret=auth_test1_user.client_secret,
        project_id=project,
    )
    endpoint = f"{user_api.get_endpoint()}v1/"
    client = iam_clients.GenesisCoreTestRESTClient(endpoint, project_auth)
    global_client = iam_clients.GenesisCoreTestRESTClient(endpoint, auth_test1_user)
    roster = f"{endpoint}iam/projects/{project}/actions/get_member_uuids"
    other_roster = f"{endpoint}iam/projects/{other_project}/actions/get_member_uuids"

    assert set(client.get(roster).json()["user_uuids"]) == {
        auth_test1_user.uuid, auth_user_admin.uuid
    }
    with pytest.raises(bazooka_exc.ForbiddenError):
        global_client.get(roster)
    with pytest.raises(bazooka_exc.ForbiddenError):
        client.get(other_roster)

    peer_bindings = [
        admin.create_role_binding(
            role_uuid=role_uuid, user_uuid=auth_test2_user.uuid, project_id=project
        )["uuid"]
        for role_uuid in (role, second_role)
    ]
    assert client.get(roster).json()["user_uuids"].count(auth_test2_user.uuid) == 1
    admin.delete_role_binding(peer_bindings[0])
    assert auth_test2_user.uuid in client.get(roster).json()["user_uuids"]
    admin.delete_role_binding(peer_bindings[1])
    assert auth_test2_user.uuid not in client.get(roster).json()["user_uuids"]
    admin.delete_role_binding(actor_binding)
    with pytest.raises(bazooka_exc.ForbiddenError):
        client.get(roster)
