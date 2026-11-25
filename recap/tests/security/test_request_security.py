from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from recap.authorization.snapshot import SnapshotUnavailable
from recap.commands.errors import CommandValidationError
from recap.exceptions import (
    RecapConflictError,
    RecapInternalError,
    RecapPermissionDeniedError,
    RecapServiceUnavailableError,
    RecapValidationError,
)
from recap.server.errors import AuthorizationDenied


@pytest.fixture(params=["local", "rest"])
def run_reference_security(request, tmp_path):
    import httpx2

    from recap.adapter.http_transport import HTTPTransport
    from recap.adapter.rest import RESTAdapter
    from recap.authentication.models import ProviderIdentity
    from recap.client import RecapClient
    from recap.commands.context import build_local_command_context
    from recap.server.app import create_app
    from recap.tests.conftest import _loopback_transport
    from recap.tests.helpers.authorization import grant, policy

    path = tmp_path / "references.db"
    with RecapClient.from_sqlite(path) as client:
        for namespace in ("inputs", "inputs/second", "inputs/second/consumer"):
            client.create_namespace(namespace)
        with client.namespace("inputs").build_process_template(
            "Analyze", "1"
        ) as template:
            template.add_resource_slot(
                "custom", "process_run", "input", required=False, multiple=True
            )
            template.add_step("Reason").bind_slot("evidence", "input_runs").bind_slot(
                "custom", "custom"
            )
            template.finalize()
        runs = []
        for namespace in ("inputs/second", "inputs"):
            with client.namespace(namespace).build_process_run(
                "Producer", "", "Analyze", "1"
            ) as builder:
                builder.finalize()
            runs.append(builder.process_run)
        scoped = client.namespace("inputs/second/consumer")
        with scoped.build_process_run("Source", "", "Analyze", "1") as builder:
            pass
        source = builder.process_run
        context = build_local_command_context()
        if request.param == "local":
            identity = context.actor.identities[0]

            def execute(command, permissions, key):
                current = replace(
                    context,
                    idempotency_key=key,
                    policy=policy(
                        *(grant(identity, ns, scope) for ns, scope in permissions)
                    ),
                )
                return client.connection_state.backend._execute(command, current)

            yield scoped, runs, source, execute
        else:
            app = create_app(path, api_key="isolated-test-key")
            identity = ProviderIdentity(provider="api-key", subject="single-user")
            with TestClient(app) as api:
                transport = HTTPTransport("isolated-test-key")
                transport._client.close()
                transport._client = httpx2.Client(transport=_loopback_transport(api))
                rest = RESTAdapter("http://recap.test", _transport=transport)

                def execute(command, permissions, key):
                    app.state.namespace_policy = policy(
                        *(grant(identity, ns, scope) for ns, scope in permissions)
                    )
                    try:
                        return rest.execute(
                            command, replace(context, idempotency_key=key)
                        )
                    except RecapPermissionDeniedError as error:
                        assert error.status_code == 403
                        assert error.code == "permission_denied"
                        assert error.message == "Permission denied"
                        assert UUID(error.request_id).version == 4
                        raise

                try:
                    yield scoped, runs, source, execute
                finally:
                    transport._client.close()


