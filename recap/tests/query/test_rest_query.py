from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from recap.adapter.transport import QueryRequest
from recap.authentication.models import ProviderIdentity
from recap.authorization.policy import SnapshotNamespacePolicy
from recap.authorization.scopes import Scope
from recap.authorization.snapshot import (
    AuthorizationSnapshot,
    GrantProvenance,
    SnapshotMetadata,
)
from recap.dsl.query import QuerySpec
from recap.exceptions import RecapProtocolError, RecapValidationError
from recap.schemas.namespace import NamespaceRef
from recap.schemas.resource import ResourceRef, ResourceSchema
from recap.server.query_service import QueryService


@pytest.mark.parametrize("route", ["/api/v1/query", "/api/v1/query/count"])
@pytest.mark.parametrize(
    "path", ["assignments__resource_id", "assignments__resource__process_run_id", "id"]
)
def test_rest_uuid_filter_invalid_value_is_safe_validation_error(
    api_client, auth_header, route, path
):
    response = api_client.post(
        route,
        headers=auth_header,
        json={
            "entity": "process_run",
            "namespace_path": "",
            "spec": {"filters": {path: "not-a-uuid"}},
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "not-a-uuid" not in response.text


def test_assignment_query_deduplicates_only_authorized_roots(tmp_path, auth_header):
    from fastapi.testclient import TestClient

    from recap.client import RecapClient
    from recap.server.app import create_app
    from recap.tests.helpers.authorization import grant, policy

    path = tmp_path / "authorized-assignment-query.db"
    with RecapClient.from_sqlite(path) as client:
        client.create_namespace("inputs")
        client.create_namespace("inputs/consumer")
        with client.namespace("inputs").build_process_template(
            "Analyze", "1"
        ) as template:
            template.add_resource_slot(
                "custom", "process_run", "input", required=False, multiple=True
            )
            template.finalize()
        with client.namespace("inputs").build_process_run(
            "Producer", "", "Analyze", "1"
        ) as builder:
            builder.finalize()
        producer = builder.process_run
        for namespace in ("inputs", "inputs/consumer"):
            with client.namespace(namespace).build_process_run(
                "Consumer", "", "Analyze", "1"
            ) as builder:
                for slot in ("input_runs", "custom"):
                    builder.assign_resource(
                        slot, producer.assigned_resources["this_run"].resource
                    )
                builder.finalize()
        visible = builder.process_run
    app = create_app(path, api_key="secret")
    identity = ProviderIdentity(provider="api-key", subject="single-user")
    app.state.namespace_policy = policy(
        grant(identity, "inputs", Scope.NAMESPACE_READ),
        grant(identity, "inputs", Scope.RESOURCE_READ),
        grant(identity, "inputs/consumer", Scope.PROCESS_RUN_READ),
    )
    body = {
        "entity": "process_run",
        "namespace_path": "inputs/consumer",
        "spec": {
            "filters": {"assignments__resource__process_run_id": str(producer.id)},
            "limit": 1,
            "offset": 0,
        },
    }
    with TestClient(app) as api:
        result = api.post("/api/v1/query", headers=auth_header, json=body)
        assert result.status_code == 200
        assert [root["id"] for root in result.json()["roots"]] == [str(visible.id)]
        count = api.post("/api/v1/query/count", headers=auth_header, json=body)
        assert count.status_code == 200
        assert count.json() == 1
        body["spec"]["offset"] = 1
        assert (
            api.post("/api/v1/query", headers=auth_header, json=body).json()["roots"]
            == []
        )
        assert (
            api.post("/api/v1/query/count", headers=auth_header, json=body).json() == 1
        )
        body["spec"]["filters"]["name"] = "missing"
        assert (
            api.post("/api/v1/query/count", headers=auth_header, json=body).json() == 0
        )


def test_rest_query_returns_transport_result(
    integration_database_path, query_resource_tree_path, auth_header
):
    from fastapi.testclient import TestClient

    from recap.server.app import create_app

    with TestClient(create_app(integration_database_path, api_key="secret")) as client:
        response = client.post(
            "/api/v1/query",
            headers=auth_header,
            json={
                "entity": "resource",
                "namespace_path": query_resource_tree_path,
                "spec": {"filters": {}, "limit": 1},
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["entity"] == "resource"
    assert len(body["roots"]) == 1
    assert "items" not in body
    assert body["entities"]
    assert all("fields" in record for record in body["entities"])


def test_rest_namespace_query_returns_namespace_identity(
    integration_database_path, query_namespace_path, auth_header
):
    from fastapi.testclient import TestClient

    from recap.server.app import create_app

    with TestClient(create_app(integration_database_path, api_key="secret")) as client:
        response = client.post(
            "/api/v1/query",
            headers=auth_header,
            json={
                "entity": "namespace",
                "namespace_path": query_namespace_path,
                "spec": {"filters": {}, "include_mutable": True},
            },
        )

    assert response.status_code == 200
    body = response.json()
    root = body["roots"][0]
    item = next(record for record in body["entities"] if record["id"] == root["id"])
    assert (
        NamespaceRef.model_validate(
            {"id": root["id"], "path": item["fields"]["path"]}
        ).path
        == query_namespace_path
    )


def test_rest_count_permissions_and_namespace_context(
    integration_database_path, query_namespace_path, auth_header
):
    from fastapi.testclient import TestClient

    from recap.server.app import create_app

    with TestClient(create_app(integration_database_path, api_key="secret")) as client:
        count = client.post(
            "/api/v1/query/count",
            headers=auth_header,
            json={
                "entity": "namespace",
                "namespace_path": query_namespace_path,
                "spec": {"filters": {}, "include_mutable": True},
            },
        )
        permissions = client.get(
            "/api/v1/permissions",
            headers=auth_header,
            params={"namespace_path": query_namespace_path},
        )
        context = client.get(
            f"/api/v1/namespaces/context/{query_namespace_path}",
            headers=auth_header,
        )

    assert count.status_code == 200
    assert count.json() == 1
    assert permissions.status_code == 200
    assert permissions.json()["snapshot_generation"] is None
    assert permissions.json()["effective_scopes"]
    assert context.status_code == 200
    assert context.json()["id"]
    assert context.json()["revision"] == 1
    assert context.headers["ETag"] == '"1"'


@pytest.mark.parametrize(
    "request_call",
    [
        lambda client, headers: client.post(
            "/api/v1/query",
            headers=headers,
            json={
                "entity": "namespace",
                "namespace_path": "beamline//amx",
                "spec": {},
            },
        ),
        lambda client, headers: client.post(
            "/api/v1/query/count",
            headers=headers,
            json={
                "entity": "namespace",
                "namespace_path": "beamline//amx",
                "spec": {},
            },
        ),
        lambda client, headers: client.get(
            "/api/v1/permissions",
            headers=headers,
            params={"namespace_path": "beamline//amx"},
        ),
        lambda client, headers: client.get(
            "/api/v1/namespaces/context/beamline//amx",
            headers=headers,
        ),
    ],
    ids=("query", "count", "permissions", "context"),
)
def test_rest_namespace_routes_reject_noncanonical_paths(
    api_client, auth_header, request_call
):
    response = request_call(api_client, auth_header)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["message"] == "Request validation failed"


def test_rest_namespace_context_conceals_undiscoverable_namespace(
    api_client, auth_header, idempotency_headers
):
    created = api_client.put(
        "/api/v1/namespaces/private",
        headers=idempotency_headers("private-1"),
        json={"metadata": {}},
    )
    assert created.status_code == 201

    identity = ProviderIdentity(provider="api-key", subject="single-user")
    api_client.app.state.namespace_policy = SnapshotNamespacePolicy(
        AuthorizationSnapshot(
            metadata=SnapshotMetadata(format_version=1, source_revision="test"),
            grants=frozenset(
                {
                    GrantProvenance(
                        identity=identity,
                        namespace_path="public",
                        scope=Scope.NAMESPACE_READ,
                        group="scientists",
                        role="member",
                    )
                }
            ),
        )
    )

    response = api_client.get(
        "/api/v1/namespaces/context/private",
        headers={**auth_header, "X-Request-ID": "caller-id"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert response.headers["X-Request-ID"] != "caller-id"
    assert response.headers["X-Request-ID"] == response.json()["error"]["request_id"]
    assert "private" not in response.text


def test_rest_query_rejects_unknown_entity_and_invalid_spec(api_client, auth_header):
    for payload in (
        {
            "entity": "unknown",
            "namespace_path": "test",
            "spec": {},
        },
        {
            "entity": "namespace",
            "namespace_path": "test",
            "spec": {"unknown": True},
        },
    ):
        response = api_client.post("/api/v1/query", headers=auth_header, json=payload)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize(
    "spec",
    [
        {"filters": {"missing": "value"}},
        {"filters": {"template__missing": "value"}},
        {"predicates": [{"field": "missing", "op": "eq", "value": "value"}]},
        {"predicates": [{"field": "template.missing", "op": "eq", "value": "value"}]},
        {"orderings": [{"field": "missing", "direction": "asc"}]},
        {"orderings": [{"field": "template.missing", "direction": "desc"}]},
    ],
)
def test_rest_query_rejects_malformed_query_paths(
    api_client, auth_header, create_namespace, spec
):
    create_namespace("test")
    response = api_client.post(
        "/api/v1/query",
        headers=auth_header,
        json={
            "entity": "resource",
            "namespace_path": "test",
            "spec": spec,
        },
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_rest_query_requires_authentication(api_client):
    response = api_client.post(
        "/api/v1/query",
        json={
            "entity": "namespace",
            "namespace_path": "test",
            "spec": {},
        },
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_required"
    assert response.headers["X-Request-ID"] == response.json()["error"]["request_id"]


@pytest.mark.parametrize(
    "request_call",
    [
        lambda client: client.post(
            "/api/v1/query/count",
            json={
                "entity": "namespace",
                "namespace_path": "test",
                "spec": {},
            },
        ),
        lambda client: client.get(
            "/api/v1/permissions", params={"namespace_path": "test"}
        ),
        lambda client: client.get("/api/v1/namespaces/context/test"),
    ],
    ids=("count", "permissions", "namespace-context"),
)
def test_rest_security_routes_require_authentication_and_request_id(
    request_call, api_client
):
    response = request_call(api_client)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_required"
    assert response.headers["X-Request-ID"] == response.json()["error"]["request_id"]


@pytest.mark.parametrize(
    "request_call",
    [
        lambda client, headers: client.post(
            "/api/v1/query/count",
            headers=headers,
            json={
                "entity": "namespace",
                "namespace_path": "missing",
                "spec": {},
            },
        ),
        lambda client, headers: client.get(
            "/api/v1/permissions",
            headers=headers,
            params={"namespace_path": "missing"},
        ),
        lambda client, headers: client.get(
            "/api/v1/namespaces/context/missing", headers=headers
        ),
    ],
    ids=("count", "permissions", "namespace-context"),
)
def test_rest_security_routes_replace_caller_request_id(
    request_call, api_client, auth_header
):
    response = request_call(api_client, {**auth_header, "X-Request-ID": "caller-id"})

    assert response.headers["X-Request-ID"] != "caller-id"
    if response.status_code != 200:
        assert (
            response.headers["X-Request-ID"] == response.json()["error"]["request_id"]
        )


def test_rest_query_request_id_is_server_generated(api_client, auth_header):
    response = api_client.post(
        "/api/v1/query",
        headers={**auth_header, "X-Request-ID": "caller-id"},
        json={
            "entity": "namespace",
            "namespace_path": "test",
            "spec": {},
        },
    )

    assert response.status_code == 404
    assert response.headers["X-Request-ID"] != "caller-id"
    assert response.headers["X-Request-ID"] == response.json()["error"]["request_id"]


def test_canonical_alias_query_uses_stable_entity():
    request = QueryRequest.from_query(
        ResourceRef, QuerySpec(), namespace_path="beamline/amx"
    )

    assert request.model_dump(mode="json") == {
        "entity": "resource",
        "namespace_path": "beamline/amx",
        "spec": request.spec,
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"entity": "unknown", "namespace_path": "x", "spec": {}},
        {
            "entity": "resource",
            "unexpected": "value",
            "namespace_path": "x",
            "spec": {},
        },
    ],
)
def test_query_request_rejects_unknown_wire_keys(payload):
    with pytest.raises(ValidationError):
        QueryRequest.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"filters": {}, "unknown": True},
        {"predicates": [{"field": "name", "op": "eq", "value": "x", "unknown": True}]},
        {"orderings": [{"field": "name", "direction": "asc", "unknown": True}]},
    ],
)
def test_query_spec_rejects_unknown_wire_keys(payload):
    with pytest.raises(ValidationError):
        QuerySpec.model_validate(payload)


def test_query_service_validates_and_executes_authorized_query():
    from unittest.mock import Mock

    backend = Mock()
    from recap.adapter.entity_records import EntityBatch

    backend.query_batch_authorized.return_value = EntityBatch(
        roots=[], entities=[], adjacency=[]
    )
    policy = Mock()
    actor = object()
    request = QueryRequest(
        entity="resource",
        namespace_path="beamline/amx",
        spec={"filters": {"id": str(uuid4())}, "include_mutable": True},
    )

    QueryService(backend).query(request, actor=actor, policy=policy)

    backend.query_batch_authorized.assert_called_once()
    assert backend.query_batch_authorized.call_args.args[0] is ResourceSchema


def test_query_service_rejects_invalid_spec():
    from unittest.mock import Mock

    request = QueryRequest(
        entity="resource",
        namespace_path="beamline",
        spec={"unknown": True},
    )

    with pytest.raises(RecapValidationError):
        QueryService(Mock()).query(request, actor=object(), policy=Mock())


def test_query_service_rejects_backend_query_validation_before_execution():
    from unittest.mock import Mock

    backend = Mock()
    backend.validate_query.side_effect = ValueError("invalid field path")
    request = QueryRequest(
        entity="resource",
        namespace_path="beamline",
        spec={},
    )

    with pytest.raises(RecapValidationError):
        QueryService(backend).query(request, actor=object(), policy=Mock())

    backend.query.assert_not_called()
    backend.query_authorized.assert_not_called()


def test_query_service_rejects_empty_body_and_non_integer_count():
    from recap.server.query_service import QueryService

    service = QueryService(SimpleNamespace())
    with pytest.raises(RecapProtocolError):
        service.parse_result(None)
    with pytest.raises(RecapProtocolError):
        service.parse_count(True)
