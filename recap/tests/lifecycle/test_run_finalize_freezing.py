"""Run finalization freezes owned outputs and inputs without another producer."""

import pytest
from sqlalchemy import event, inspect, select

from recap.db.namespace import Namespace
from recap.db.process import (
    ProcessRun,
    ProcessTemplate,
    ResourceAssignment,
    ResourceSlot,
)
from recap.db.resource import Resource, ResourceTemplate, ResourceType
from recap.db.step import Step, StepTemplate
from recap.dsl.query import QuerySpec
from recap.exceptions import RecapConflictError
from recap.lifecycle import LifecycleStatus
from recap.schemas.resource import ResourceSchema
from recap.utils.general import Direction


def _seed(scoped):
    with scoped.build_resource_template(name="Thing", type_names=["thing"]):
        pass
    with scoped.build_resource_template(name="Plate", type_names=["thing"]) as template:
        template.add_child("A01", ["thing"])
    with scoped.build_process_template("Make", "1.0") as template:
        template.add_resource_slot("source", "thing", Direction.input, required=False)
        template.add_resource_slot("product", "thing", Direction.output)


def _scope(client):
    client.create_namespace("freezing")
    scoped = client.namespace("freezing")
    _seed(scoped)
    return scoped


def _status(scoped, resource_id):
    with scoped.build_resource(resource_id=resource_id) as builder:
        return builder.resource.status


def _archived_status(scoped, resource_id):
    # Builders intentionally hide archived resources; use the explicit read opt-in.
    return scoped.connection_state.backend.query(
        ResourceSchema,
        QuerySpec(filters={"id": resource_id}, include_archived=True),
        namespace_path=scoped.namespace_path,
    )[0].status


def _run(scoped, name, *, source=None, product=None, finalize=False):
    with scoped.build_process_run(name, "", "Make", "1.0") as builder:
        if source is not None:
            builder.assign_resource("source", source)
        if product is not None:
            builder.assign_resource("product", product)
        if finalize:
            builder.finalize()
    return builder.process_run


def test_finalize_freezes_outputs_and_unproduced_inputs(command_client):
    scoped = _scope(command_client)
    hand_made = scoped.create_resource("hand-made", "Thing")
    made = scoped.create_resource("made", "Thing")
    _run(scoped, "make", source=hand_made, product=made, finalize=True)
    assert _status(scoped, hand_made.id) is LifecycleStatus.ACTIVE
    assert _status(scoped, made.id) is LifecycleStatus.ACTIVE


def test_finalize_leaves_an_input_produced_by_an_unfinished_run(command_client):
    scoped = _scope(command_client)
    prepared = scoped.create_resource("prepared", "Thing")
    result = scoped.create_resource("result", "Thing")
    prepare = _run(scoped, "prepare", product=prepared)
    _run(scoped, "measure", source=prepared, product=result, finalize=True)
    assert _status(scoped, prepared.id) is LifecycleStatus.MUTABLE
    assert _status(scoped, result.id) is LifecycleStatus.ACTIVE
    with scoped.build_process_run(process_run_id=prepare.id) as builder:
        builder.finalize()
    assert _status(scoped, prepared.id) is LifecycleStatus.ACTIVE


def test_finalize_leaves_a_child_of_another_runs_output(command_client):
    scoped = _scope(command_client)
    plate = scoped.create_resource("plate", "Plate")
    _run(scoped, "prepare", product=plate)
    _run(scoped, "measure", source=plate.children["A01"], finalize=True)
    assert _status(scoped, plate.id) is LifecycleStatus.MUTABLE


def test_finalize_does_not_treat_a_sibling_output_as_an_input_producer(command_client):
    scoped = _scope(command_client)
    plate = scoped.create_resource("plate", "Plate")
    sibling = scoped.create_resource("sibling", "Thing", parent=plate)
    _run(scoped, "prepare", product=sibling)
    _run(scoped, "measure", source=plate.children["A01"], finalize=True)
    assert _status(scoped, plate.id) is LifecycleStatus.ACTIVE


@pytest.mark.parametrize("archived", [False, True])
def test_in_place_assignment_to_a_finalized_run_follows_the_rule(
    command_client, archived
):
    scoped = _scope(command_client)
    prepared = scoped.create_resource("prepared", "Thing")
    _run(scoped, "prepare", product=prepared, finalize=archived)
    if archived:
        with scoped.build_resource(resource_id=prepared.id) as builder:
            builder.archive()
    measure = _run(scoped, "measure", finalize=True)
    with scoped.build_process_run(process_run_id=measure.id, in_place=True) as builder:
        builder.assign_resource("source", prepared)
    assert builder.process_run.id == measure.id
    status = (
        _archived_status(scoped, prepared.id)
        if archived
        else _status(scoped, prepared.id)
    )
    assert status is (LifecycleStatus.ARCHIVED if archived else LifecycleStatus.MUTABLE)