@pytest.mark.parametrize("slot", ["input_runs", "custom"])
@pytest.mark.parametrize("operation", ["create", "update", "copy", "update-in-place"])
def test_linking_a_run_requires_process_run_read(
    run_reference_security, slot, operation
):
    from recap.authorization.scopes import Scope
    from recap.commands.models import CopyProcessRun, CreateProcessRun, UpdateProcessRun
    from recap.dsl.drafts import ProcessRunDraft
    from recap.schemas.process import ProcessRunCopyChanges, ProcessRunCopyOptions

    scoped, runs, source, execute = run_reference_security
    assignments = {slot: [r.assigned_resources["this_run"].resource.id for r in runs]}
    if operation == "create":
        command = CreateProcessRun(
            namespace_path=scoped.namespace_path,
            draft=ProcessRunDraft(
                name="Consumer",
                description="",
                template_id=source.template.id,
                assignments=assignments,
            ),
        )
    elif operation == "copy":
        command = CopyProcessRun(
            source_process_run_id=source.id,
            destination_namespace_path=scoped.namespace_path,
            options=ProcessRunCopyOptions(
                changes=ProcessRunCopyChanges(assignments=assignments)
            ),
        )
    else:
        if operation == "update-in-place":
            with scoped.build_process_run(process_run_id=source.id) as builder:
                builder.finalize()
            source = builder.process_run
        command = UpdateProcessRun(
            process_run_id=source.id,
            expected_revision=source.revision,
            assignments=assignments,
            in_place=operation == "update-in-place",
        )
    permissions = [
        ("inputs", Scope.RESOURCE_READ),
        ("inputs", Scope.PROCESS_TEMPLATE_READ),
        (scoped.namespace_path, Scope.PROCESS_RUN_WRITE),
        (scoped.namespace_path, Scope.PROCESS_RUN_READ),
    ]
    key = str(uuid4())
    with pytest.raises(RecapPermissionDeniedError):
        execute(command, permissions, key)
    granted = [*permissions, ("inputs", Scope.PROCESS_RUN_READ)]
    result = execute(command, granted, key)
    assert {a.resource.process_run_id for a in result.assigned_resources[slot]} == {
        r.id for r in runs
    }
    assert result.assigned_resources["this_run"].resource.process_run_id == result.id
    snapshot = result.model_dump(mode="json")
    assert execute(command, granted, key).model_dump(mode="json") == snapshot
    # The first producer remains readable in the descendant namespace; the later
    # ancestor producer loses read while ResourceRead still covers both members.
    revoked = [*permissions, ("inputs/second", Scope.PROCESS_RUN_READ)]
    with pytest.raises(RecapPermissionDeniedError):
        execute(command, revoked, key)
    with pytest.raises(RecapPermissionDeniedError):
        execute(command, permissions, key)


@pytest.mark.parametrize("slot", ["input_runs", "custom"])
@pytest.mark.parametrize("operation", ["add-child", "update-child", "copy-carried"])
def test_child_run_references_recheck_current_read(
    run_reference_security, slot, operation
):
    from recap.authorization.scopes import Scope
    from recap.commands.models import CopyProcessRun, UpdateProcessRun
    from recap.dsl.drafts import ChildStepDraft

    scoped, runs, source, execute = run_reference_security
    resources = [r.assigned_resources["this_run"].resource for r in runs]
    role = "evidence" if slot == "input_runs" else "custom"
    with scoped.build_process_run(process_run_id=source.id) as builder:
        for resource in resources:
            builder.assign_resource(slot, resource)
        builder.save()
        if operation in ("update-child", "copy-carried"):
            child = builder.process_run.steps["Reason"].generate_child(name="selected")
            child.resources[role] = [resources[0]]
            builder.add_child_step(child)
    source = builder.process_run
    parent = source.steps["Reason"]
    if operation == "copy-carried":
        command = CopyProcessRun(
            source_process_run_id=source.id,
            destination_namespace_path=scoped.namespace_path,
        )
    elif operation == "add-child":
        command = UpdateProcessRun(
            process_run_id=source.id,
            expected_revision=source.revision,
            child_steps=(
                ChildStepDraft(
                    id=uuid4(),
                    parent_id=parent.id,
                    template_id=parent.template.id,
                    name="selected",
                    resources={role: [r.id for r in resources]},
                ),
            ),
        )
    else:
        command = UpdateProcessRun(
            process_run_id=source.id,
            expected_revision=source.revision,
            steps={
                str(parent["selected"].id): {
                    "resources": {role: [r.id for r in resources]}
                }
            },
        )
    permissions = [
        ("inputs", Scope.RESOURCE_READ),
        ("inputs", Scope.PROCESS_TEMPLATE_READ),
        (scoped.namespace_path, Scope.PROCESS_RUN_READ),
        (scoped.namespace_path, Scope.PROCESS_RUN_WRITE),
    ]
    key = str(uuid4())
    with pytest.raises(RecapPermissionDeniedError):
        execute(command, permissions, key)
    granted = [*permissions, ("inputs", Scope.PROCESS_RUN_READ)]
    result = execute(command, granted, key)
    expected = {r.id for r in runs} if operation != "copy-carried" else {runs[0].id}
    assert {
        r.process_run_id for r in result.steps["Reason"]["selected"].resources[role]
    } == expected
    snapshot = result.model_dump(mode="json")
    assert execute(command, granted, key).model_dump(mode="json") == snapshot
    with pytest.raises(RecapPermissionDeniedError):
        execute(command, [*permissions, ("inputs/second", Scope.PROCESS_RUN_READ)], key)


