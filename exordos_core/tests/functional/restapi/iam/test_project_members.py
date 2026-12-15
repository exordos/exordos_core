# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

from bazooka import exceptions as bazooka_exc
from gcl_iam.tests.functional import clients as iam_clients
import pytest
from restalchemy.storage.sql import sessions


def test_project_members_support_field_selection_and_require_current_membership(
    user_api,
    user_api_client,
    auth_user_admin,
    auth_test1_user,
    auth_test2_user,
    monkeypatch,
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
    members = f"{endpoint}iam/projects/{project}/members/"
    other_members = f"{endpoint}iam/projects/{other_project}/members/"
    uuid_fields = {"fields": "uuid"}

    projection_queries = []
    execute = sessions.PgSQLSession.execute

    def trace_query(session, statement, values=None):
        if str(statement).startswith('SELECT DISTINCT binding."user" AS uuid'):
            projection_queries.append(str(statement))
        return execute(session, statement, values)

    with monkeypatch.context() as trace:
        trace.setattr(sessions.PgSQLSession, "execute", trace_query)
        uuid_members = client.get(members, params=uuid_fields).json()
    assert len(projection_queries) == 1
    assert "JOIN" not in projection_queries[0]
    assert uuid_members == [
        {"uuid": user_uuid}
        for user_uuid in sorted([auth_test1_user.uuid, auth_user_admin.uuid])
    ]
    assert {"name": auth_test1_user.username} in client.get(
        members, params={"fields": "name"}
    ).json()
    assert {
        "uuid": auth_test1_user.uuid,
        "name": auth_test1_user.username,
    } in client.get(
        members, params=[("fields", "uuid"), ("fields", "name"), ("fields", "email")]
    ).json()
    profiles = client.get(members).json()
    assert all({"uuid", "name"} <= set(profile) for profile in profiles)
    assert all(
        set(profile) <= {"uuid", "name", "first_name", "last_name"}
        for profile in profiles
    )
    with pytest.raises(bazooka_exc.ForbiddenError):
        global_client.get(members, params=uuid_fields)
    with pytest.raises(bazooka_exc.ForbiddenError):
        client.get(other_members, params=uuid_fields)

    peer_bindings = [
        admin.create_role_binding(
            role_uuid=role_uuid, user_uuid=auth_test2_user.uuid, project_id=project
        )["uuid"]
        for role_uuid in (role, second_role)
    ]
    peer = {"uuid": auth_test2_user.uuid}
    assert client.get(members, params=uuid_fields).json().count(peer) == 1
    admin.delete_role_binding(peer_bindings[0])
    assert peer in client.get(members, params=uuid_fields).json()
    admin.delete_role_binding(peer_bindings[1])
    assert peer not in client.get(members, params=uuid_fields).json()
    admin.delete_role_binding(actor_binding)
    with pytest.raises(bazooka_exc.ForbiddenError):
        client.get(members, params=uuid_fields)