def test_finalize_accepts_an_archived_input_from_another_run(command_client):
    scoped = _scope(command_client)
    prepared = scoped.create_resource("prepared", "Thing")
    _run(scoped, "prepare", product=prepared, finalize=True)
    with scoped.build_resource(resource_id=prepared.id) as builder:
        builder.archive()
    _run(scoped, "measure", source=prepared, finalize=True)
    assert _archived_status(scoped, prepared.id) is LifecycleStatus.ARCHIVED


def test_finalize_mixed_many_inputs_and_self_output(command_client):
    scoped = _scope(command_client)
    with scoped.build_process_template("Pool", "1.0") as template:
        template.add_resource_slot("sources", "thing", Direction.input, multiple=True)
        template.add_resource_slot("products", "thing", Direction.output, multiple=True)
    produced, unproduced, own = [
        scoped.create_resource(name, "Thing")
        for name in ("produced", "unproduced", "own")
    ]
    _run(scoped, "prepare", product=produced)
    _run(scoped, "other", product=own)
    with scoped.build_process_run("pool", "", "Pool", "1.0") as builder:
        for resource in (produced, unproduced, own):
            builder.assign_resource("sources", resource)
        builder.assign_resource("products", own)
        builder.finalize()
    assert _status(scoped, produced.id) is LifecycleStatus.MUTABLE
    assert _status(scoped, unproduced.id) is LifecycleStatus.ACTIVE
    assert _status(scoped, own.id) is LifecycleStatus.ACTIVE


@pytest.mark.parametrize("slot", ["source", "product"])
def test_in_place_still_rejects_archived_roots_it_would_freeze(command_client, slot):
    scoped = _scope(command_client)
    archived = scoped.create_resource("archived", "Thing")
    with scoped.build_resource(resource_id=archived.id) as builder:
        builder.archive()
    measure = _run(scoped, "measure", finalize=True)
    with (
        pytest.raises(RecapConflictError),
        scoped.build_process_run(process_run_id=measure.id, in_place=True) as builder,
    ):
        builder.assign_resource(slot, archived)


def _orm_runs(session, count=1):
    namespace = Namespace(path="orm-freezing")
    kind = ResourceType(name="thing")
    resource_template = ResourceTemplate(
        name="Thing", namespace=namespace, types=[kind]
    )
    template = ProcessTemplate(name="Make", version="1", namespace=namespace)
    source = ResourceSlot(
        name="source",
        process_template=template,
        resource_type=kind,
        direction=Direction.input,
        multiple=True,
    )
    product = ResourceSlot(
        name="product",
        process_template=template,
        resource_type=kind,
        direction=Direction.output,
        multiple=True,
    )
    session.add_all([resource_template, template])
    session.flush()
    resources = [
        Resource(name=f"input-{index}", template=resource_template, namespace=namespace)
        for index in range(count)
    ]
    consumer = ProcessRun(
        name="consumer", description="", template=template, namespace=namespace
    )
    producer = ProcessRun(
        name="producer", description="", template=template, namespace=namespace
    )
    session.add_all([*resources, consumer, producer])
    session.flush()
    for resource in resources:
        consumer.assign(source, resource)
    session.flush()
    return consumer, producer, resources, source, product


def test_finalize_includes_pending_producer_assignments(db_session):
    consumer, producer, resources, _, product = _orm_runs(db_session)
    producer.assign(product, resources[0])
    consumer.finalize()
    db_session.flush()
    assert resources[0].status is LifecycleStatus.MUTABLE


def test_freezing_distinguishes_pending_runs_without_ids(db_session):
    from recap.db.process import resources_frozen_by

    consumer, producer, resources, source, product = _orm_runs(db_session)
    pending_consumer = ProcessRun(
        name="pending-consumer",
        description="",
        template=consumer.template,
        namespace=consumer.namespace,
    )
    pending_producer = ProcessRun(
        name="pending-producer",
        description="",
        template=producer.template,
        namespace=producer.namespace,
    )
    db_session.add_all([pending_consumer, pending_producer])
    with db_session.no_autoflush:
        pending_consumer.assign(source, resources[0])
        pending_producer.assign(product, resources[0])
        assert pending_consumer.id is None and pending_producer.id is None
        assert resources_frozen_by(db_session, pending_consumer) == []
        assert pending_consumer.id is None and pending_producer.id is None


def test_in_place_addition_does_not_revisit_old_archived_output(command_client):
    scoped = _scope(command_client)
    with scoped.build_process_template("Pool", "1.0") as template:
        template.add_resource_slot("products", "thing", Direction.output, multiple=True)
    old, new = [scoped.create_resource(name, "Thing") for name in ("old", "new")]
    with scoped.build_process_run("pool", "", "Pool", "1.0") as builder:
        builder.assign_resource("products", old)
        builder.finalize()
    run = builder.process_run
    with scoped.build_resource(resource_id=old.id) as builder:
        builder.archive()
    with scoped.build_process_run(process_run_id=run.id, in_place=True) as builder:
        builder.assign_resource("products", new)
    assert _archived_status(scoped, old.id) is LifecycleStatus.ARCHIVED
    assert _status(scoped, new.id) is LifecycleStatus.ACTIVE