def test_mixed_assignment_replay_checks_later_run_member(run_reference_security):
    from recap.authorization.scopes import Scope
    from recap.commands.models import CreateProcessRun
    from recap.dsl.drafts import ProcessRunDraft

    scoped, runs, source, execute = run_reference_security
    with scoped.build_resource_template(
        name="Ordinary", type_names=["process_run"]
    ) as template:
        template.finalize()
    ordinary = scoped.create_resource("Ordinary evidence", "Ordinary")
    permissions = [
        ("inputs", Scope.RESOURCE_READ),
        ("inputs", Scope.PROCESS_TEMPLATE_READ),
        (scoped.namespace_path, Scope.PROCESS_RUN_WRITE),
    ]
    ordinary_command = CreateProcessRun(
        namespace_path=scoped.namespace_path,
        draft=ProcessRunDraft(
            name="Ordinary only",
            description="",
            template_id=source.template.id,
            assignments={"custom": ordinary.id},
        ),
    )
    result = execute(ordinary_command, permissions, str(uuid4()))
    assert result.assigned_resources["custom"][0].resource.process_run_id is None
    command = CreateProcessRun(
        namespace_path=scoped.namespace_path,
        draft=ProcessRunDraft(
            name="Mixed",
            description="",
            template_id=source.template.id,
            assignments={
                "custom": [
                    ordinary.id,
                    runs[-1].assigned_resources["this_run"].resource.id,
                ]
            },
        ),
    )
    key = str(uuid4())
    with pytest.raises(RecapPermissionDeniedError):
        execute(command, permissions, key)
    granted = [*permissions, ("inputs", Scope.PROCESS_RUN_READ)]
    snapshot = execute(command, granted, key).model_dump(mode="json")
    assert execute(command, granted, key).model_dump(mode="json") == snapshot
    with pytest.raises(RecapPermissionDeniedError):
        execute(command, permissions, key)


def test_content_only_replay_rechecks_carried_run_references(run_reference_security):
    from recap.authorization.scopes import Scope
    from recap.commands.models import UpdateProcessRun

    scoped, runs, source, execute = run_reference_security
    with scoped.build_process_run(process_run_id=source.id) as builder:
        for run in runs:
            builder.add_process_run(run)
    source = builder.process_run
    command = UpdateProcessRun(
        process_run_id=source.id, expected_revision=source.revision, description="note"
    )
    permissions = [
        ("inputs", Scope.RESOURCE_READ),
        (scoped.namespace_path, Scope.PROCESS_RUN_WRITE),
        ("inputs", Scope.PROCESS_RUN_READ),
    ]
    key = str(uuid4())
    snapshot = execute(command, permissions, key).model_dump(mode="json")
    assert execute(command, permissions, key).model_dump(mode="json") == snapshot
    with pytest.raises(RecapPermissionDeniedError):
        execute(
            command,
            [
                ("inputs", Scope.RESOURCE_READ),
                (scoped.namespace_path, Scope.PROCESS_RUN_WRITE),
                ("inputs/second", Scope.PROCESS_RUN_READ),
            ],
            key,
        )


def _assert_request_id(response):
    header_id = response.headers["X-Request-ID"]
    parsed = UUID(header_id)
    assert parsed.version == 4
    assert response.json()["error"]["request_id"] == header_id


def test_success_has_server_generated_uuid4_that_cannot_be_spoofed(tmp_path):
    from recap.server.app import create_app

    client = TestClient(create_app(tmp_path / "test.db", api_key="secret"))
    response = client.get(
        "/api/v1/namespaces/children",
        headers={"Authorization": "Apikey secret", "X-Request-ID": "caller-id"},
    )

    assert response.status_code == 200
    request_id = response.headers["X-Request-ID"]
    assert UUID(request_id).version == 4
    assert request_id != "caller-id"


