"""Remote command writes and REST read parity."""

import json
from contextlib import ExitStack
from unittest.mock import patch
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from recap.adapter.http_transport import HTTPTransport
from recap.adapter.rest import RESTAdapter
from recap.client import RecapClient
from recap.client.backend import ClientBackend
from recap.commands.context import build_local_command_context
from recap.commands.errors import CommandValidationError
from recap.commands.models import (
    CopyProcessRun,
    CopyResource,
    CreateProcessRun,
    CreateProcessTemplate,
    CreateResource,
    SetLifecycleStatus,
    UpdateProcessRun,
    UpdateProcessTemplate,
    UpdateResource,
)
from recap.dsl.drafts import (
    ChildStepDraft,
    ProcessRunDraft,
    ProcessTemplateDraft,
    ResourceSlotDraft,
    StepTemplateDraft,
)
from recap.dsl.query import QuerySpec
from recap.exceptions import (
    RecapAuthenticationError,
    RecapConflictError,
    RecapInternalError,
    RecapNotFoundError,
    RecapValidationError,
)
from recap.lifecycle import LifecycleStatus
from recap.run_resource import PROCESS_RUN_RESOURCE_TEMPLATE_ID
from recap.schemas.namespace import NamespaceContext
from recap.schemas.process import (
    ProcessRunCopyChanges,
    ProcessRunCopyOptions,
    ProcessRunSchema,
    ProcessTemplateSchema,
)
from recap.schemas.resource import (
    ResourceChildDraft,
    ResourceCopyOptions,
    ResourceSchema,
    ResourceTemplateSchema,
)
from recap.server.app import create_app
from recap.tests.conftest import _loopback_transport
from recap.tests.helpers.entity_fixtures import (
    record_loaded_plate,
    setup_plate_workflow,
)
from recap.utils.general import Direction
from recap.utils.migrations import apply_migrations


def seed_command_namespace(client):
    client.create_namespace("beamline")
    client.create_namespace("beamline/amx")
    scoped = client.namespace("beamline/amx")
    return scoped


def _seed_empty_run(scoped, name="Run 1"):
    with scoped.build_process_template("Analyze", "1.0", on_existing="silent"):
        pass
    with scoped.build_process_run(name, "", "Analyze", "1.0") as builder:
        pass
    return builder.process_run