@pytest.mark.parametrize(
    "removal",
    [
        "delete",
        "collection",
        "resource",
        "slot",
        "run",
        "resource_id",
        "resource_slot_id",
        "process_run_id",
    ],
)
def test_finalize_ignores_removed_or_changed_producer_assignments(db_session, removal):
    consumer, producer, resources, source, product = _orm_runs(db_session, 2)
    assignment = producer.assign(product, resources[0])
    db_session.flush()
    if removal == "delete":
        db_session.delete(assignment)
    elif removal == "collection":
        producer.assignments.remove(assignment)
    elif removal == "resource":
        assignment.resource = Resource(
            name="replacement",
            template=resources[0].template,
            namespace=resources[0].namespace,
        )
    elif removal == "slot":
        assignment.resource_slot = source
    elif removal == "run":
        assignment.process_run = consumer
    elif removal == "resource_id":
        assignment.resource_id = resources[1].id
    elif removal == "resource_slot_id":
        assignment.resource_slot_id = source.id
    else:
        assignment.process_run_id = consumer.id
    consumer.finalize()
    db_session.flush()
    assert resources[0].status is LifecycleStatus.ACTIVE
    if removal in {"delete", "collection"}:
        assert (
            db_session.scalar(
                select(ResourceAssignment.id).where(
                    ResourceAssignment.id == assignment.id
                )
            )
            is None
        )


def test_finalize_keeps_an_input_mutable_after_transfer_between_other_producers(
    db_session,
):
    from recap.db.process import resources_frozen_by

    consumer, producer, resources, _, product = _orm_runs(db_session)
    other_producer = ProcessRun(
        name="other-producer",
        description="",
        template=producer.template,
        namespace=producer.namespace,
    )
    db_session.add(other_producer)
    assignment = producer.assign(product, resources[0])
    db_session.flush()
    with db_session.no_autoflush:
        producer.assignments.remove(assignment)
        other_producer.assignments.add(assignment)
        frozen_roots = resources_frozen_by(db_session, consumer)
        consumer.finalize()
    db_session.flush()

    assert (
        db_session.scalar(
            select(ResourceAssignment.process_run_id).where(
                ResourceAssignment.id == assignment.id
            )
        )
        == other_producer.id
    )
    assert consumer.status is LifecycleStatus.ACTIVE
    assert (frozen_roots, resources[0].status) == ([], LifecycleStatus.MUTABLE)


def test_step_output_does_not_own_run_input(db_session):
    consumer, producer, resources, _, product = _orm_runs(db_session)
    step_template = StepTemplate(name="step", process_template=producer.template)
    step = Step(name="step", template=step_template, process_run=producer)
    db_session.add_all([step_template, step])
    db_session.flush()
    db_session.add(
        ResourceAssignment(
            process_run=producer,
            step=step,
            resource_slot=product,
            resource=resources[0],
        )
    )
    db_session.flush()
    consumer.finalize()
    db_session.flush()
    assert resources[0].status is LifecycleStatus.ACTIVE


@pytest.mark.performance
@pytest.mark.parametrize("count", [1, 24])
@pytest.mark.parametrize("ancestor_output", [False, True])
def test_freezing_batches_producer_lookup_without_assignment_backlinks(
    db_session, count, ancestor_output, record_property
):
    from recap.db.process import resources_frozen_by

    consumer, producer, resources, _, product = _orm_runs(db_session, count)
    parents = []
    for resource in resources:
        if ancestor_output:
            parent = Resource(
                name=f"parent-{resource.name}",
                template=resource.template,
                namespace=resource.namespace,
            )
            resource.parent = parent
            db_session.add(parent)
            parents.append(parent)
            producer.assign(product, parent)
        else:
            producer.assign(product, resource)
    db_session.flush()
    for resource in [*resources, *parents]:
        db_session.expire(resource, ["parent", "assignments"])
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(db_session.bind, "before_cursor_execute", record)
    try:
        assert resources_frozen_by(db_session, consumer) == []
    finally:
        event.remove(db_session.bind, "before_cursor_execute", record)
    producer_queries = [
        statement for statement in statements if "resource_assignment" in statement
    ]
    record_property("producer_selects", len(producer_queries))
    record_property("total_statements", len(statements))
    assert len(producer_queries) == 1
    assert len(statements) == (3 if ancestor_output else 1)
    assert all(
        "assignments" in inspect(resource).unloaded
        for resource in [*resources, *parents]
    )