def test_authentication_failure_uses_safe_stable_envelope(tmp_path):
    from recap.server.app import create_app

    secret = "correct-horse-battery-staple"
    client = TestClient(create_app(tmp_path / "test.db", api_key=secret))
    response = client.get(
        "/api/v1/namespaces/children",
        headers={"Authorization": f"Apikey wrong-{secret}", "X-Request-ID": "spoof"},
    )

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Apikey"
    assert response.json()["error"]["code"] == "authentication_required"
    assert secret not in response.text
    _assert_request_id(response)


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (AuthorizationDenied(), 403, "permission_denied"),
        (AuthorizationDenied(conceal=True), 404, "not_found"),
        (SnapshotUnavailable("grant details: top-secret"), 503, "service_unavailable"),
    ],
)
def test_security_failures_map_to_safe_envelopes(tmp_path, error, status_code, code):
    from recap.server.app import create_app

    app = create_app(tmp_path / "test.db")

    @app.get("/failure")
    def failure():
        raise error

    response = TestClient(app).get("/failure")

    assert response.status_code == status_code
    assert response.json()["error"]["code"] == code
    assert "top-secret" not in response.text
    assert "grant" not in response.text.lower()
    _assert_request_id(response)


def test_security_failures_use_public_error_categories():
    assert isinstance(AuthorizationDenied(), RecapPermissionDeniedError)
    assert isinstance(SnapshotUnavailable("unavailable"), RecapServiceUnavailableError)


@pytest.mark.parametrize(
    ("error", "status_code", "code", "message"),
    [
        (
            RecapValidationError("private validation details"),
            422,
            "validation_error",
            "Request validation failed",
        ),
        (RecapConflictError("private conflict details"), 409, "conflict", "Conflict"),
        (
            RecapInternalError("credential=server-secret"),
            500,
            "internal_error",
            "Internal server error",
        ),
    ],
)
def test_public_request_errors_use_safe_status_code_and_message(
    tmp_path, error, status_code, code, message
):
    from recap.server.app import create_app

    app = create_app(tmp_path / "test.db")

    @app.get("/failure")
    def failure():
        raise error

    response = TestClient(app).get("/failure")

    assert response.status_code == status_code
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["message"] == message
    assert str(error) not in response.text
    _assert_request_id(response)


def test_command_validation_error_keeps_safe_public_message(tmp_path):
    from recap.server.app import create_app

    app = create_app(tmp_path / "test.db")

    @app.get("/failure")
    def failure():
        raise CommandValidationError(
            "private validation details", public_message="Invalid command"
        )

    response = TestClient(app).get("/failure")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["message"] == "Invalid command"
    assert "private validation details" not in response.text


def test_validation_failure_is_sanitized_422(tmp_path):
    from recap.server.app import create_app

    app = create_app(tmp_path / "test.db")

    @app.get("/validated")
    def validated(secret_parameter: int):
        return {"value": secret_parameter}

    response = TestClient(app).get(
        "/validated", params={"secret_parameter": "sensitive-value"}
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "secret_parameter" not in response.text
    assert "sensitive-value" not in response.text
    _assert_request_id(response)


def test_http_and_internal_failures_never_expose_details(tmp_path):
    from recap.server.app import create_app

    app = create_app(tmp_path / "test.db")

    @app.get("/missing")
    def missing():
        raise HTTPException(status_code=404, detail="private object identifier")

    @app.get("/internal")
    def internal():
        raise RuntimeError("credential=server-secret")

    with TestClient(app, raise_server_exceptions=False) as client:
        missing_response = client.get("/missing")
        internal_response = client.get("/internal")

    assert missing_response.status_code == 404
    assert missing_response.json()["error"]["code"] == "not_found"
    assert "private object identifier" not in missing_response.text
    _assert_request_id(missing_response)

    assert internal_response.status_code == 500
    assert internal_response.json()["error"]["code"] == "internal_error"
    assert "server-secret" not in internal_response.text
    _assert_request_id(internal_response)