def test_runs_can_take_runs_as_inputs(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Analyze", "1.0") as template:
        template.add_step("Reason").bind_slot("evidence", "input_runs")
        template.add_step("Review").bind_slot("evidence", "input_runs")
        template.finalize()
    inputs = []
    for name in ("First", "Second"):
        with scoped.build_process_run(name, "", "Analyze", "1.0") as builder:
            builder.finalize()
        inputs.append(builder.process_run)
    first, second = inputs
    with scoped.build_process_run("Session", "", "Analyze", "1.0") as builder:
        assert builder.process_run.input_run_ids == []
        assert builder.add_process_run(first) is builder
        builder.add_process_run(second.id)
        before = builder.changes()
        builder.add_process_run(first.id)
        assert builder.changes() == before
        builder.save()
        child = builder.process_run.steps["Reason"].generate_child(name="uses first")
        child.resources["evidence"] = [builder.run_resource(first)]
        builder.add_child_step(child)
        builder.finalize()
    saved = builder.process_run
    assert set(saved.input_run_ids) == {first.id, second.id}
    assert saved.input_run_ids == [
        a.resource.process_run_id for a in saved.assigned_resources["input_runs"]
    ]
    assert [
        r.process_run_id
        for r in saved.steps["Reason"]["uses first"].resources["evidence"]
    ] == [first.id]
    base = scoped.query_maker().process_runs().include(["resources", "steps"])
    assert base.count() == 3
    for source in (first, first.id):
        query = base.with_input_run(source)
        assert query.count() == 1
        assert [run.id for run in query.all()] == [saved.id]
        assert query.filter(name="Session").count() == 1
        assert query.filter(name="First").count() == 0
    assert base.count() == 3


def test_a_run_cannot_be_its_own_input(command_client):
    scoped = seed_command_namespace(command_client)
    run = _seed_empty_run(scoped)
    with scoped.build_process_run(process_run_id=run.id) as builder:
        before = builder.changes()
        for own in (builder.process_run, run.id):
            with pytest.raises(ValueError) as error:
                builder.add_process_run(own)
            assert str(error.value) == "A process run cannot be its own input"
            assert builder.changes() == before


def test_input_run_query_excludes_source_and_duplicate_assignments(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Analyze", "1.0") as template:
        template.add_resource_slot(
            "custom", "process_run", "input", required=False, multiple=True
        )
    first = _seed_empty_run(scoped, "First")
    with scoped.build_process_run(process_run_id=first.id) as builder:
        builder.finalize()
    first = builder.process_run
    with scoped.build_process_run("Consumer", "", "Analyze", "1.0") as builder:
        builder.assign_resource(
            "input_runs", first.assigned_resources["this_run"].resource
        )
        builder.assign_resource("custom", first.assigned_resources["this_run"].resource)
        builder.finalize()
    query = scoped.query_maker().process_runs().with_input_run(first)
    assert [r.id for r in query.all()] == [builder.process_run.id]
    assert query.count() == 1


@pytest.mark.parametrize("status", ["MUTABLE", "ACTIVE"])
@pytest.mark.parametrize("source_path", ["beamline", "beamline/amx", "beamline/fmx"])
@pytest.mark.parametrize("as_model", [False, True])
def test_add_process_run_requires_a_visible_run(
    command_client, status, source_path, as_model
):
    scoped = seed_command_namespace(command_client)
    command_client.create_namespace("beamline/fmx")
    common = command_client.namespace("beamline")
    with common.build_process_template("Analyze", "1.0") as template:
        template.finalize()
    source = command_client.namespace(source_path)
    with source.build_process_run("Producer", "", "Analyze", "1.0") as builder:
        if status == "ACTIVE":
            builder.finalize()
    run = builder.process_run
    visible = source_path == "beamline/amx" or (
        source_path == "beamline" and status == "ACTIVE"
    )
    with scoped.build_process_run("Consumer", "", "Analyze", "1.0") as builder:
        argument = run if as_model else run.id
        if visible:
            builder.add_process_run(argument)
            assert builder.run_resource(argument).process_run_id == run.id
        else:
            with pytest.raises(RecapNotFoundError) as error:
                builder.add_process_run(argument)
            assert (
                str(error.value)
                == f"Process run {run.id} is not visible from namespace 'beamline/amx'"
            )
            assert builder.process_run.input_run_ids == []


@pytest.mark.parametrize("slot", ["input_runs", "custom"])
def test_direct_command_rejects_own_input(command_client, slot):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Analyze", "1.0") as template:
        template.add_resource_slot(
            "custom", "process_run", "input", required=False, multiple=True
        )
    with scoped.build_process_run("Source", "", "Analyze", "1.0") as builder:
        pass
    run = builder.process_run
    with pytest.raises(RecapValidationError) as error:
        scoped.connection_state.backend.writer.execute(
            UpdateProcessRun(
                process_run_id=run.id,
                expected_revision=run.revision,
                assignments={slot: run.assigned_resources["this_run"].resource.id},
            ),
            build_local_command_context(),
        )
    assert error.value.message == "A process run cannot be its own input"


def test_referenced_run_permission_reads_are_bulk(tmp_path, statement_counter):
    from recap.commands.service import CommandService

    with RecapClient.from_sqlite(tmp_path / "bulk-run-references.db") as client:
        scoped = seed_command_namespace(client)
        with scoped.build_process_template("Analyze", "1") as template:
            template.finalize()
        resources = []
        for index in range(8):
            with scoped.build_process_run(
                f"Producer {index}", "", "Analyze", "1"
            ) as builder:
                builder.finalize()
            resources.append(
                builder.process_run.assigned_resources["this_run"].resource
            )
        for size in (1, 8):
            with client.connection_state.sessionmaker() as session:
                with statement_counter(client) as counter:
                    CommandService._authorize_replay_assignments(
                        session,
                        scoped.namespace_path,
                        {"input_runs": tuple(r.id for r in resources[:size])},
                        build_local_command_context(),
                        (),
                    )
                assert counter["n"] == 1


@pytest.mark.parametrize("slot", ["input_runs", "custom"])
def test_child_command_rejects_own_input_before_selection_validation(
    command_client, slot
):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Analyze", "1") as template:
        template.add_resource_slot(
            "custom", "process_run", "input", required=False, multiple=True
        )
        template.add_step("Reason").bind_slot("evidence", slot)
    with scoped.build_process_run("Source", "", "Analyze", "1") as builder:
        pass
    run = builder.process_run
    parent = run.steps["Reason"]
    command = UpdateProcessRun(
        process_run_id=run.id,
        expected_revision=run.revision,
        child_steps=(
            ChildStepDraft(
                id=uuid4(),
                parent_id=parent.id,
                template_id=parent.template.id,
                name="own",
                resources={"evidence": run.assigned_resources["this_run"].resource.id},
            ),
        ),
    )
    with pytest.raises(RecapValidationError) as error:
        scoped.connection_state.backend.writer.execute(
            command, build_local_command_context()
        )
    assert error.value.message == "A process run cannot be its own input"


@pytest.mark.parametrize("lifecycle_command", [False, True])
def test_every_run_has_a_managed_run_resource(command_client, lifecycle_command):
    scoped = seed_command_namespace(command_client)
    run = _seed_empty_run(scoped)
    own = run.assigned_resources["this_run"].resource
    assert own.process_run_id == run.id
    assert own.name == run.name
    assert own.namespace_id == run.namespace_id
    assert own.status is LifecycleStatus.MUTABLE
    assert own.copied_from_id is None
    assert set(run.assigned_resources) == {"this_run"}
    writer = scoped.connection_state.backend.writer
    for status in ["ACTIVE", "ARCHIVED"]:
        command = (
            SetLifecycleStatus(
                object_type="process_run",
                object_id=run.id,
                expected_revision=run.revision,
                status=status,
            )
            if lifecycle_command
            else UpdateProcessRun(
                process_run_id=run.id,
                expected_revision=run.revision,
                status=status,
            )
        )
        run = writer.execute(command, build_local_command_context())
        assert run.assigned_resources["this_run"].resource.id == own.id
        assert (
            run.assigned_resources["this_run"].resource.status is LifecycleStatus.ACTIVE
        )
    with pytest.raises(RecapNotFoundError):
        scoped.build_resource(resource_id=own.id)


@pytest.mark.parametrize("operation", ["create", "copy"])
def test_run_resource_replay_emits_only_one_own_resource(command_client, operation):
    scoped = seed_command_namespace(command_client)
    writer = scoped.connection_state.backend.writer
    source = _seed_empty_run(scoped, "Source")
    template = scoped.build_process_template(
        "Analyze", "1.0", on_existing="silent"
    ).template
    command = (
        CreateProcessRun(
            namespace_path=scoped.namespace_path,
            draft=ProcessRunDraft(name="New", description="", template_id=template.id),
        )
        if operation == "create"
        else CopyProcessRun(
            source_process_run_id=source.id,
            destination_namespace_path=scoped.namespace_path,
        )
    )
    context = build_local_command_context(idempotency_key=str(uuid4()))
    original = writer.execute(command, context)
    own = original.assigned_resources["this_run"].resource
    assert own.process_run_id == original.id
    assert own.id != source.assigned_resources["this_run"].resource.id
    snapshot = original.model_dump(mode="json")
    writer.execute(
        UpdateProcessRun(
            process_run_id=original.id,
            expected_revision=original.revision,
            description="later",
        ),
        build_local_command_context(),
    )
    assert writer.execute(command, context).model_dump(mode="json") == snapshot
    assert (
        scoped.connection_state.backend.count(
            ResourceSchema,
            QuerySpec(include_mutable=True, include_run_resources=True),
            namespace_path=scoped.namespace_path,
        )
        == 2
    )


def test_copy_run_resource_preserves_input_runs_references(command_client):
    scoped = seed_command_namespace(command_client)
    looked_up = _seed_empty_run(scoped, "Input")
    input_resource = looked_up.assigned_resources["this_run"].resource
    with scoped.build_process_run(process_run_id=looked_up.id) as builder:
        builder.finalize()
    with scoped.build_process_run("Analysis", "", "Analyze", "1.0") as builder:
        builder.assign_resource("input_runs", input_resource)
        assert builder.changes().fields["assignments"] == {
            "input_runs": (input_resource.id,)
        }
        builder.finalize()
    source = builder.process_run
    with scoped.build_process_run(process_run_id=source.id) as builder:
        builder.description = "copy"
    copied = builder.process_run
    assert copied.id != source.id
    own = copied.assigned_resources["this_run"].resource
    assert own.id != source.assigned_resources["this_run"].resource.id
    assert own.process_run_id == copied.id
    assert own.status is LifecycleStatus.MUTABLE
    assert [a.resource.id for a in copied.assigned_resources["input_runs"]] == [
        input_resource.id
    ]
    assert (
        scoped.connection_state.backend.count(
            ResourceSchema,
            QuerySpec(include_mutable=True, include_run_resources=True),
            namespace_path=scoped.namespace_path,
        )
        == 3
    )


@pytest.mark.parametrize("operation", ["create", "update", "copy"])
@pytest.mark.parametrize("copy", [False, True])
def test_this_run_slot_cannot_be_assigned(command_client, operation, copy):
    scoped = seed_command_namespace(command_client)
    source = _seed_empty_run(scoped)
    own = source.assigned_resources["this_run"].resource
    assignments = {"this_run": (own.id,)}
    copies = ("this_run",) if copy else ()
    command = (
        CreateProcessRun(
            namespace_path=scoped.namespace_path,
            draft=ProcessRunDraft(
                name="Bad",
                description="",
                template_id=source.template.id,
                assignments=assignments,
                copy_assignments=copies,
            ),
        )
        if operation == "create"
        else UpdateProcessRun(
            process_run_id=source.id,
            expected_revision=source.revision,
            assignments=assignments,
            copy_assignments=copies,
        )
        if operation == "update"
        else CopyProcessRun(
            source_process_run_id=source.id,
            destination_namespace_path=scoped.namespace_path,
            options=ProcessRunCopyOptions(
                changes=ProcessRunCopyChanges(
                    assignments=assignments, copy_assignments=copies
                )
            ),
        )
    )
    with pytest.raises(RecapValidationError) as error:
        scoped.connection_state.backend.writer.execute(
            command, build_local_command_context()
        )
    assert error.value.message == "Slot 'this_run' is managed by RECAP"
    if isinstance(error.value, CommandValidationError):
        assert error.value.public_message == error.value.message


def test_this_run_copy_flag_cannot_target_a_carried_assignment(command_client):
    scoped = seed_command_namespace(command_client)
    run = _seed_empty_run(scoped)
    with pytest.raises(RecapValidationError) as error:
        scoped.connection_state.backend.writer.execute(
            CopyProcessRun(
                source_process_run_id=run.id,
                destination_namespace_path=scoped.namespace_path,
                options=ProcessRunCopyOptions(
                    changes=ProcessRunCopyChanges(copy_assignments=("this_run",))
                ),
            ),
            build_local_command_context(),
        )
    assert error.value.message == "Slot 'this_run' is managed by RECAP"


@pytest.mark.parametrize("operation", ["create", "update", "copy"])
def test_run_resource_copy_assignments_are_forbidden_even_when_local(
    command_client, operation
):
    scoped = seed_command_namespace(command_client)
    source = _seed_empty_run(scoped)
    producer = _seed_empty_run(scoped, "Input")
    assignments = {"input_runs": (producer.assigned_resources["this_run"].resource.id,)}
    command = (
        CreateProcessRun(
            namespace_path=scoped.namespace_path,
            draft=ProcessRunDraft(
                name="Bad",
                description="",
                template_id=source.template.id,
                assignments=assignments,
                copy_assignments=("input_runs",),
            ),
        )
        if operation == "create"
        else UpdateProcessRun(
            process_run_id=source.id,
            expected_revision=source.revision,
            assignments=assignments,
            copy_assignments=("input_runs",),
        )
        if operation == "update"
        else CopyProcessRun(
            source_process_run_id=source.id,
            destination_namespace_path=scoped.namespace_path,
            options=ProcessRunCopyOptions(
                changes=ProcessRunCopyChanges(
                    assignments=assignments, copy_assignments=("input_runs",)
                )
            ),
        )
    )
    with pytest.raises(RecapValidationError) as error:
        scoped.connection_state.backend.writer.execute(
            command, build_local_command_context()
        )
    assert error.value.message == "Process run resources cannot be copied"
    if isinstance(error.value, CommandValidationError):
        assert error.value.public_message == error.value.message


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize(
    "operation",
    [
        "update",
        "in_place",
        "children",
        "finalize",
        "archive",
        "copy",
        "create",
        "parent_create",
        "parent_copy",
        "child_create",
        "child_copy",
    ],
)
def test_managed_run_resource_public_commands_are_guarded(
    command_client, active, operation
):
    scoped = seed_command_namespace(command_client)
    run = _seed_empty_run(scoped)
    if active:
        with scoped.build_process_run(process_run_id=run.id) as builder:
            builder.finalize()
        run = builder.process_run
    own = run.assigned_resources["this_run"].resource
    with scoped.build_resource_template(
        name="Ordinary", type_names=["thing"]
    ) as template:
        pass
    ordinary = scoped.create_resource("ordinary", "Ordinary")
    child = ResourceChildDraft(
        id=uuid4(), name="child", template_id=template.template.id
    )
    commands = {
        "update": UpdateResource(
            resource_id=own.id, expected_revision=own.revision, name="bad"
        ),
        "in_place": UpdateResource(
            resource_id=own.id,
            expected_revision=own.revision,
            name="bad",
            in_place=True,
        ),
        "children": UpdateResource(
            resource_id=own.id, expected_revision=own.revision, children=(child,)
        ),
        "finalize": SetLifecycleStatus(
            object_type="resource",
            object_id=own.id,
            expected_revision=own.revision,
            status="ACTIVE",
            recursive_depth=None,
        ),
        "archive": SetLifecycleStatus(
            object_type="resource",
            object_id=own.id,
            expected_revision=own.revision,
            status="ARCHIVED",
        ),
        "copy": CopyResource(
            source_resource_id=own.id, destination_namespace_path=scoped.namespace_path
        ),
        "create": CreateResource(
            namespace_path=scoped.namespace_path,
            name="bad",
            template_id=PROCESS_RUN_RESOURCE_TEMPLATE_ID,
        ),
        "parent_create": CreateResource(
            namespace_path=scoped.namespace_path,
            name="bad",
            template_id=template.template.id,
            parent_id=own.id,
        ),
        "parent_copy": CopyResource(
            source_resource_id=ordinary.id,
            destination_namespace_path=scoped.namespace_path,
            options=ResourceCopyOptions(parent_id=own.id),
        ),
        "child_create": UpdateResource(
            resource_id=ordinary.id,
            expected_revision=ordinary.revision,
            children=(
                child.model_copy(
                    update={"template_id": PROCESS_RUN_RESOURCE_TEMPLATE_ID}
                ),
            ),
        ),
        "child_copy": UpdateResource(
            resource_id=ordinary.id,
            expected_revision=ordinary.revision,
            children=(child.model_copy(update={"source_id": own.id}),),
        ),
    }
    message = (
        "Process run resources cannot be copied"
        if operation in {"copy", "child_copy"}
        else "Process run resources are managed by RECAP"
    )
    with pytest.raises(RecapValidationError) as error:
        scoped.connection_state.backend.writer.execute(
            commands[operation], build_local_command_context()
        )
    assert error.value.message == message
    if isinstance(error.value, CommandValidationError):
        assert error.value.public_message == message
    reloaded = scoped.build_process_run(process_run_id=run.id).process_run
    assert reloaded.assigned_resources["this_run"].resource.id == own.id
    assert reloaded.assigned_resources["this_run"].resource.revision == own.revision
    assert reloaded.assigned_resources["this_run"].resource.name == "Run 1"


@pytest.mark.parametrize("operation", ["add_child", "update_child", "copy_child"])
def test_this_run_step_role_cannot_be_publicly_assigned(command_client, operation):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Analyze", "1.0") as builder:
        builder.add_step("Reason").bind_slot("result", "this_run").close_step()
    with scoped.build_process_run("Run", "", "Analyze", "1.0") as builder:
        pass
    run = builder.process_run
    own = run.assigned_resources["this_run"].resource
    parent = run.steps["Reason"]
    assert parent.resources["result"].id == own.id
    writer = scoped.connection_state.backend.writer
    child = ChildStepDraft(
        id=uuid4(), parent_id=parent.id, template_id=parent.template.id, name="child"
    )
    if operation == "add_child":
        command = UpdateProcessRun(
            process_run_id=run.id,
            expected_revision=run.revision,
            child_steps=(
                child.model_copy(update={"resources": {"result": (own.id,)}}),
            ),
        )
    else:
        run = writer.execute(
            UpdateProcessRun(
                process_run_id=run.id,
                expected_revision=run.revision,
                child_steps=(child,),
            ),
            build_local_command_context(),
        )
        steps = {str(child.id): {"resources": {"result": (own.id,)}, "parameters": {}}}
        command = (
            UpdateProcessRun(
                process_run_id=run.id, expected_revision=run.revision, steps=steps
            )
            if operation == "update_child"
            else CopyProcessRun(
                source_process_run_id=run.id,
                destination_namespace_path=scoped.namespace_path,
                options=ProcessRunCopyOptions(
                    changes=ProcessRunCopyChanges(steps=steps)
                ),
            )
        )
    with pytest.raises(RecapValidationError) as error:
        writer.execute(command, build_local_command_context())
    assert error.value.message == "Slot 'this_run' is managed by RECAP"


def test_copy_run_resource_bound_steps_inherit_new_own_resource(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Analyze", "1.0") as builder:
        builder.add_step("Reason").bind_slot("result", "this_run").close_step()
    with scoped.build_process_run("Run", "", "Analyze", "1.0") as builder:
        pass
    run = builder.process_run
    writer = scoped.connection_state.backend.writer
    parent = run.steps["Reason"]
    run = writer.execute(
        UpdateProcessRun(
            process_run_id=run.id,
            expected_revision=run.revision,
            child_steps=(
                ChildStepDraft(
                    id=uuid4(),
                    parent_id=parent.id,
                    template_id=parent.template.id,
                    name="child",
                ),
            ),
        ),
        build_local_command_context(),
    )
    command = CopyProcessRun(
        source_process_run_id=run.id, destination_namespace_path=scoped.namespace_path
    )
    context = build_local_command_context(idempotency_key=str(uuid4()))
    copied = writer.execute(command, context)
    own = copied.assigned_resources["this_run"].resource
    assert own.process_run_id == copied.id
    assert copied.steps["Reason"].resources["result"].id == own.id
    assert copied.steps["Reason"]["child"].resources["result"].id == own.id
    assert writer.execute(command, context).model_dump(
        mode="json"
    ) == copied.model_dump(mode="json")


@pytest.mark.parametrize(
    "operation", ["update", "copy", "finalize", "archive", "parent_create"]
)
def test_system_template_resources_without_run_metadata_are_guarded(
    read_client, read_client_pair, operation
):
    from sqlalchemy import select

    from recap.db.namespace import Namespace
    from recap.db.resource import Resource, ensure_process_run_resource_template

    local, _ = read_client_pair
    with local.connection_state.backend.reader._session_factory.begin() as session:
        namespace = session.scalar(
            select(Namespace).where(Namespace.path == local.namespace_path)
        )
        template = ensure_process_run_resource_template(session, namespace)
        legacy = Resource(
            id=uuid4(),
            name="Legacy run resource",
            namespace=namespace,
            template=template,
        )
        session.add(legacy)
        session.flush()
        legacy_id, revision = legacy.id, legacy.revision
        assert legacy.process_run_id is None
    ordinary_template = (
        read_client.query_maker()
        .resource_templates()
        .filter(name="Parity plate")
        .first()
    )
    commands = {
        "update": UpdateResource(
            resource_id=legacy_id, expected_revision=revision, name="bad", in_place=True
        ),
        "copy": CopyResource(
            source_resource_id=legacy_id,
            destination_namespace_path=read_client.namespace_path,
        ),
        "finalize": SetLifecycleStatus(
            object_type="resource",
            object_id=legacy_id,
            expected_revision=revision,
            status="ACTIVE",
        ),
        "archive": SetLifecycleStatus(
            object_type="resource",
            object_id=legacy_id,
            expected_revision=revision,
            status="ARCHIVED",
        ),
        "parent_create": CreateResource(
            namespace_path=read_client.namespace_path,
            name="bad",
            template_id=ordinary_template.id,
            parent_id=legacy_id,
        ),
    }
    with pytest.raises(RecapValidationError) as error:
        read_client.connection_state.backend.writer.execute(
            commands[operation], build_local_command_context()
        )
    assert error.value.message == (
        "Process run resources cannot be copied"
        if operation == "copy"
        else "Process run resources are managed by RECAP"
    )


def _seed_managed_finalization_tree(
    local,
    *,
    child_depth=1,
    root_status=LifecycleStatus.MUTABLE,
    child_status=LifecycleStatus.MUTABLE,
    branch_status=LifecycleStatus.MUTABLE,
    foreign_child=False,
    managed_by="template",
):
    from sqlalchemy import select

    from recap.db.namespace import Namespace
    from recap.db.process import ProcessRun, ProcessTemplate
    from recap.db.resource import (
        Resource,
        ResourceTemplate,
        ensure_process_run_resource_template,
    )

    factory = local.connection_state.backend.reader._session_factory
    with factory.begin() as session, session.no_autoflush:
        namespace = session.scalar(
            select(Namespace).where(Namespace.path == local.namespace_path)
        )
        ordinary_template = ResourceTemplate(
            id=uuid4(),
            name=f"Finalization node {uuid4()}",
            namespace=namespace,
        )
        session.add(ordinary_template)
        system_template = ensure_process_run_resource_template(session, namespace)
        root = Resource(
            id=uuid4(),
            name="ordinary root",
            namespace=namespace,
            template=ordinary_template,
            status=root_status,
            _init_children=False,
        )
        sibling = Resource(
            id=uuid4(),
            name="ordinary sibling",
            namespace=namespace,
            template=ordinary_template,
            parent=root,
            _init_children=False,
        )
        session.add_all([root, sibling])
        parent = root
        if child_depth == 2:
            parent = Resource(
                id=uuid4(),
                name="ordinary branch",
                namespace=namespace,
                template=ordinary_template,
                parent=root,
                status=branch_status,
                _init_children=False,
            )
            session.add(parent)
        child_namespace = namespace
        if foreign_child:
            child_namespace = Namespace(
                path=f"{namespace.path}/foreign", parent_id=namespace.id
            )
            session.add(child_namespace)
        owner_id = None
        if managed_by == "owner":
            process_template = session.scalar(
                select(ProcessTemplate).where(
                    ProcessTemplate.namespace_id == namespace.id
                )
            )
            owner = ProcessRun(
                id=uuid4(),
                name=f"Legacy owner {uuid4()}",
                description="",
                namespace=namespace,
                template=process_template,
            )
            session.add(owner)
            owner_id = owner.id
        child = Resource(
            id=uuid4(),
            name="legacy managed child",
            namespace=child_namespace,
            template=system_template if managed_by == "template" else ordinary_template,
            parent=parent,
            process_run_id=owner_id,
            status=child_status,
            _init_children=False,
        )
        session.add(child)
        session.flush()
        assert (
            child.process_run_id is None
            if managed_by == "template"
            else child.process_run_id == owner_id
        )
        return root.id, child.id, parent.id, sibling.id, ordinary_template.id


def _finalization_row_states(local, ids):
    from sqlalchemy import select

    from recap.db.resource import Resource

    with local.connection_state.backend.reader._session_factory() as session:
        return {
            row.id: (row.status, row.revision)
            for row in session.execute(
                select(Resource.id, Resource.status, Resource.revision).where(
                    Resource.id.in_(ids)
                )
            )
        }


@pytest.mark.parametrize(("depth", "child_depth"), [(1, 1), (2, 2), (None, 2)])
@pytest.mark.parametrize("managed_by", ["template", "owner"])
@pytest.mark.parametrize(
    "root_status", [LifecycleStatus.MUTABLE, LifecycleStatus.ACTIVE]
)
def test_recursive_finalization_rejects_selected_managed_child(
    read_client,
    read_client_pair,
    depth,
    child_depth,
    managed_by,
    root_status,
):
    local, _ = read_client_pair
    root_id, child_id, branch_id, sibling_id, _ = _seed_managed_finalization_tree(
        local, managed_by=managed_by, root_status=root_status, child_depth=child_depth
    )
    ids = {root_id, child_id, branch_id, sibling_id}
    before = _finalization_row_states(local, ids)
    command = SetLifecycleStatus(
        object_type="resource",
        object_id=root_id,
        expected_revision=1,
        status="ACTIVE",
        recursive_depth=depth,
    )
    with pytest.raises(RecapValidationError) as error:
        read_client.connection_state.backend.writer.execute(
            command, build_local_command_context()
        )
    assert error.value.message == "Process run resources are managed by RECAP"
    if isinstance(error.value, CommandValidationError):
        assert error.value.public_message == error.value.message
    assert _finalization_row_states(local, ids) == before


def test_locked_recursive_finalization_rechecks_managed_child(read_client_pair):
    from recap.commands.service import CommandService
    from recap.db.resource import Resource

    local, _ = read_client_pair
    root_id, child_id, branch_id, sibling_id, _ = _seed_managed_finalization_tree(local)
    ids = {root_id, child_id, branch_id, sibling_id}
    before = _finalization_row_states(local, ids)
    with (
        pytest.raises(CommandValidationError) as error,
        local.connection_state.backend.reader._session_factory.begin() as session,
    ):
        CommandService._finalize_resource_tree(
            session, session.get(Resource, root_id), expected_revision=1, depth=None
        )
    assert error.value.public_message == "Process run resources are managed by RECAP"
    assert _finalization_row_states(local, ids) == before


@pytest.mark.parametrize(
    "scenario",
    [
        "depth_zero",
        "out_of_depth",
        "archived_child",
        "archived_branch",
        "foreign_child",
        "archived_root",
    ],
)
def test_recursive_finalization_preserves_managed_child_pruning(
    read_client, read_client_pair, scenario
):
    local, _ = read_client_pair
    root_id, child_id, branch_id, sibling_id, _ = _seed_managed_finalization_tree(
        local,
        child_depth=2 if scenario in {"out_of_depth", "archived_branch"} else 1,
        root_status=LifecycleStatus.ARCHIVED
        if scenario == "archived_root"
        else LifecycleStatus.MUTABLE,
        child_status=LifecycleStatus.ARCHIVED
        if scenario == "archived_child"
        else LifecycleStatus.MUTABLE,
        branch_status=LifecycleStatus.ARCHIVED
        if scenario == "archived_branch"
        else LifecycleStatus.MUTABLE,
        foreign_child=scenario == "foreign_child",
    )
    ids = {root_id, child_id, branch_id, sibling_id}
    before = _finalization_row_states(local, ids)
    command = SetLifecycleStatus(
        object_type="resource",
        object_id=root_id,
        expected_revision=1,
        status="ACTIVE",
        recursive_depth=0
        if scenario == "depth_zero"
        else 1
        if scenario == "out_of_depth"
        else None,
    )
    context = build_local_command_context(idempotency_key=str(uuid4()))
    writer = read_client.connection_state.backend.writer
    first = writer.execute(command, context)
    assert writer.execute(command, context).model_dump(mode="json") == first.model_dump(
        mode="json"
    )
    after = _finalization_row_states(local, ids)
    assert after[child_id] == before[child_id]
    if scenario == "archived_root":
        assert after == before
    else:
        assert after[root_id] == (LifecycleStatus.ACTIVE, 2)
        assert after[sibling_id] == (
            (LifecycleStatus.MUTABLE, 1)
            if scenario == "depth_zero"
            else (LifecycleStatus.ACTIVE, 2)
        )
        if scenario == "archived_branch":
            assert after[branch_id] == before[branch_id]


@pytest.mark.parametrize(
    "child_status", [LifecycleStatus.MUTABLE, LifecycleStatus.ACTIVE]
)
def test_recursive_finalization_replay_revalidates_managed_child(
    read_client, read_client_pair, child_status
):
    from sqlalchemy import select

    from recap.commands.idempotency import command_fingerprint
    from recap.commands.service import CommandService, _RecursiveLifecycleFingerprint
    from recap.db.idempotency import IdempotencyRecord
    from recap.db.resource import Resource

    local, _ = read_client_pair
    root_id, child_id, branch_id, sibling_id, template_id = (
        _seed_managed_finalization_tree(local, child_status=child_status)
    )
    factory = local.connection_state.backend.reader._session_factory
    with factory.begin() as session:
        root = session.get(Resource, root_id)
        safe = Resource(
            id=uuid4(),
            name="safe replay actor seed",
            namespace=root.namespace,
            template=session.get(type(root.template), template_id),
            _init_children=False,
        )
        session.add(safe)
        session.flush()
        safe_id = safe.id
    context = build_local_command_context(idempotency_key=str(uuid4()))
    writer = read_client.connection_state.backend.writer
    writer.execute(
        SetLifecycleStatus(
            object_type="resource",
            object_id=safe_id,
            expected_revision=1,
            status="ACTIVE",
            recursive_depth=None,
        ),
        context,
    )
    command = SetLifecycleStatus(
        object_type="resource",
        object_id=root_id,
        expected_revision=1,
        status="ACTIVE",
        recursive_depth=None,
    )
    with factory.begin() as session:
        record = session.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.idempotency_key == context.idempotency_key
            )
        )
        # Seed a historical snapshot using the actual transport's actor/key.
        record.fingerprint = command_fingerprint(
            method="POST",
            route_template="/api/v1/lifecycle/{object_type}/{object_id}",
            namespace_path=None,
            source_id=root_id,
            body=_RecursiveLifecycleFingerprint(
                object_type="resource",
                status="ACTIVE",
                expected_revision=1,
                recursive_depth=None,
            ),
        )
        record.target_id = str(root_id)
        record.response_json = CommandService._snapshot(
            CommandService._graph_result(session.get(Resource, root_id), ResourceSchema)
        )
    ids = {root_id, child_id, branch_id, sibling_id}
    before = _finalization_row_states(local, ids)
    with pytest.raises(RecapValidationError) as error:
        writer.execute(command, context)
    assert error.value.message == "Process run resources are managed by RECAP"
    assert _finalization_row_states(local, ids) == before


def test_copy_run_resource_to_sibling_keeps_input_references_on_replay(command_client):
    command_client.create_namespace("parent")
    command_client.create_namespace("parent/left")
    command_client.create_namespace("parent/right")
    parent = command_client.namespace("parent")
    with parent.build_process_template("Analyze", "1.0") as builder:
        builder.finalize()
    with parent.build_process_run("Input", "", "Analyze", "1.0") as builder:
        builder.finalize()
    input_resource = builder.process_run.assigned_resources["this_run"].resource
    left = command_client.namespace("parent/left")
    with left.build_process_run("Source", "", "Analyze", "1.0") as builder:
        builder.assign_resource("input_runs", input_resource)
        builder.finalize()
    source = builder.process_run
    right = command_client.namespace("parent/right")
    writer = right.connection_state.backend.writer
    command = CopyProcessRun(
        source_process_run_id=source.id, destination_namespace_path=right.namespace_path
    )
    context = build_local_command_context(idempotency_key=str(uuid4()))
    copied = writer.execute(command, context)
    own = copied.assigned_resources["this_run"].resource
    assert own.namespace_id == right.namespace_context.id
    assert own.process_run_id == copied.id
    assert own.id != source.assigned_resources["this_run"].resource.id
    assert [a.resource.id for a in copied.assigned_resources["input_runs"]] == [
        input_resource.id
    ]
    snapshot = copied.model_dump(mode="json")
    writer.execute(
        UpdateProcessRun(
            process_run_id=copied.id,
            expected_revision=copied.revision,
            description="later",
        ),
        build_local_command_context(),
    )
    assert writer.execute(command, context).model_dump(mode="json") == snapshot


def test_copy_run_resource_replay_does_not_validate_source_this_run(client):
    from dataclasses import replace

    from recap.authorization.policy import UnrestrictedNamespacePolicy
    from recap.authorization.scopes import Scope
    from recap.client.permissions import DenialCode, PermissionDecision

    class NoResourceReads(UnrestrictedNamespacePolicy):
        def authorize(self, actor, scope, namespace_path):
            if scope is Scope.RESOURCE_READ:
                return PermissionDecision(
                    allowed=False, denial_code=DenialCode.INSUFFICIENT_SCOPE
                )
            return super().authorize(actor, scope, namespace_path)

    source = _seed_empty_run(client)
    command = CopyProcessRun(
        source_process_run_id=source.id,
        destination_namespace_path=client.namespace_path,
    )
    context = replace(
        build_local_command_context(idempotency_key=str(uuid4())),
        policy=NoResourceReads(),
    )
    writer = client.connection_state.backend.writer
    copied = writer.execute(command, context)
    assert copied.assigned_resources["this_run"].resource.process_run_id == copied.id
    assert writer.execute(command, context).model_dump(
        mode="json"
    ) == copied.model_dump(mode="json")


def _assert_built_in_slots(template, ordinary_names=()):
    names = [slot.name for slot in template.resource_slots]
    assert sorted(names) == sorted([*ordinary_names, "input_runs", "this_run"])
    slots = {slot.name: slot for slot in template.resource_slots}
    for name, direction, multiple in [
        ("input_runs", Direction.input, True),
        ("this_run", Direction.output, False),
    ]:
        slot = slots[name]
        assert (slot.direction, slot.multiple, slot.required) == (
            direction,
            multiple,
            False,
        )
        assert slot.resource_type.name == "process_run"
    assert slots["input_runs"].resource_type.id == slots["this_run"].resource_type.id


def test_process_templates_have_built_in_slots(command_client):
    scoped = seed_command_namespace(command_client)
    resource_template_ids = {
        template.id
        for template in scoped.connection_state.backend.query(
            ResourceTemplateSchema,
            QuerySpec(include_mutable=True),
            namespace_path=scoped.namespace_path,
        )
    }
    with scoped.build_process_template("Analyze", "1.0") as builder:
        builder.add_step("Reason").bind_slot("evidence", "input_runs").bind_slot(
            "result", "this_run"
        ).close_step()
        body = builder.changes().fields["draft"]
        assert body["resource_slots"] == []
        assert body["steps"][0]["role_bindings"] == {
            "evidence": "input_runs",
            "result": "this_run",
        }
    _assert_built_in_slots(builder.template)
    assert {
        role: slot.name
        for role, slot in builder.template.step_templates[
            "Reason"
        ].resource_slots.items()
    } == {"evidence": "input_runs", "result": "this_run"}

    with scoped.build_process_template(
        process_template_id=builder.template.id
    ) as editor:
        assert not editor.changes().fields
        editor.add_resource_slot(
            "extra", "thing", Direction.input, create_resource_type=True
        )
        assert [
            slot["name"] for slot in editor.changes().fields["draft"]["resource_slots"]
        ] == ["extra"]
    _assert_built_in_slots(editor.template, ["extra"])
    with scoped.build_process_template(
        process_template_id=builder.template.id
    ) as editor:
        model = editor.get_model()
        model.labels = ["edited"]
        editor.set_model(model)
        assert [
            slot["name"] for slot in editor.changes().fields["draft"]["resource_slots"]
        ] == ["extra"]
    _assert_built_in_slots(editor.template, ["extra"])
    assert editor.template.labels == ["edited"]
    assert {
        role: slot.name
        for role, slot in editor.template.step_templates[
            "Reason"
        ].resource_slots.items()
    } == {"evidence": "input_runs", "result": "this_run"}

    assert {
        template.id
        for template in scoped.connection_state.backend.query(
            ResourceTemplateSchema,
            QuerySpec(include_mutable=True),
            namespace_path=scoped.namespace_path,
        )
    } == resource_template_ids


@pytest.mark.parametrize("reserved", ["input_runs", "this_run"])
def test_built_in_slot_names_are_reserved_in_builder(command_client, reserved):
    scoped = seed_command_namespace(command_client)
    builder = scoped.build_process_template("Bad", "1.0")
    before = builder.changes().fields
    with pytest.raises(ValueError) as error:
        builder.add_resource_slot(
            reserved, "thing", Direction.output, create_resource_type=True
        )
    assert str(error.value) == f"Resource slot name {reserved!r} is reserved"
    assert builder.changes().fields == before


@pytest.mark.parametrize("reserved", ["input_runs", "this_run"])
def test_built_in_slot_names_are_reserved_in_draft(reserved):
    with pytest.raises(ValueError) as error:
        ProcessTemplateDraft(
            name="Bad",
            version="1.0",
            resource_slots=[
                ResourceSlotDraft(
                    name=reserved, resource_type="thing", direction=Direction.input
                )
            ],
        )
    assert error.value.errors()[0]["ctx"]["error"].args == (
        f"Resource slot name {reserved!r} is reserved",
    )


def test_built_in_slots_do_not_allow_unknown_role_targets():
    with pytest.raises(ValueError, match="references unknown resource slot 'missing'"):
        ProcessTemplateDraft(
            name="Bad",
            version="1.0",
            steps=[
                StepTemplateDraft(name="Reason", role_bindings={"input": "missing"})
            ],
        )


def test_built_in_slot_reconstruction_preserves_noop_edits(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Empty", "1.0") as builder:
        pass
    _assert_built_in_slots(builder.template)
    with builder:
        builder.set_model(builder.get_model())
        assert not builder.changes().fields
    with scoped.build_process_template("Empty", "1.0", on_existing="silent") as reused:
        assert not reused.changes().fields
    assert reused.template.id == builder.template.id
    assert reused.template.revision == builder.template.revision
    with scoped.build_process_template(
        process_template_id=builder.template.id
    ) as editor:
        assert not editor.changes().fields
        editor.set_model(editor.get_model())
        assert not editor.changes().fields
    assert editor.template.revision == builder.template.revision
    assert editor.template.modified_date == builder.template.modified_date
    with scoped.build_process_template(
        process_template_id=builder.template.id
    ) as editor:
        editor.finalize()
    active = editor.template
    with scoped.build_process_template(process_template_id=active.id) as editor:
        editor.set_model(editor.get_model())
        assert not editor.changes().fields
    assert editor.template.revision == active.revision
    with (
        pytest.raises(RecapConflictError),
        scoped.build_process_template(process_template_id=active.id) as editor,
    ):
        model = editor.get_model()
        model.labels = ["not allowed"]
        editor.set_model(model)


@pytest.mark.parametrize("operation", ["create", "update"])
def test_built_in_slots_direct_commands_replay_without_changing_drafts(
    command_client, operation
):
    scoped = seed_command_namespace(command_client)
    writer = scoped.connection_state.backend.writer
    draft = ProcessTemplateDraft(
        name="Analyze",
        version="1.0",
        resource_slots=[
            ResourceSlotDraft(
                name="source",
                resource_type="thing",
                direction=Direction.input,
                create_resource_type=True,
            )
        ],
        steps=[
            StepTemplateDraft(
                name="Reason",
                role_bindings={
                    "evidence": "input_runs",
                    "result": "this_run",
                    "source": "source",
                },
            )
        ],
    )
    if operation == "create":
        command = CreateProcessTemplate(
            namespace_path=scoped.namespace_path, draft=draft
        )
    else:
        with scoped.build_process_template("Analyze", "1.0") as builder:
            pass
        command = UpdateProcessTemplate(
            template_id=builder.template.id,
            expected_revision=builder.template.revision,
            draft=draft,
        )
    body = command.model_dump(mode="json")
    assert body["draft"]["resource_slots"] == [
        {
            "name": "source",
            "resource_type": "thing",
            "direction": "input",
            "required": True,
            "create_resource_type": True,
        }
    ]
    context = build_local_command_context(idempotency_key=str(uuid4()))
    original = writer.execute(command, context)
    _assert_built_in_slots(original, ["source"])
    snapshot = original.model_dump(mode="json")
    with scoped.build_process_template(process_template_id=original.id) as editor:
        model = editor.get_model()
        model.labels = ["later"]
        editor.set_model(model)
    replay = writer.execute(command, context)
    assert replay.model_dump(mode="json") == snapshot
    assert command.model_dump(mode="json") == body
    assert draft.model_dump(mode="json") == body["draft"]
    _assert_built_in_slots(editor.template, ["source"])


def test_built_in_slots_are_absent_from_remote_template_request_bodies(
    rest_loopback_client,
):
    scoped = seed_command_namespace(rest_loopback_client)
    http_client = scoped.connection_state.backend.writer._transport._client
    bodies = []

    def record(request):
        if "/api/v1/process-templates/" in request.url.path and request.method in {
            "POST",
            "PATCH",
        }:
            bodies.append(json.loads(request.content))

    http_client.event_hooks["request"].append(record)
    try:
        with scoped.build_process_template("Analyze", "1.0") as builder:
            builder.add_step("Reason").bind_slot("evidence", "input_runs").close_step()
        with scoped.build_process_template(
            process_template_id=builder.template.id
        ) as editor:
            editor.add_resource_slot(
                "extra", "thing", Direction.input, create_resource_type=True
            )
        with scoped.build_process_template(
            process_template_id=builder.template.id
        ) as editor:
            model = editor.get_model()
            model.labels = ["edited"]
            editor.set_model(model)
        with scoped.build_process_template(
            process_template_id=builder.template.id
        ) as editor:
            editor.set_model(editor.get_model())
            assert not editor.changes().fields
    finally:
        http_client.event_hooks["request"].remove(record)
    assert len(bodies) == 3
    drafts = [body.get("draft", body) for body in bodies]
    assert [[slot["name"] for slot in body["resource_slots"]] for body in drafts] == [
        [],
        ["extra"],
        ["extra"],
    ]
    assert all(
        body["steps"][0]["role_bindings"] == {"evidence": "input_runs"}
        for body in drafts
    )


@pytest.mark.parametrize("transport", ["local", "remote"])
def test_built_in_backfilled_template_can_be_reopened_and_edited(tmp_path, transport):
    path = tmp_path / "backfilled.db"
    url = f"sqlite:///{path}"
    apply_migrations(url, revision="d6b8a3c1f920")
    template_id = uuid4()
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            namespace_id = conn.scalar(text("SELECT id FROM namespace WHERE path=''"))
            conn.execute(
                text("""
                INSERT INTO process_template
                    (id, name, version, namespace_id, status, revision)
                VALUES (:id, 'Backfilled', '1.0', :ns, 'MUTABLE', 1)
            """),
                {"id": template_id.hex, "ns": namespace_id},
            )
        apply_migrations(url)
    finally:
        engine.dispose()
    with ExitStack() as stack:
        if transport == "local":
            client = stack.enter_context(RecapClient.from_sqlite(path))
        else:
            app_client = stack.enter_context(
                TestClient(create_app(path, api_key="loopback-secret"))
            )
            http_transport = HTTPTransport("loopback-secret")
            http_transport._client.close()
            http_transport._client = httpx2.Client(
                transport=_loopback_transport(app_client)
            )
            rest = RESTAdapter("http://recap.test", _transport=http_transport)
            client = stack.enter_context(
                RecapClient._from_backends(
                    ClientBackend(
                        reader=rest,
                        writer=rest,
                        namespaces=rest,
                        namespace_writer=rest,
                        context_resolver=rest,
                        permissions=rest,
                    ),
                    namespace="",
                )
            )
        with client.build_process_template(process_template_id=template_id) as builder:
            _assert_built_in_slots(builder.template)
            assert not builder.changes().fields
            builder.set_model(builder.get_model())
            assert not builder.changes().fields
        assert builder.template.revision == 1
        with client.build_process_template(process_template_id=template_id) as builder:
            builder.add_resource_slot(
                "extra", "thing", Direction.input, create_resource_type=True
            )
            builder.add_step("Reason").bind_slot("evidence", "input_runs").bind_slot(
                "result", "this_run"
            ).close_step()
        _assert_built_in_slots(builder.template, ["extra"])
        with client.build_process_template(process_template_id=template_id) as builder:
            model = builder.get_model()
            model.labels = ["edited"]
            builder.set_model(model)
        _assert_built_in_slots(builder.template, ["extra"])
        assert {
            role: slot.name
            for role, slot in builder.template.step_templates[
                "Reason"
            ].resource_slots.items()
        } == {
            "evidence": "input_runs",
            "result": "this_run",
        }


def _seed_pool(scoped):
    with scoped.build_resource_template(name="Sample", type_names=["sample"]):
        pass
    with scoped.build_resource_template(name="Plate", type_names=["plate"]):
        pass
    plate = scoped.create_resource("plate", "Plate")
    samples = [scoped.create_resource(f"s{i}", "Sample") for i in range(1, 4)]
    with scoped.build_process_template("Pool", "1.0") as builder:
        builder.add_resource_slot("samples", "sample", Direction.input, multiple=True)
        builder.add_resource_slot("plate", "plate", Direction.output)
        builder.add_step("Mix").bind_slot("inputs", "samples").bind_slot(
            "target", "plate"
        ).close_step()
    return builder.template, plate, *sorted(samples, key=lambda resource: resource.id)


def _create_pool_run(scoped, template, plate, samples, **kwargs):
    return scoped.connection_state.backend.writer.execute(
        CreateProcessRun(
            namespace_path=scoped.namespace_path,
            draft=ProcessRunDraft(
                name="pool",
                description="",
                template_id=template.id,
                assignments={"samples": samples, "plate": plate.id},
                **kwargs,
            ),
        ),
        build_local_command_context(),
    )


def test_many_slot_builder_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    _, plate, s1, s2, s3 = _seed_pool(scoped)
    with scoped.build_process_run("Pool 1", "", "Pool", "1.0") as run:
        run.assign_resource("samples", s1)
        run.assign_resource("samples", s2)
        run.assign_resource("samples", s2)
        run.assign_resource("plate", plate)
        assert [
            a.resource.id for a in run.process_run.assigned_resources["samples"]
        ] == [
            s1.id,
            s2.id,
        ]
    saved = run.process_run
    assert [a.resource.id for a in saved.assigned_resources["samples"]] == [
        s1.id,
        s2.id,
    ]
    assert [r.id for r in saved.steps["Mix"].resources["inputs"]] == [s1.id, s2.id]
    assert (
        saved.steps["Mix"].resources["inputs"][0]
        is saved.assigned_resources["samples"][0].resource
    )
    with scoped.build_process_run(process_run_id=saved.id) as run:
        run.assign_resource("samples", s3)
        assert run.changes().fields["assignments"] == {"samples": (s1.id, s2.id, s3.id)}
        child = run.process_run.steps["Mix"].generate_child(name="only s2")
        child.resources["inputs"] = [s2]
        run.add_child_step(child)
        pending = run.changes().fields["child_steps"][0]
        assert pending.resources == {"inputs": (s2.id,)}
        assert pending.model_dump()["resources"] == {"inputs": s2.id}
    saved = run.process_run
    assert len(saved.assigned_resources["samples"]) == 3
    child = saved.steps["Mix"]["only s2"]
    assert [r.id for r in child.resources["inputs"]] == [s2.id]
    assert child.resource_overrides == {"inputs": [s2.id]}


@pytest.mark.parametrize("later_selection", ["append", "duplicate"])
def test_many_slot_builder_retains_copy_opt_in(command_client, later_selection):
    scoped = seed_command_namespace(command_client)
    parent = command_client.namespace("beamline")
    template, _, *_ = _seed_pool(parent)
    with parent.build_process_template(process_template_id=template.id) as builder:
        builder.finalize()
    command_client.create_namespace("beamline/fmx")
    foreign = command_client.namespace("beamline/fmx").create_resource(
        "foreign", "Sample"
    )
    local = scoped.create_resource("local", "Sample")
    plate = scoped.create_resource("target", "Plate")
    with scoped.build_process_run("copied pool", "", "Pool", "1.0") as run:
        run.assign_resource("samples", foreign, copy=True)
        run.assign_resource(
            "samples", local if later_selection == "append" else foreign
        )
        run.assign_resource("plate", plate)
    assigned = [a.resource for a in run.process_run.assigned_resources["samples"]]
    copied = next(
        resource for resource in assigned if resource.copied_from_id == foreign.id
    )
    assert copied.id != foreign.id
    assert copied.namespace_id == plate.namespace_id
    assert len(assigned) == (2 if later_selection == "append" else 1)
    if later_selection == "append":
        assert local.id in {resource.id for resource in assigned}


@pytest.mark.parametrize("later_selection", ["local", "foreign"])
def test_single_slot_builder_replacement_clears_copy_opt_in(
    command_client, later_selection
):
    scoped = seed_command_namespace(command_client)
    parent = command_client.namespace("beamline")
    _seed_pool(parent)
    command_client.create_namespace("beamline/fmx")
    foreign = command_client.namespace("beamline/fmx").create_resource(
        "foreign", "Sample"
    )
    local = scoped.create_resource("local", "Sample")
    with scoped.build_process_template("Single copy", "1.0") as template:
        template.add_resource_slot("sample", "sample", Direction.input)
    run = scoped.build_process_run("copy replacement", "", "Single copy", "1.0")

    def replace_selection():
        with run:
            run.assign_resource("sample", foreign, copy=True)
            run.assign_resource(
                "sample", local if later_selection == "local" else foreign
            )

    if later_selection == "foreign":
        with pytest.raises(RecapValidationError, match="opt in to copying"):
            replace_selection()
    else:
        replace_selection()
        assert run.process_run.assigned_resources["sample"].resource.id == local.id
        assert (
            run.process_run.assigned_resources["sample"].resource.copied_from_id is None
        )


def test_many_slot_builder_children_inherit_expanded_assignments(command_client):
    scoped = seed_command_namespace(command_client)
    _, plate, s1, s2, _ = _seed_pool(scoped)
    with scoped.build_process_run("growing pool", "", "Pool", "1.0") as run:
        run.assign_resource("samples", s1)
        run.assign_resource("plate", plate)
    with scoped.build_process_run(process_run_id=run.process_run.id) as run:
        parent = run.process_run.steps["Mix"]
        # A deliberate one-item selection must survive later assignment growth.
        selected = parent.generate_child(name="explicit subset")
        selected.resources["inputs"] = [s1]
        run.add_child_step(selected)
        run.assign_resource("samples", s2)
        run.add_child_step(parent.generate_child(name="default selection"))
        pending = {child.name: child for child in run.changes().fields["child_steps"]}
        assert pending["default selection"].resources == {}
        assert pending["explicit subset"].resources == {"inputs": (s1.id,)}
    saved = run.process_run
    parent = saved.steps["Mix"]
    assert {
        resource.id for resource in parent["default selection"].resources["inputs"]
    } == {s1.id, s2.id}
    assert parent["default selection"].resource_overrides == {}
    assert [
        resource.id for resource in parent["explicit subset"].resources["inputs"]
    ] == [s1.id]
    assert parent["explicit subset"].resource_overrides == {"inputs": [s1.id]}
    with scoped.build_process_run(process_run_id=saved.id) as run:
        run.set_model(run.get_model())
        assert not run.changes().fields
    assert run.process_run.revision == saved.revision


@pytest.mark.parametrize("multiple", [False, True], ids=["single", "many"])
def test_builder_unchanged_child_selections_are_noops(command_client, multiple):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, _ = _seed_pool(scoped)
    saved = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    with scoped.build_process_run(process_run_id=saved.id) as run:
        child = run.process_run.steps["Mix"].generate_child(name="selection")
        child.resources["inputs"] = [s1]
        run.add_child_step(child)
    saved = run.process_run
    with scoped.build_process_run(process_run_id=saved.id) as run:
        assert not run.changes().fields
        run.set_model(run.get_model())
        assert not run.changes().fields
        run.assign_resource("samples", s1)
        run.assign_resource("plate", plate)
        assert not run.changes().fields
    assert run.process_run.id == saved.id
    assert run.process_run.revision == saved.revision
    assert run.process_run.modified_date == saved.modified_date
    with scoped.build_process_run(process_run_id=saved.id) as run:
        model = run.get_model()
        child = model.steps["Mix"]["selection"]
        if multiple:
            child.resources["inputs"] = [s1, s2]
            expected = {"inputs": [str(s1.id), str(s2.id)], "target": str(plate.id)}
        else:
            other_plate = scoped.create_resource("well", "Plate", parent=plate)
            child.resources["target"] = other_plate
            expected = {"inputs": str(s1.id), "target": str(other_plate.id)}
        run.set_model(model)
        assert run.changes().fields["steps"][str(child.id)]["resources"] == expected
    assert run.process_run.steps["Mix"]["selection"].id == child.id
    assert run.process_run.revision == saved.revision + 1
    with scoped.build_process_run(process_run_id=saved.id) as run:
        assert not run.changes().fields


@pytest.mark.parametrize("edit", ["pop", "delete", "replace", "move"])
@pytest.mark.parametrize("slot", ["samples", "plate"])
def test_builder_set_model_rejects_assignment_removal(command_client, edit, slot):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, s3 = _seed_pool(scoped)
    saved = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    run = scoped.build_process_run(process_run_id=saved.id)
    model = run.get_model()
    if edit == "pop":
        if slot == "samples":
            model.assigned_resources[slot].pop()
        else:
            model.assigned_resources.pop(slot)
    elif edit == "delete":
        del model.assigned_resources[slot]
    elif edit == "replace":
        assignment = (
            model.assigned_resources[slot][0]
            if slot == "samples"
            else model.assigned_resources[slot]
        )
        replacement = s3 if slot == "samples" else scoped.create_resource("p2", "Plate")
        changed = assignment.model_copy(update={"resource": replacement})
        model.assigned_resources[slot] = [changed] if slot == "samples" else changed
    else:
        model.assigned_resources["elsewhere"] = model.assigned_resources.pop(slot)
    with pytest.raises(
        ValueError, match="^Removing an assigned resource is not supported$"
    ):
        run.set_model(model)
    assert not run.changes().fields


@pytest.mark.parametrize("selection", ["subset", "descendants", "outside", "empty"])
def test_many_slot_builder_child_selection_checks_membership(command_client, selection):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, s3 = _seed_pool(scoped)
    descendant = scoped.create_resource("descendant", "Sample", parent=s2)
    saved = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    chosen = {
        "subset": [s2],
        "descendants": [s1, descendant],
        "outside": [s3],
        "empty": [],
    }[selection]
    run = scoped.build_process_run(process_run_id=saved.id)

    def add_selection():
        with run:
            child = run.process_run.steps["Mix"].generate_child(name="selection")
            child.resources["inputs"] = chosen
            run.add_child_step(child)

    if selection in {"outside", "empty"}:
        message = (
            "assigned resource or its descendant"
            if selection == "outside"
            else "requires at least one resource"
        )
        with pytest.raises(RecapValidationError, match=message):
            add_selection()
    else:
        add_selection()
        assert {
            r.id for r in run.process_run.steps["Mix"]["selection"].resources["inputs"]
        } == {r.id for r in chosen}


def test_single_slot_builder_replaces_only_unsaved_assignment(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(name="Plate", type_names=["plate"]):
        pass
    p1 = scoped.create_resource("p1", "Plate")
    p2 = scoped.create_resource("p2", "Plate")
    with scoped.build_process_template("Single", "1.0") as template:
        template.add_resource_slot("plate", "plate", Direction.input)
    with scoped.build_process_run("single", "", "Single", "1.0") as run:
        run.assign_resource("plate", p1)
        run.assign_resource("plate", p2)
        assert run.process_run.assigned_resources["plate"].resource.id == p2.id
    saved = run.process_run
    with scoped.build_process_run(process_run_id=saved.id) as run:
        run.assign_resource("plate", p2)
        assert not run.changes().fields
    # Existing singleton conflicts surface locally as ValueError and remotely
    # as an internal error; neither transport may silently replace the resource.
    with (
        pytest.raises((ValueError, RecapInternalError)),
        scoped.build_process_run(process_run_id=saved.id) as run,
    ):
        run.assign_resource("plate", p1)


def test_child_draft_resources_remain_tuples_after_builder_changes(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(name="Plate", type_names=["plate"]) as template:
        template.add_child("A01", ["well"])
    plate = scoped.create_resource("plate", "Plate")
    with scoped.build_process_template("Transfer", "1.0") as template:
        template.add_resource_slot("plate", "plate", Direction.input)
        template.add_step("Move").bind_slot("source", "plate").close_step()
    with scoped.build_process_run("transfer", "", "Transfer", "1.0") as builder:
        builder.assign_resource("plate", plate)
    with scoped.build_process_run(process_run_id=builder.process_run.id) as editor:
        child = editor.process_run.steps["Move"].generate_child(name="well")
        child.resources["source"] = plate.children["A01"]
        editor.add_child_step(child)
        pending = editor.changes().fields["child_steps"][0]
        assert pending.resources == {"source": (plate.children["A01"].id,)}
        assert pending.model_dump()["resources"] == {"source": plate.children["A01"].id}
    assert (
        editor.process_run.steps["Move"]["well"].resources["source"].id
        == plate.children["A01"].id
    )
    saved = editor.process_run
    with scoped.build_process_run(process_run_id=saved.id) as editor:
        assert not editor.changes().fields
        editor.set_model(editor.get_model())
        assert not editor.changes().fields
        editor.finalize()
    active = editor.process_run
    with scoped.build_process_run(process_run_id=active.id) as editor:
        editor.set_model(editor.get_model())
        assert not editor.changes().fields
    assert editor.process_run.id == active.id
    assert editor.process_run.revision == active.revision


def test_create_run_assigns_several_resources(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, _ = _seed_pool(scoped)
    run = _create_pool_run(scoped, template, plate, (s1.id, s2.id, s1.id))
    assert [a.resource.id for a in run.assigned_resources["samples"]] == [s1.id, s2.id]
    assert run.assigned_resources["plate"].resource.id == plate.id


def test_single_slot_rejects_several_resources(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, _, _ = _seed_pool(scoped)
    other = scoped.create_resource("other", "Plate")
    with pytest.raises(RecapValidationError, match="Slot 'plate' accepts one resource"):
        scoped.connection_state.backend.writer.execute(
            CreateProcessRun(
                namespace_path=scoped.namespace_path,
                draft=ProcessRunDraft(
                    name="r",
                    description="",
                    template_id=template.id,
                    assignments={"samples": s1.id, "plate": (plate.id, other.id)},
                ),
            ),
            build_local_command_context(),
        )


def test_many_slot_rejects_empty_selection(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, *_ = _seed_pool(scoped)
    with pytest.raises(
        RecapValidationError, match="Slot 'samples' requires at least one resource"
    ):
        _create_pool_run(scoped, template, plate, ())


def test_update_adds_to_a_many_slot_without_removing(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, s3 = _seed_pool(scoped)
    run = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    updated = scoped.connection_state.backend.writer.execute(
        UpdateProcessRun(
            process_run_id=run.id,
            expected_revision=run.revision,
            assignments={"samples": (s3.id, s1.id)},
        ),
        build_local_command_context(),
    )
    assert [a.resource.id for a in updated.assigned_resources["samples"]] == [
        s1.id,
        s2.id,
        s3.id,
    ]


def test_copied_run_carries_every_resource_of_a_many_slot(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, _ = _seed_pool(scoped)
    run = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    copied = scoped.connection_state.backend.writer.execute(
        CopyProcessRun(
            source_process_run_id=run.id,
            destination_namespace_path=scoped.namespace_path,
        ),
        build_local_command_context(),
    )
    assert [a.resource.id for a in copied.assigned_resources["samples"]] == [
        s1.id,
        s2.id,
    ]


@pytest.mark.parametrize(
    "selected", ["subset", "outside", "several", "empty", "single_several"]
)
def test_child_selection_validates_bound_slot(command_client, selected):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, s3 = _seed_pool(scoped)
    run = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    parent = run.steps["Mix"]
    resources = {
        "inputs": {
            "subset": (s2.id,),
            "outside": (s3.id,),
            "several": (s2.id, s1.id),
            "empty": (),
            "single_several": (s1.id,),
        }[selected]
    }
    if selected == "single_several":
        resources["target"] = (plate.id, scoped.create_resource("other", "Plate").id)
    command = UpdateProcessRun(
        process_run_id=run.id,
        expected_revision=run.revision,
        child_steps=[
            ChildStepDraft(
                id=uuid4(),
                parent_id=parent.id,
                template_id=parent.template.id,
                name="selection",
                resources=resources,
            )
        ],
    )
    if selected in {"outside", "empty", "single_several"}:
        message = {
            "outside": "assigned resource or its descendant",
            "empty": "requires at least one resource",
            "single_several": "accepts one resource",
        }[selected]
        with pytest.raises(RecapValidationError, match=message):
            scoped.connection_state.backend.writer.execute(
                command, build_local_command_context()
            )
    else:
        updated = scoped.connection_state.backend.writer.execute(
            command, build_local_command_context()
        )
        child = updated.steps["Mix"]["selection"]
        assert {r.id for r in child.resources["inputs"]} == set(resources["inputs"])


def test_many_slot_copy_preserves_child_groups_and_applies_replacements(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, s3 = _seed_pool(scoped)
    writer = scoped.connection_state.backend.writer
    run = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    parent = run.steps["Mix"]
    run = writer.execute(
        UpdateProcessRun(
            process_run_id=run.id,
            expected_revision=run.revision,
            child_steps=[
                ChildStepDraft(
                    id=uuid4(),
                    parent_id=parent.id,
                    template_id=parent.template.id,
                    name="selection",
                    resources={"inputs": (s1.id, s2.id)},
                )
            ],
        ),
        build_local_command_context(),
    )
    copied = writer.execute(
        CopyProcessRun(
            source_process_run_id=run.id,
            destination_namespace_path=scoped.namespace_path,
        ),
        build_local_command_context(),
    )
    assert {r.id for r in copied.steps["Mix"]["selection"].resources["inputs"]} == {
        s1.id,
        s2.id,
    }
    child = run.steps["Mix"]["selection"]
    replaced = writer.execute(
        CopyProcessRun(
            source_process_run_id=run.id,
            destination_namespace_path=scoped.namespace_path,
            options=ProcessRunCopyOptions(
                changes=ProcessRunCopyChanges(
                    assignments={"samples": (s3.id,)},
                    steps={
                        str(child.id): {
                            "resources": {"inputs": [str(s3.id)]},
                            "parameters": {},
                        }
                    },
                )
            ),
        ),
        build_local_command_context(),
    )
    assert [a.resource.id for a in replaced.assigned_resources["samples"]] == [s3.id]
    assert [r.id for r in replaced.steps["Mix"]["selection"].resources["inputs"]] == [
        s3.id
    ]


def test_child_selection_replaces_group_using_legacy_role_payload(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, _ = _seed_pool(scoped)
    descendant = scoped.create_resource("descendant", "Sample", parent=s2)
    writer = scoped.connection_state.backend.writer
    run = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
    parent = run.steps["Mix"]
    run = writer.execute(
        UpdateProcessRun(
            process_run_id=run.id,
            expected_revision=run.revision,
            child_steps=[
                ChildStepDraft(
                    id=uuid4(),
                    parent_id=parent.id,
                    template_id=parent.template.id,
                    name="selection",
                    resources={"inputs": (s1.id, s2.id)},
                )
            ],
        ),
        build_local_command_context(),
    )
    child = run.steps["Mix"]["selection"]
    updated = writer.execute(
        UpdateProcessRun(
            process_run_id=run.id,
            expected_revision=run.revision,
            steps={
                str(child.id): {
                    "resources": {"inputs": [str(descendant.id), str(descendant.id)]},
                    "parameters": {},
                }
            },
        ),
        build_local_command_context(),
    )
    assert [r.id for r in updated.steps["Mix"]["selection"].resources["inputs"]] == [
        descendant.id
    ]
    assert {a.resource.id for a in updated.assigned_resources["samples"]} == {
        s1.id,
        s2.id,
    }


@pytest.mark.parametrize("operation", ["create", "update", "copy"])
def test_many_slot_commands_replay_original_snapshot(command_client, operation):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, s3 = _seed_pool(scoped)
    writer = scoped.connection_state.backend.writer
    context = build_local_command_context(idempotency_key=str(uuid4()))
    if operation == "create":
        command = CreateProcessRun(
            namespace_path=scoped.namespace_path,
            draft=ProcessRunDraft(
                name="pool",
                description="",
                template_id=template.id,
                assignments={"samples": (s1.id, s2.id), "plate": plate.id},
            ),
        )
    else:
        run = _create_pool_run(scoped, template, plate, (s1.id, s2.id))
        command = (
            UpdateProcessRun(
                process_run_id=run.id,
                expected_revision=run.revision,
                assignments={"samples": (s3.id,)},
            )
            if operation == "update"
            else CopyProcessRun(
                source_process_run_id=run.id,
                destination_namespace_path=scoped.namespace_path,
            )
        )
    original = writer.execute(command, context)
    snapshot = original.model_dump(mode="json")
    writer.execute(
        UpdateProcessRun(
            process_run_id=original.id,
            expected_revision=original.revision,
            description="changed",
        ),
        build_local_command_context(),
    )
    replay = writer.execute(command, context)
    assert replay.model_dump(mode="json") == snapshot


def test_many_slot_in_place_update_finalizes_each_resource(command_client):
    scoped = seed_command_namespace(command_client)
    template, plate, s1, s2, s3 = _seed_pool(scoped)
    writer = scoped.connection_state.backend.writer
    run = _create_pool_run(scoped, template, plate, s1.id)
    active = writer.execute(
        UpdateProcessRun(
            process_run_id=run.id, expected_revision=run.revision, status="ACTIVE"
        ),
        build_local_command_context(),
    )
    updated = writer.execute(
        UpdateProcessRun(
            process_run_id=run.id,
            expected_revision=active.revision,
            assignments={"samples": (s2.id, s3.id)},
            in_place=True,
        ),
        build_local_command_context(),
    )
    assert {a.resource.id for a in updated.assigned_resources["samples"]} == {
        s1.id,
        s2.id,
        s3.id,
    }
    for resource in [s2, s3]:
        assert (
            scoped.build_resource(resource_id=resource.id).resource.status.value
            == "ACTIVE"
        )


def test_many_slot_copy_assignments_remaps_each_source_tree(command_client):
    scoped = seed_command_namespace(command_client)
    parent = command_client.namespace("beamline")
    template, _, *_ = _seed_pool(parent)
    with parent.build_process_template(process_template_id=template.id) as builder:
        builder.finalize()
    command_client.create_namespace("beamline/fmx")
    source = command_client.namespace("beamline/fmx")
    samples = [source.create_resource(f"source{i}", "Sample") for i in range(2)]
    descendants = [
        source.create_resource(f"child{i}", "Sample", parent=sample)
        for i, sample in enumerate(samples)
    ]
    plate = scoped.create_resource("plate", "Plate")
    source_plate = source.create_resource("source-plate", "Plate")
    source_writer = source.connection_state.backend.writer
    original = _create_pool_run(
        source, template, source_plate, tuple(r.id for r in samples)
    )
    parent_step = original.steps["Mix"]
    original = source_writer.execute(
        UpdateProcessRun(
            process_run_id=original.id,
            expected_revision=original.revision,
            child_steps=[
                ChildStepDraft(
                    id=uuid4(),
                    parent_id=parent_step.id,
                    template_id=parent_step.template.id,
                    name="copied",
                    resources={"inputs": tuple(r.id for r in descendants)},
                )
            ],
        ),
        build_local_command_context(),
    )
    copied = scoped.connection_state.backend.writer.execute(
        CopyProcessRun(
            source_process_run_id=original.id,
            destination_namespace_path=scoped.namespace_path,
            options=ProcessRunCopyOptions(
                changes=ProcessRunCopyChanges(
                    assignments={
                        "samples": tuple(r.id for r in samples),
                        "plate": plate.id,
                    },
                    copy_assignments=("samples",),
                )
            ),
        ),
        build_local_command_context(),
    )
    assigned = [a.resource for a in copied.assigned_resources["samples"]]
    assert {r.copied_from_id for r in assigned} == {r.id for r in samples}
    assert {r.namespace_id for r in assigned} == {plate.namespace_id}
    selected = copied.steps["Mix"]["copied"].resources["inputs"]
    assert {r.name for r in selected} == {r.name for r in descendants}
    assert not {r.id for r in selected} & {r.id for r in descendants}
    copied_child_ids = {
        child.id
        for resource in assigned
        for child in scoped.build_resource(
            resource_id=resource.id
        ).resource.children.values()
    }
    assert {r.id for r in selected} == copied_child_ids
    assert {r.namespace_id for r in selected} == {plate.namespace_id}


def test_slot_multiple_flag_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Pool", "1.0") as template:
        template.add_resource_slot(
            "samples",
            "sample",
            Direction.input,
            create_resource_type=True,
            multiple=True,
        )
        template.add_resource_slot(
            "result", "file", Direction.output, create_resource_type=True
        )
    slots = {slot.name: slot for slot in template.template.resource_slots}
    assert slots["samples"].multiple is True
    assert slots["result"].multiple is False

    with scoped.build_process_template(
        process_template_id=template.template.id
    ) as again:
        assert not again.changes().fields
        again.add_resource_slot("samples", "sample", Direction.input, multiple=True)
        again.add_step("Collect").close_step()
    assert {slot.name: slot.multiple for slot in again.template.resource_slots} == {
        "samples": True,
        "result": False,
        "input_runs": True,
        "this_run": False,
    }
    with scoped.build_process_template(
        process_template_id=template.template.id
    ) as editor:
        model = editor.get_model()
        model.labels = ["edited"]
        editor.set_model(model)
    loaded = scoped.build_process_template(process_template_id=template.template.id)
    assert {slot.name: slot.multiple for slot in loaded.template.resource_slots} == {
        "samples": True,
        "result": False,
        "input_runs": True,
        "this_run": False,
    }
    with pytest.raises(ValueError, match="already exists with different"):
        loaded.add_resource_slot("samples", "sample", Direction.input)
    with pytest.raises(ValueError, match="already exists with different"):
        loaded.add_resource_slot("result", "file", Direction.output, multiple=True)


def test_unfinished_ancestor_objects_are_hidden_from_child_namespaces(command_client):
    command_client.create_namespace("beamline")
    command_client.create_namespace("beamline/amx")
    parent = command_client.namespace("beamline")
    child = command_client.namespace("beamline/amx")
    with parent.build_resource_template(name="T", type_names=["thing"]):
        pass
    with parent.build_process_template("PT", "1.0") as process_template:
        process_template.add_resource_slot(
            "src", "thing", Direction.input, required=False
        )

    with pytest.raises(
        ValueError, match="Process template 'PT' version '1.0' not found"
    ):
        child.build_process_run("r1", "", "PT", "1.0")
    with pytest.raises(RecapNotFoundError, match="Resource template 'T'"):
        child.create_resource("c1", "T")

    mutable = parent.create_resource("p1", "T")
    assert child.create_resource("c2", "T").name == "c2"
    with pytest.raises(RecapNotFoundError):
        child.build_resource(resource_id=mutable.id)
    assert (
        parent.build_resource(resource_id=mutable.id).resource.status.value == "MUTABLE"
    )

    with parent.build_resource(resource_id=mutable.id) as builder:
        builder.finalize()
    assert (
        child.build_resource(resource_id=mutable.id).resource.status.value == "ACTIVE"
    )
    with parent.build_process_template(
        process_template_id=process_template.template.id
    ) as again:
        again.finalize()
    with child.build_process_run("r1", "", "PT", "1.0"):
        pass


def _seed_finalization_tree(client):
    scoped = seed_command_namespace(client)
    with scoped.build_resource_template(
        name="Tree node", type_names=["container"]
    ) as template:
        template.add_properties(
            {"details": [{"name": "note", "type": "str", "default": "before"}]}
        )
    root = scoped.create_resource("root", "Tree node")
    child = scoped.create_resource("child", "Tree node", parent=root)
    grandchild = scoped.create_resource("grandchild", "Tree node", parent=child)
    scoped.create_resource("leaf", "Tree node", parent=grandchild)
    scoped.create_resource("sibling", "Tree node", parent=root)
    return scoped, root


@pytest.mark.parametrize(
    ("options", "statuses"),
    [
        ({}, ["ACTIVE", "MUTABLE", "MUTABLE", "MUTABLE"]),
        ({"recursive_depth": 0}, ["ACTIVE", "MUTABLE", "MUTABLE", "MUTABLE"]),
        ({"recursive_depth": 1}, ["ACTIVE", "ACTIVE", "MUTABLE", "MUTABLE"]),
        ({"recursive_depth": 2}, ["ACTIVE", "ACTIVE", "ACTIVE", "MUTABLE"]),
        ({"recursive_depth": None}, ["ACTIVE", "ACTIVE", "ACTIVE", "ACTIVE"]),
    ],
)
def test_resource_recursive_finalization_has_local_remote_parity(
    command_client, options, statuses
):
    scoped, root = _seed_finalization_tree(command_client)
    with scoped.build_resource(resource_id=root.id) as builder:
        builder.finalize(**options)
        assert builder.resource.status.value == "MUTABLE"
    tree = builder.resource
    chain = [
        tree,
        tree.children["child"],
        tree.children["child"].children["grandchild"],
        tree.children["child"].children["grandchild"].children["leaf"],
    ]
    assert [node.status.value for node in chain] == statuses
    reloaded = scoped.query_maker().resources(load="eager").filter(id=root.id).first()
    assert reloaded.children["child"].status == tree.children["child"].status


def test_resource_recursive_finalization_prunes_archived_branch(command_client):
    scoped, root = _seed_finalization_tree(command_client)
    tree = scoped.build_resource(resource_id=root.id).resource
    with scoped.build_resource(resource_id=tree.children["child"].id) as child:
        child.archive()
    with scoped.build_resource(resource_id=root.id) as builder:
        builder.finalize(recursive_depth=None)
    archived = builder.resource.children["child"]
    assert archived.status.value == "ARCHIVED"
    assert archived.children["grandchild"].status.value == "MUTABLE"
    assert builder.resource.children["sibling"].status.value == "ACTIVE"


@pytest.mark.parametrize("status", ["ACTIVE", "ARCHIVED"])
def test_resource_recursive_finalization_preserves_parent_status_and_revision(
    command_client, status
):
    scoped, root = _seed_finalization_tree(command_client)
    with scoped.build_resource(resource_id=root.id) as builder:
        if status == "ACTIVE":
            builder.finalize()
        else:
            builder.archive()
    before = builder.resource
    # Reuse the builder: normal resource queries intentionally exclude archived
    # resources, so reopening an archived resource is not part of this API.
    with builder:
        builder.finalize(recursive_depth=None)
    assert builder.resource.status == before.status
    assert builder.resource.revision == before.revision == 2
    assert builder.resource.modified_date == before.modified_date
    expected = "ACTIVE" if status == "ACTIVE" else "MUTABLE"
    assert (
        builder.resource.children["child"].children["grandchild"].status.value
        == expected
    )


def test_resource_recursive_finalization_saves_and_synchronizes_child_builders(
    command_client,
):
    scoped, _ = _seed_finalization_tree(command_client)
    with scoped.build_resource("new-root", "Tree node") as parent:
        child = parent.add_child("new-child", "Tree node")
        grandchild = child.add_child("new-grandchild", "Tree node")
        grandchild.resource.properties.details.values.note.value = "changed"
        child.finalize()
        parent.finalize(recursive_depth=None)
    assert (
        parent.resource.status.value
        == child.resource.status.value
        == grandchild.resource.status.value
        == "ACTIVE"
    )
    assert child.resource.revision == grandchild.resource.revision == 2
    assert grandchild.resource.properties.details.values.note.value == "changed"
    assert (
        parent.resource.children["new-child"].children["new-grandchild"].revision
        == grandchild.resource.revision
    )
    # Retained builders must have the new revision and allow a harmless save.
    with child:
        child.finalize()
    assert child.resource.revision == 2


def test_resource_recursive_finalization_exception_retains_options(command_client):
    scoped, root = _seed_finalization_tree(command_client)
    builder = scoped.build_resource(resource_id=root.id)
    with pytest.raises(RuntimeError, match="abort"), builder:
        builder.finalize(recursive_depth=None)
        raise RuntimeError("abort")
    assert builder.resource.status.value == "MUTABLE"
    with builder:
        pass
    assert (
        builder.resource.children["child"].children["grandchild"].status.value
        == "ACTIVE"
    )


def test_resource_recursive_finalization_preserves_deeper_child_request(command_client):
    scoped, _ = _seed_finalization_tree(command_client)
    with scoped.build_resource("requested-root", "Tree node") as parent:
        child = parent.add_child("requested-child", "Tree node")
        grandchild = child.add_child("requested-grandchild", "Tree node")
        child.finalize(recursive_depth=None)
        parent.finalize(recursive_depth=1)
    assert (
        parent.resource.children["requested-child"]
        .children["requested-grandchild"]
        .status.value
        == "ACTIVE"
    )
    assert child.resource.revision == grandchild.resource.revision == 2


def test_resource_recursive_finalization_applies_pending_archives_first(command_client):
    scoped, _ = _seed_finalization_tree(command_client)
    with scoped.build_resource("pending-archive-root", "Tree node") as parent:
        child = parent.add_child("archived-child", "Tree node")
        grandchild = child.add_child("skipped-grandchild", "Tree node")
    with parent:
        child.archive()
        parent.finalize(recursive_depth=None)
    assert parent.resource.status.value == "ACTIVE"
    assert child.resource.status.value == "ARCHIVED"
    assert child.resource.revision == 2
    assert grandchild.resource.status.value == "MUTABLE"
    assert grandchild.resource.revision == 1
    assert (
        parent.resource.children["archived-child"]
        .children["skipped-grandchild"]
        .status.value
        == "MUTABLE"
    )


def test_resource_recursive_finalization_synchronizes_renamed_children(command_client):
    scoped, _ = _seed_finalization_tree(command_client)
    with scoped.build_resource("rename-root", "Tree node") as parent:
        child = parent.add_child("old-name", "Tree node")
        grandchild = child.add_child("grandchild", "Tree node")
    with parent:
        child.resource.name = "new-name"
        parent.finalize(recursive_depth=None)
    assert set(parent.resource.children) == {"new-name"}
    assert child.resource.name == "new-name"
    assert child.resource.status.value == grandchild.resource.status.value == "ACTIVE"
    assert child.resource.revision == 3
    assert grandchild.resource.revision == 2
    assert parent.resource.children["new-name"].revision == child.resource.revision
    assert (
        parent.resource.children["new-name"].children["grandchild"].revision
        == grandchild.resource.revision
    )
    with child:
        child.finalize()
    assert child.resource.revision == 3


@pytest.mark.parametrize(
    "later_options", [{}, {"recursive_depth": 1}, {"recursive_depth": 2}]
)
def test_resource_finalize_requests_do_not_narrow_pending_scope(
    command_client, later_options
):
    scoped, root = _seed_finalization_tree(command_client)
    with scoped.build_resource(resource_id=root.id) as builder:
        builder.finalize(recursive_depth=None)
        builder.finalize(**later_options)
    assert (
        builder.resource.children["child"]
        .children["grandchild"]
        .children["leaf"]
        .status.value
        == "ACTIVE"
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [(2, None), (2, 1), (1, 2)],
)
def test_resource_finalize_requests_combine_finite_depths(
    command_client, first, second
):
    scoped, root = _seed_finalization_tree(command_client)
    with scoped.build_resource(resource_id=root.id) as builder:
        builder.finalize(recursive_depth=first)
        if second is None:
            builder.finalize()
        else:
            builder.finalize(recursive_depth=second)
    grandchild = builder.resource.children["child"].children["grandchild"]
    assert grandchild.status.value == "ACTIVE"
    assert grandchild.children["leaf"].status.value == "MUTABLE"


def test_resource_recursive_finalization_saves_property_edits(command_client):
    scoped, root = _seed_finalization_tree(command_client)
    with scoped.build_resource(resource_id=root.id) as builder:
        builder.resource.properties.details.values.note.value = "saved"
        builder.finalize(recursive_depth=None)
    assert builder.resource.properties.details.values.note.value == "saved"
    assert (
        builder.resource.children["child"].children["grandchild"].status.value
        == "ACTIVE"
    )


def test_resource_recursive_finalization_of_copy_leaves_source_unchanged(
    command_client,
):
    scoped, root = _seed_finalization_tree(command_client)
    copied = scoped.copy_resource(source_resource_id=root.id)
    with scoped.build_resource(resource_id=copied.id) as builder:
        builder.finalize(recursive_depth=None)
    assert (
        builder.resource.children["child"].children["grandchild"].status.value
        == "ACTIVE"
    )
    source = scoped.build_resource(resource_id=root.id).resource
    # Copying already activates its source root; finalizing the copy must not
    # activate source descendants or increment the source revision again.
    assert source.status.value == "ACTIVE"
    assert source.revision == 2
    assert source.children["child"].status.value == "MUTABLE"
    assert source.children["child"].revision == 1


def test_resource_recursive_finalization_is_one_remote_lifecycle_request(
    rest_loopback_client,
):
    scoped, root = _seed_finalization_tree(rest_loopback_client)
    writer = scoped.connection_state.backend.writer
    http_client = writer._transport._client
    requests = []

    def record(request):
        if "/api/v1/lifecycle/" in request.url.path:
            requests.append(request)

    builder = scoped.build_resource(resource_id=root.id)
    http_client.event_hooks["request"].append(record)
    try:
        with builder:
            builder.finalize(recursive_depth=None)
    finally:
        http_client.event_hooks["request"].remove(record)
    assert len(requests) == 1
    assert (
        builder.resource.children["child"].children["grandchild"].status.value
        == "ACTIVE"
    )


@pytest.mark.parametrize("depth", [-1, True, False, 1.5, "2"])
def test_resource_finalize_rejects_invalid_depth_before_mutation(command_client, depth):
    scoped, root = _seed_finalization_tree(command_client)
    with scoped.build_resource(resource_id=root.id) as builder:
        with pytest.raises(ValueError):
            builder.finalize(recursive_depth=depth)
        assert builder.changes().lifecycle is None


@pytest.mark.parametrize("well_count", [12, 96], ids=["12-wells", "96-wells"])
def test_two_transfer_plate_workflow_has_local_remote_parity(
    command_client, well_count
):
    scoped = seed_command_namespace(command_client)
    inputs = setup_plate_workflow(scoped, well_count)
    result = record_loaded_plate(scoped, inputs)
    plate = scoped.get_resource("Recorded plate", "Loaded plate", expand=True)
    run = (
        scoped.query_maker().process_runs(load="eager").filter(id=result.run_id).first()
    )
    assert plate.id == result.plate_id
    assert plate.status.value == run.status.value == "ACTIVE"
    assert len(plate.children) == well_count
    assert len({child.template.id for child in plate.children.values()}) == well_count
    parent = run.steps["Transfer"]
    assert len(parent.children) == 2
    assert run.assigned_resources["plate"].resource.id == plate.id
    assert run.assigned_resources["group"].resource.id == inputs.group_id
    assert {child.resources["source"].id for child in parent.children.values()} == set(
        inputs.source_ids
    )
    for child in parent.children.values():
        destination = child.resources["destination"]
        assert destination.id == plate.children[child.name].id
        assert child.parent_id == parent.id and child.process_run_id == run.id
        assert child.parameters["Transfer details"].values["Volume"].value == 10.0
        assert child.parameters["Transfer details"].values["Volume"].unit == "uL"
        mass = destination.properties["Measurements"].values["Mass"]
        assert mass.value in {2.5, 3.5} and mass.unit == "mg"
        assert mass.metadata_json["source_id"] == str(child.resources["source"].id)
        assert destination.properties["Measurements"].values["Readings"].value == [
            1,
            1,
            2,
        ]
        assert (
            destination.properties["Identity"].values["Note"].value == "synthetic-batch"
        )
    untouched = next(
        child for child in plate.children.values() if child.name not in parent.children
    )
    assert untouched.properties["Measurements"].values["Mass"].value is None


def test_direct_adapter_replays_original_snapshot_after_update(command_client):
    from dataclasses import replace

    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(
        name="Replay sample", type_names=["sample"]
    ) as builder:
        builder.add_properties(
            {"Measurements": [{"name": "Dose", "type": "int", "default": 1}]}
        )
    writer = scoped.connection_state.backend.writer
    context = replace(build_local_command_context(), idempotency_key=str(uuid4()))
    command = CreateResource(
        namespace_path=scoped.namespace_path,
        name="original",
        template_id=builder.template.id,
    )
    original = writer.execute(command, context)
    snapshot = original.model_dump(mode="json")
    updated = writer.execute(
        UpdateResource(
            resource_id=original.id, expected_revision=original.revision, name="later"
        ),
        replace(context, idempotency_key=str(uuid4())),
    )
    assert updated.name == "later"
    replay = writer.execute(command, context)
    assert replay.model_dump(mode="json") == snapshot
    assert replay is not original


@pytest.mark.parametrize("surface", ["client", "adapter"])
def test_local_first_workflow_acceptance(command_client, surface):
    from dataclasses import replace

    from recap.adapter.local import LocalBackend

    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(
        name="Acceptance plate", type_names=["container"]
    ) as template:
        template.finalize()
    with scoped.build_resource_template(
        name="Acceptance sample", type_names=["sample"]
    ) as template:
        template.add_properties(
            {
                "Measurements": [
                    {
                        "name": "Dose",
                        "type": "int",
                        "default": None,
                        "unit": "uL",
                        "metadata": {"min": 0, "max": 10},
                    },
                    {"name": "Readings", "type": "array", "default": [1, 2, 1]},
                ]
            }
        )
        template.finalize()
    with scoped.build_resource("acceptance-plate", "Acceptance plate") as builder:
        builder.add_child("well", "Acceptance sample")
        builder.finalize()
    source_plate = builder.resource
    plate_id = source_plate.id
    with scoped.build_process_template("Acceptance measurement", "1.0") as template:
        template.add_resource_slot("plate", "container", Direction.input)
        template.add_step("Collect").add_parameters(
            {
                "Exposure": [
                    {
                        "name": "Dwell",
                        "type": "int",
                        "default": 1,
                        "unit": "s",
                        "metadata": {"min": 0, "max": 10},
                    },
                ]
            }
        ).bind_slot("input", "plate").close_step()
        template.finalize()
    with scoped.build_process_run(
        "acceptance-run", "shared workflow", "Acceptance measurement", "1.0"
    ) as builder:
        builder.assign_resource("plate", source_plate)
        params = builder.get_params("Collect")
        params.exposure.dwell = 7
        builder.set_params(params)
        builder.finalize()
    run_id = builder.process_run.id
    backend = scoped.connection_state.backend
    backend.identity_map.clear()
    reader = backend if surface == "client" else backend.reader

    def query(schema, entity_id, **loading):
        return reader.query(
            schema,
            QuerySpec(filters={"id": entity_id}, **loading),
            namespace_path=scoped.namespace_path,
        )

    partial = query(ResourceSchema, plate_id, load_mode="none", on_unloaded="raise")[0]
    assert not partial.is_loaded("children")
    plate = query(ResourceSchema, plate_id, load_mode="eager", on_unloaded="raise")[0]
    assert (plate is partial) == (surface == "client")
    sample = plate.children["well"]
    assert sample.properties.measurements.dose.value is None
    assert sample.properties.measurements.dose.unit == "uL"
    assert sample.properties.measurements.readings.value == [1, 2, 1]
    run = query(ProcessRunSchema, run_id, preloads=("steps.parameters", "resources"))[0]
    step = run.steps["Collect"]
    assigned = run.assigned_resources["plate"].resource
    assert step.resources["input"] is assigned
    assert (assigned is plate) == (surface == "client")
    assert step.parameters.exposure.dwell.value == 7
    assert step.parameters.exposure.dwell.unit == "s"

    if isinstance(backend.reader, LocalBackend):
        direct = backend.reader.get_resource(
            scoped.namespace_context.id,
            "acceptance-plate",
            "Acceptance plate",
            expand=True,
        )
        assert direct.id == plate_id and direct is not plate
        assert direct.children["well"].properties.measurements.readings.value == [
            1,
            2,
            1,
        ]
        steps = backend.reader.get_steps(run)
        assert backend.reader.get_params(steps[0]).exposure.dwell.value == 7

    context = replace(build_local_command_context(), idempotency_key=str(uuid4()))
    copy_command = CopyResource(
        source_resource_id=plate_id,
        destination_namespace_path=scoped.namespace_path,
        options=ResourceCopyOptions(name="working-plate"),
    )
    copied = backend.writer.execute(copy_command, context)
    assert copied.id != plate_id
    assert copied.copied_from_id == plate_id
    assert copied.children["well"].id != sample.id
    assert copied.children["well"].properties.measurements.readings.value == [1, 2, 1]
    updated = backend.writer.execute(
        UpdateResource(
            resource_id=copied.id,
            expected_revision=copied.revision,
            name="working-plate-updated",
        ),
        replace(context, idempotency_key=str(uuid4())),
    )
    assert updated.id == copied.id and updated.revision == copied.revision + 1
    with pytest.raises(RecapConflictError):
        backend.writer.execute(
            UpdateResource(
                resource_id=copied.id,
                expected_revision=copied.revision,
                name="stale-write",
            ),
            replace(context, idempotency_key=str(uuid4())),
        )
    replay = backend.writer.execute(copy_command, context)
    assert replay.id == copied.id
    assert replay.name == "working-plate" and replay.revision == copied.revision
    assert (
        query(ResourceSchema, copied.id, include_mutable=True)[0].name
        == "working-plate-updated"
    )
    assert query(ResourceSchema, plate_id)[0].name == "acceptance-plate"
    archived = backend.writer.execute(
        SetLifecycleStatus(
            object_type="process_run",
            object_id=run_id,
            expected_revision=run.revision,
            status="ARCHIVED",
        ),
        replace(context, idempotency_key=str(uuid4())),
    )
    assert archived.status.value == "ARCHIVED"
    assert query(ProcessRunSchema, run_id) == []
    assert (
        query(ProcessRunSchema, run_id, include_archived=True)[0].status.value
        == "ARCHIVED"
    )


def test_overlapping_trees_and_assignments_preserve_generated_properties(
    command_client,
):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(name="Overlap plate", type_names=["plate"]):
        pass
    for index in range(2):
        with scoped.build_resource_template(
            name=f"Overlap well {index}", type_names=["well"]
        ) as template:
            template.add_properties(
                {
                    "Measurements": [
                        {
                            "name": "Dose",
                            "type": "int",
                            "default": None,
                            "unit": "uL",
                            "metadata": {"min": 0, "max": 10},
                        },
                        {"name": "Label", "type": "str", "default": f"well-{index}"},
                        {"name": "Readings", "type": "array", "default": [index]},
                    ]
                }
            )
    with scoped.build_resource("plate", "Overlap plate") as plate_builder:
        for index in range(2):
            plate_builder.add_child(f"well-{index}", f"Overlap well {index}")
    with plate_builder:
        plate_builder.finalize()
    for child in plate_builder.resource.children.values():
        with scoped.build_resource(resource_id=child.id) as child_builder:
            child_builder.finalize()
    with scoped.build_process_template("Overlap measurement", "1.0") as template:
        template.add_resource_slot("plate", "plate", Direction.input)
        template.add_resource_slot("well", "well", Direction.input)
    plate = plate_builder.resource
    with scoped.build_process_run(
        "overlap-run", "", "Overlap measurement", "1.0"
    ) as run_builder:
        run_builder.assign_resource("plate", plate)
        run_builder.assign_resource("well", plate.children["well-0"])
    with run_builder:
        run_builder.finalize()

    maker = scoped.query_maker()
    tree_query = maker.resources(load="eager").filter(id=plate.id)
    tree = tree_query.first()
    snapshots = {}
    for name, child in tree.children.items():
        group = child.properties.measurements
        snapshots[name] = (
            child,
            child.properties,
            group,
            group.values,
            group.values.dose,
        )

    def assert_child(child):
        original, properties, group, values, dose = snapshots[child.name]
        assert child is original
        assert child.properties is properties
        assert type(child.properties) is type(properties)
        assert child.properties.measurements is group
        assert child.properties.measurements.values is values
        assert group.values.dose is dose
        assert dose.value is None
        assert dose.unit == "uL"
        assert group.values.label.value == child.name
        assert group.values.readings.value == [int(child.name[-1])]
        assert set(type(properties).model_fields) == {"measurements"}
        assert set(type(values).model_fields) == {"dose", "label", "readings"}

    for _ in range(2):
        run = (
            maker.process_runs(load="eager")
            .filter(id=run_builder.process_run.id)
            .first()
        )
        assigned_plate = run.assigned_resources["plate"].resource
        assert assigned_plate is tree
        assert_child(run.assigned_resources["well"].resource)
        for child in assigned_plate.children.values():
            assert_child(child)
        partial = maker.resources().filter(id=plate.id).first()
        assert partial is tree
        repeated = tree_query.all()
        assert repeated == [tree]
        for child in repeated[0].children.values():
            assert_child(child)
        wells = [
            resource
            for resource in maker.resources(load="eager").all()
            if resource.id != tree.id
        ]
        for resource in wells:
            assert_child(resource)


@pytest.mark.parametrize("kind", ["resource", "process"])
@pytest.mark.parametrize("null_default", [False, True], ids=["clear", "default"])
def test_null_values_round_trip_save_query_reopen(
    command_client, tmp_path, kind, null_default
):
    scoped = seed_command_namespace(command_client)
    defaults = {
        "int": 0,
        "float": 0.0,
        "bool": False,
        "str": "None",
        "datetime": "2024-01-01T00:00:00",
        "array": [],
        "enum": "known",
    }
    definitions = [
        {
            "name": f"value_{value_type}",
            "type": value_type,
            "default": None if null_default else default,
            "unit": "unit",
            "metadata": (
                {"choices": ["known"]}
                if value_type == "enum"
                else {"min": 0, "max": 10}
                if value_type in {"int", "float"}
                else {}
            ),
        }
        for value_type, default in defaults.items()
    ]
    if kind == "resource":
        with scoped.build_resource_template(
            name="Nullable", type_names=["sample"]
        ) as template:
            template.add_properties({"Measurements": definitions})
        group_template = template.template.attribute_group_templates[0]
        with scoped.build_resource("sample", "Nullable") as builder:
            pass
        instance = builder.resource
    else:
        with scoped.build_process_template("Nullable", "1.0") as template:
            (
                template.add_step("Collect")
                .add_parameters({"Measurements": definitions})
                .close_step()
            )
        group_template = template.template.step_templates[
            "Collect"
        ].attribute_group_templates[0]
        with scoped.build_process_run("run", "", "Nullable", "1.0") as builder:
            pass
        instance = builder.get_model(update=True)

    if null_default:
        assert all(
            attribute.default_value is None
            for attribute in group_template.attribute_templates
        )

    def values_of(model):
        return (
            model.properties["Measurements"].values
            if kind == "resource"
            else model.steps["Collect"].parameters["Measurements"].values
        )

    if not null_default:
        with builder:
            model = (
                builder.get_model()
                if kind == "resource"
                else builder.get_params("Collect")
            )
            values = (
                values_of(model) if kind == "resource" else model["Measurements"].values
            )
            for definition in definitions:
                attribute = getattr(values, definition["name"])
                assert attribute.value is not None
                attribute.value = None
                attribute.unit = "override"
            if kind == "resource":
                builder.set_model(model)
            else:
                builder.set_params(model)
        instance = builder.resource if kind == "resource" else builder.process_run

    def assert_nulls(model):
        assert model.id == instance.id
        for definition in definitions:
            attribute = getattr(values_of(model), definition["name"])
            assert attribute.value is None
            assert attribute.unit == ("unit" if null_default else "override")

    assert_nulls(instance)
    with builder:
        builder.finalize()

    def query(client):
        maker = client.namespace("beamline/amx").query_maker()
        family = (
            maker.resources(load="eager")
            if kind == "resource"
            else maker.process_runs(load="eager")
        )
        results = family.filter(id=instance.id).all()
        assert len(results) == 1
        return results[0]

    first = query(command_client)
    assert_nulls(first)
    second = query(command_client)
    assert_nulls(second)
    assert second is first

    command_client.close()
    db_path = tmp_path / (
        "local-commands.db"
        if (tmp_path / "local-commands.db").exists()
        else "rest-loopback.db"
    )
    with RecapClient.from_sqlite(db_path) as reopened:
        assert_nulls(query(reopened))


def make_template_builder(client, kind, name="Deferred"):
    scoped = seed_command_namespace(client)
    if kind == "process":
        return scoped.build_process_template(name, "1.0")
    return scoped.build_resource_template(name=name, type_names=["sample"])


def make_persisted_template_builder(client, kind):
    builder = make_template_builder(client, kind, name=f"Persisted-{kind}")
    with builder:
        pass
    return builder


def template_exists(client, kind, template_id):
    schema = ProcessTemplateSchema if kind == "process" else ResourceTemplateSchema
    return bool(
        client.connection_state.backend.query(
            schema,
            QuerySpec(filters={"id": template_id}, include_mutable=True),
            namespace_path="beamline/amx",
        )
    )


def test_resource_template_lifecycle_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(
        name="Sample", type_names=["sample"]
    ) as builder:
        pass

    with builder:
        builder.finalize()
    assert builder.template.status.value == "ACTIVE"
    with builder:
        builder.archive()
    assert builder.template.status.value == "ARCHIVED"


@pytest.mark.parametrize("kind", ["process", "resource"])
def test_template_changes_are_local_until_clean_context_exit(command_client, kind):
    builder = make_template_builder(command_client, kind)
    if kind == "process":
        builder.add_step("Collect")
    else:
        builder.prop_group("meta").add_attribute("code", "str", "", "").close_group()
    assert builder.changes().fields
    assert not template_exists(command_client, kind, builder.template.id)
    with builder:
        pass
    assert template_exists(command_client, kind, builder.template.id)


@pytest.mark.parametrize("kind", ["process", "resource"])
def test_template_finalization_is_deferred_until_clean_exit(command_client, kind):
    builder = make_persisted_template_builder(command_client, kind)
    with builder:
        builder.finalize()
        assert builder.changes().lifecycle.value == "ACTIVE"
        assert builder.template.status.value == "MUTABLE"
    assert builder.template.status.value == "ACTIVE"


@pytest.mark.parametrize("kind", ["process", "resource"])
def test_template_nested_context_commits_once_and_exception_can_retry(
    command_client, kind
):
    builder = make_template_builder(
        client=command_client, kind=kind, name=f"Nested-{kind}"
    )
    if kind == "process":
        builder.add_step("Collect")
    else:
        builder.prop_group("meta").add_attribute("code", "str", "", "").close_group()
    with builder:  # noqa
        with builder:
            pass
    revision = builder.template.revision
    with pytest.raises(RuntimeError):  # noqa
        with builder:
            builder.finalize()
            raise RuntimeError("retry")
    assert builder.template.status.value == "MUTABLE"
    with builder:
        pass
    assert builder.template.status.value == "ACTIVE"
    assert builder.template.revision == revision + 1


def test_new_builders_keep_provisional_ids_after_commit(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("ID PT", "1.0") as process_template:
        process_template_id = process_template.template.id
    assert process_template.template.id == process_template_id

    with scoped.build_resource_template(
        name="ID RT", type_names=["sample"]
    ) as resource_template:
        resource_template_id = resource_template.template.id
    assert resource_template.template.id == resource_template_id

    process_run = scoped.build_process_run("ID run", "", "ID PT", "1.0")
    process_run_id = process_run.process_run.id
    with process_run:
        pass
    assert process_run.process_run.id == process_run_id

    resource = scoped.build_resource("ID resource", "ID RT")
    resource_id = resource.resource.id
    with resource:
        pass
    assert resource.resource.id == resource_id


def test_namespace_update_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)

    updated = scoped.update_namespace(metadata={"beamline": "AMX"})

    assert updated.metadata == {"beamline": "AMX"}
    assert updated.revision == 2


def test_resource_template_load_update_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(
        name="Sample", type_names=["sample"]
    ) as created:
        pass

    with scoped.build_resource_template(
        resource_template_id=created.template.id
    ) as loaded:
        loaded.prop_group("details").add_attribute(
            "batch", "str", "", "B-1"
        ).close_group()

    assert (
        loaded.template.attribute_group_templates[0]
        .attribute_templates[0]
        .default_value
        == "B-1"
    )
    assert loaded.template.revision == 2


def test_resource_update_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(
        name="Sample", type_names=["sample"]
    ) as template:
        template.prop_group("details").add_attribute(
            "serial", "str", "", "old"
        ).close_group()
    resource = scoped.create_resource("sample-1", "Sample")

    with scoped.build_resource(resource_id=resource.id) as builder:
        assert builder.resource.id == resource.id
        model = builder.get_model()
        model.properties.details.values.serial.value = "new"
        builder.set_model(model)

    assert builder.resource.properties.details.values.serial.value == "new"
    assert builder.resource.revision == 2


def test_resource_copy_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(name="Sample", type_names=["sample"]):
        pass
    source = scoped.create_resource("sample-1", "Sample")

    copied = scoped.copy_resource(source.id)

    assert copied.id != source.id
    assert copied.template.id == source.template.id


def test_resource_copy_as_child_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(name="Group", type_names=["group"]):
        pass
    with scoped.build_resource_template(
        name="Sample", type_names=["sample"]
    ) as template:
        template.add_properties(
            {"Measurements": [{"name": "Readings", "type": "array", "default": []}]}
        )
    group = scoped.create_resource("group-1", "Group")
    source = scoped.create_resource("sample-1", "Sample")
    with scoped.build_resource(resource_id=source.id) as source_builder:
        source_child_builder = source_builder.add_child("sample-child", "Sample")
    source_child = source_child_builder.resource
    with scoped.build_resource(resource_id=source_child.id) as child_builder:
        value = child_builder.resource.properties["Measurements"].values["Readings"]
        value.value = [3, {"nested": [4]}]
        value.unit = "mV"
        value.metadata_json = {"tags": ["source"]}
    source_child = child_builder.resource

    with scoped.build_resource(resource_id=group.id) as builder:
        copied = builder.add_child(source)

    assert copied.resource.id != source.id
    assert copied.resource.copied_from_id == source.id
    copied_descendant = copied.resource.children["sample-child"]
    assert copied_descendant.id != source_child.id
    assert copied_descendant.copied_from_id is None
    with scoped.build_resource(resource_id=group.id) as loader:
        refreshed = loader.get_model(update=True)
    assert refreshed.children["sample-1"].id == copied.resource.id
    assert refreshed.children["sample-1"].copied_from_id == source.id
    refreshed_descendant = refreshed.children["sample-1"].children["sample-child"]
    source_property = source_child.properties["Measurements"]
    for descendant in (copied_descendant, refreshed_descendant):
        prop = descendant.properties["Measurements"]
        value = prop.values["Readings"]
        assert prop.id is not None and prop.id != source_property.id
        assert value.value == [3, {"nested": [4]}]
        assert value.unit == "mV"
        assert value.metadata_json == {"tags": ["source"]}
    assert refreshed_descendant.properties["Measurements"].id == (
        copied_descendant.properties["Measurements"].id
    )


def test_resource_lifecycle_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(name="Sample", type_names=["sample"]):
        pass
    resource = scoped.create_resource("sample-1", "Sample")

    with scoped.build_resource(resource_id=resource.id) as builder:
        builder.finalize()
    assert builder.resource.status.value == "ACTIVE"
    with builder:
        builder.archive()
    assert builder.resource.status.value == "ARCHIVED"


def test_process_template_create_load_update_lifecycle_has_local_remote_parity(
    command_client,
):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Measure", "1.0") as created:
        created.add_step("Collect").close_step()

    with scoped.build_process_template(
        process_template_id=created.template.id
    ) as loaded:
        loaded.add_step("Analyze").close_step()

    assert loaded.template.revision == 2
    assert {step.name for step in loaded.template.step_templates.values()} == {
        "Collect",
        "Analyze",
    }
    with loaded:
        loaded.finalize()
    assert loaded.template.status.value == "ACTIVE"
    with loaded:
        loaded.archive()
    assert loaded.template.status.value == "ARCHIVED"


def test_process_run_create_load_update_lifecycle_has_local_remote_parity(
    command_client,
):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Measure", "1.0") as template:
        (
            template.add_step("Mix")
            .param_group("Inputs")
            .add_attribute("Voltage", "int", "", 0)
            .close_group()
            .close_step()
        )

    with scoped.build_process_run(
        name="run-1",
        description="initial",
        template_name="Measure",
        version="1.0",
    ) as created:
        run_id = created.process_run.id

    with scoped.build_process_run(process_run_id=run_id) as loaded:
        model = loaded.get_model()
        model.description = "updated"
        loaded.set_model(model)

    assert loaded.process_run.description == "updated"
    assert loaded.process_run.revision == 2
    with loaded:
        loaded.finalize()
    assert loaded.process_run.status.value == "ACTIVE"
    with loaded:
        loaded.archive()
    assert loaded.process_run.status.value == "ARCHIVED"


def test_stale_resource_write_preserves_first_mutation(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(name="Sample", type_names=["sample"]):
        pass
    resource = scoped.create_resource("sample-1", "Sample")

    first = scoped.build_resource(resource_id=resource.id)
    second = scoped.build_resource(resource_id=resource.id)
    first_model = first.get_model()
    first_model.name = "first"
    first.set_model(first_model)
    with first:
        pass

    second_model = second.get_model()
    second_model.name = "second"
    second.set_model(second_model)
    with pytest.raises(RecapConflictError):  # noqa
        with second:
            pass

    assert second.resource.name == "second"
    assert second.changes().fields["name"] == "second"

    with scoped.build_resource(resource_id=resource.id) as persisted:
        assert persisted.resource.name == "first"


def test_remote_writes_are_visible_to_rest_queries(tmp_path):
    db_path = tmp_path / "remote.db"
    api_key = "remote-secret"
    app_client = TestClient(create_app(db_path, api_key=api_key))

    def request(_client, method, url, **kwargs):
        path = url.removeprefix("http://recap.test")
        response = app_client.request(method, path, **kwargs)
        return response

    with (
        patch.object(httpx2.Client, "request", request),
        RecapClient.from_url("http://recap.test", api_key=api_key) as remote,
    ):
        remote.create_namespace("beamline")
        remote.create_namespace("beamline/amx", metadata={"beamline": "amx"})
        namespace = remote.namespace("beamline/amx")

        with namespace.build_resource_template(name="Sample", type_names=["sample"]):
            pass
        with namespace.build_process_template("Measure", "1.0"):
            pass
        resource = namespace.create_resource("S-001", "Sample")
        copied = namespace.copy_resource(
            resource.id,
            ResourceCopyOptions(name="S-001-copy"),
        )
        with namespace.build_resource(resource_id=copied.id) as copied_builder:
            copied_builder.finalize()
        with namespace.build_process_run(
            name="run-001",
            description="remote run",
            template_name="Measure",
            version="1.0",
        ) as process_run_builder:
            process_run = process_run_builder.process_run
            process_run_builder.finalize()

        assert namespace.namespace_path == "beamline/amx"
        assert copied.name == "S-001-copy"
        assert process_run.name == "run-001"
        assert [item.name for item in namespace.query_maker().resources().all()] == [
            "S-001",
            "S-001-copy",
        ]
        assert "Sample" in [
            item.name for item in namespace.query_maker().resource_templates().all()
        ]
        assert "Measure" in [
            item.name for item in namespace.query_maker().process_templates().all()
        ]
        assert [item.name for item in namespace.query_maker().process_runs().all()] == [
            "run-001"
        ]


def test_scoped_remote_public_builders_use_namespace_routes(tmp_path):
    db_path = tmp_path / "remote-builders.db"
    api_key = "remote-secret"
    app_client = TestClient(create_app(db_path, api_key=api_key))
    request_paths = []
    template_entity = None

    def request(_client, method, url, **kwargs):
        nonlocal template_entity
        path = url.removeprefix("http://recap.test")
        request_paths.append((method, path))
        response = app_client.request(method, path, **kwargs)
        if path == "/api/v1/resource-templates/beamline/amx":
            template_entity = response.json()
        return response

    with (
        patch.object(httpx2.Client, "request", request),
        RecapClient.from_url("http://recap.test", api_key=api_key) as remote,
    ):
        remote.create_namespace("beamline")
        remote.create_namespace("beamline/amx")
        namespace = remote.namespace("beamline/amx")

        with namespace.build_resource_template(name="Sample", type_names=["sample"]):
            pass

        with namespace.build_resource("S-001", "Sample") as resource_builder:
            resource_id = resource_builder.resource.id

        assert resource_id
        assert ("POST", "/api/v1/resource-templates/beamline/amx") in request_paths
        assert ("POST", "/api/v1/resources/beamline/amx") in request_paths

        namespace.close()


def test_scoped_remote_create_resource_uses_namespace_route(tmp_path):
    db_path = tmp_path / "remote-create-resource.db"
    api_key = "remote-secret"
    app_client = TestClient(create_app(db_path, api_key=api_key))
    request_paths = []
    template_entity = None

    def request(_client, method, url, **kwargs):
        nonlocal template_entity
        path = url.removeprefix("http://recap.test")
        request_paths.append((method, path))
        response = app_client.request(method, path, **kwargs)
        if path == "/api/v1/resource-templates/beamline/amx":
            template_entity = response.json()
        return response

    with (
        patch.object(httpx2.Client, "request", request),
        RecapClient.from_url("http://recap.test", api_key=api_key) as remote,
    ):
        remote.create_namespace("beamline")
        remote.create_namespace("beamline/amx")
        namespace = remote.namespace("beamline/amx")
        with namespace.build_resource_template(name="Sample", type_names=["sample"]):
            pass

        resource = namespace.create_resource("S-001", "Sample")
        query_paths = []

        def query(_adapter, schema, spec, *, namespace_path):
            query_paths.append(namespace_path)
            return original_query(_adapter, schema, spec, namespace_path=namespace_path)

        original_query = RESTAdapter.query_batch
        with (
            patch.object(RESTAdapter, "query_batch", query),
            namespace.build_resource(resource_id=resource.id) as builder,
        ):
            assert builder.resource.id == resource.id
        assert query_paths == ["beamline/amx"]

        assert resource.name == "S-001"
        assert ("POST", "/api/v1/resources/beamline/amx") in request_paths
        namespace.close()


def test_remote_resource_builder_reports_missing_template_without_lookup(tmp_path):
    db_path = tmp_path / "remote-missing-template.db"
    api_key = "remote-secret"
    app_client = TestClient(create_app(db_path, api_key=api_key))

    def request(_client, method, url, **kwargs):
        path = url.removeprefix("http://recap.test")
        return app_client.request(method, path, **kwargs)

    with (
        patch.object(httpx2.Client, "request", request),
        patch.object(RESTAdapter, "query", return_value=[]),
        RecapClient.from_url("http://recap.test", api_key=api_key) as remote,
    ):
        remote.create_namespace("beamline")
        remote.create_namespace("beamline/amx")
        namespace = remote.namespace("beamline/amx")

        with pytest.raises(
            RecapNotFoundError,
            match="Resource template 'Missing' version '1.0' not found",
        ):
            namespace.build_resource("S-001", "Missing")

        namespace.close()


def test_remote_namespace_write_rejects_invalid_api_key(tmp_path, monkeypatch):
    with TestClient(
        create_app(tmp_path / "auth.db", api_key="correct-key")
    ) as app_client:

        def request(_client, method, url, **kwargs):
            response = app_client.request(
                method, url.removeprefix("http://recap.test"), **kwargs
            )
            request = httpx2.Request(method, url, headers=kwargs.get("headers"))
            return httpx2.Response(
                response.status_code,
                headers=response.headers,
                content=response.content,
                request=request,
            )

        monkeypatch.setattr(
            httpx2.Client,
            "request",
            request,
        )
        with (
            patch.object(
                RESTAdapter,
                "get_namespace_context",
                return_value=NamespaceContext(id=uuid4(), path=""),
            ),
            RecapClient.from_url("http://recap.test", api_key="wrong-key") as client,
            pytest.raises(RecapAuthenticationError) as caught,
        ):
            client.create_namespace("beamline")

    assert caught.value.status_code == 401
    assert "wrong-key" not in str(caught.value)


def test_resource_in_place_edit_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_resource_template(
        name="Sample", type_names=["sample"]
    ) as template:
        template.prop_group("details").add_attribute(
            "serial", "str", "", "old"
        ).close_group()
    resource = scoped.create_resource("sample-1", "Sample")
    with scoped.build_resource(resource_id=resource.id) as builder:
        builder.finalize()
    active_revision = builder.resource.revision

    with scoped.build_resource(resource_id=resource.id, in_place=True) as builder:
        model = builder.get_model()
        model.properties.details.values.serial.value = "new"
        builder.set_model(model)

    assert builder.resource.id == resource.id
    assert builder.resource.status.value == "ACTIVE"
    assert builder.resource.revision == active_revision + 1
    assert builder.resource.properties.details.values.serial.value == "new"


def test_process_run_in_place_edit_has_local_remote_parity(command_client):
    scoped = seed_command_namespace(command_client)
    with scoped.build_process_template("Measure", "1.0"):
        pass
    with scoped.build_process_run("run-1", "original", "Measure", "1.0") as builder:
        builder.finalize()
    run = builder.process_run

    with scoped.build_process_run(process_run_id=run.id, in_place=True) as builder:
        model = builder.get_model()
        model.description = "corrected"
        builder.set_model(model)

    assert builder.process_run.id == run.id
    assert builder.process_run.status.value == "ACTIVE"
    assert builder.process_run.description == "corrected"
    assert builder.process_run.revision == run.revision + 1
