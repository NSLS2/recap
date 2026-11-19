import operator
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload, sessionmaker

from recap.adapter.entity_batch import EntityBatchCollector
from recap.db.assignment_collection import AssignmentCollection
from recap.db.namespace import Namespace
from recap.db.process import (
    ProcessRun,
    ProcessTemplate,
    ResourceAssignment,
    ResourceSlot,
)
from recap.db.resource import Resource, ResourceTemplate, ResourceType
from recap.db.step import Step, StepTemplate
from recap.utils.general import Direction


@pytest.fixture
def backend(apply_migrations, engine):
    SessionLocal = sessionmaker(bind=engine)
    connection = engine.connect()
    transaction = connection.begin()
    session = SessionLocal(bind=connection)
    namespace = Namespace(path=f"process-assignment-{uuid4()}", metadata_json={})
    session.add(namespace)
    session.flush()
    try:
        yield SimpleNamespace(session=session, namespace=namespace)
    finally:
        if transaction.is_active:
            transaction.rollback()
        session.close()
        connection.close()


def test_assign_resource_rejects_slot_from_other_template(backend):
    rt = ResourceType(name="rt")
    pt_run = ProcessTemplate(namespace=backend.namespace, name="PT-run", version="1")
    pt_slot = ProcessTemplate(namespace=backend.namespace, name="PT-slot", version="1")
    slot = ResourceSlot(
        name="slot-x",
        process_template=pt_slot,
        resource_type=rt,
        direction=Direction.input,
    )
    tmpl = ResourceTemplate(namespace=backend.namespace, name="RT", types=[rt])
    res = Resource(namespace=backend.namespace, name="R1", template=tmpl)
    run = ProcessRun(
        namespace=backend.namespace, name="run", description="", template=pt_run
    )

    backend.session.add_all([rt, pt_run, pt_slot, slot, tmpl, res, run])
    backend.session.flush()
    with pytest.raises(ValueError, match="does not belong to process template"):
        run.assign(slot, res)


def _run_with_slot(backend, *, multiple):
    suffix = uuid4()
    resource_type = ResourceType(name=f"type-{suffix}")
    template = ProcessTemplate(
        namespace=backend.namespace, name=f"process-{suffix}", version="1"
    )
    slot = ResourceSlot(
        name="slot",
        process_template=template,
        resource_type=resource_type,
        direction=Direction.input,
        multiple=multiple,
    )
    step_template = StepTemplate(name="step", process_template=template)
    step_template.resource_slots["inputs"] = slot
    resource_template = ResourceTemplate(
        namespace=backend.namespace,
        name=f"resource-template-{suffix}",
        types=[resource_type],
    )
    first, second = (
        Resource(
            namespace=backend.namespace,
            name=f"{name}-{suffix}",
            template=resource_template,
        )
        for name in ("first", "second")
    )
    run = ProcessRun(
        namespace=backend.namespace,
        name=f"run-{suffix}",
        description="",
        template=template,
    )
    backend.session.add_all([run, first, second])
    backend.session.flush()
    return run, slot, first, second


def test_many_slot_accepts_several_resources(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    run.assign(slot, first)
    run.assign(slot, second)
    assert [row.resource for row in run.assignments_for(slot)] == [first, second]
    assert list(run.assignments) == [slot]
    assert list(run.assignments[slot]) == run.assignments_for(slot)


def test_assigning_the_same_resource_twice_keeps_one_row(backend):
    run, slot, first, _ = _run_with_slot(backend, multiple=True)
    assert run.assign(slot, first) is run.assign(slot, first)
    assert len(run.assignments_for(slot)) == 1


def test_single_slot_rejects_a_second_resource(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=False)
    run.assign(slot, first)
    with pytest.raises(ValueError, match="already occupied"):
        run.assign(slot, second)
    assert len(run.assignments[slot]) == 1


@pytest.mark.parametrize("multiple", [False, True])
def test_assignment_groups_survive_eager_loading_and_reload(backend, multiple):
    run, slot, first, second = _run_with_slot(backend, multiple=multiple)
    rows = [run.assign(slot, first)]
    if multiple:
        rows.append(run.assign(slot, second))
    root = next(iter(run.steps.values()))
    assert list(root.assignments) == [slot]
    assert list(run.assignments[slot]) == rows
    assert len(root.assignments[slot]) == len(rows)
    backend.session.flush()
    row_ids = {row.id for row in rows}
    backend.session.expire_all()
    loaded = backend.session.scalar(
        select(ProcessRun)
        .where(ProcessRun.id == run.id)
        .options(
            selectinload(ProcessRun.assignments),
            selectinload(ProcessRun.steps).selectinload(Step.assignments),
        )
    )
    assert list(loaded.assignments) == [slot]
    assert {row.id for row in loaded.assignments[slot]} == row_ids
    assert len(next(iter(loaded.steps.values())).assignments[slot]) == len(rows)


def test_group_mutations_track_backlinks_and_delete_orphans(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    run.assign(slot, first)
    root = next(iter(run.steps.values()))
    added = ResourceAssignment(resource_slot=slot, resource=second)
    run.assignments[slot].append(added)
    assert added.process_run is run
    mirrored = ResourceAssignment(process_run=run, resource_slot=slot, resource=second)
    root.assignments[slot].append(mirrored)
    assert mirrored.step is root
    backend.session.flush()
    added_id, mirrored_id = added.id, mirrored.id
    run.assignments[slot].remove(added)
    root.assignments[slot].remove(mirrored)
    assert added.process_run is None
    assert mirrored.step is None
    backend.session.flush()
    assert backend.session.get(ResourceAssignment, added_id) is None
    assert backend.session.get(ResourceAssignment, mirrored_id) is None
    remaining_ids = [row.id for row in run.assignments[slot]]
    remaining_ids += [row.id for row in root.assignments[slot]]
    run.assignments[slot].clear()
    del root.assignments[slot]
    assert slot not in run.assignments
    assert slot not in root.assignments
    assert run.assignments_for(slot) == []
    assert root.assignments_for(slot.id) == []
    backend.session.flush()
    assert all(
        backend.session.get(ResourceAssignment, key) is None for key in remaining_ids
    )


def test_group_replacement_tracks_individual_rows(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    original = run.assign(slot, first)
    backend.session.flush()
    original_id = original.id
    replacement = ResourceAssignment(resource_slot=slot, resource=second)
    run.assignments = {slot: [replacement]}
    assert replacement.process_run is run
    assert original.process_run is None
    backend.session.flush()
    assert backend.session.get(ResourceAssignment, original_id) is None
    run.assignments[slot] = []
    assert slot not in run.assignments


@pytest.mark.parametrize("owner_kind", ["run", "step"])
@pytest.mark.parametrize("detach", ["replace", "expire", "reload_then_replace"])
@pytest.mark.parametrize(
    "operation",
    [
        "append",
        "insert",
        "extend",
        "empty_extend",
        "iadd",
        "setitem",
        "setslice",
        "deleteitem",
        "deleteslice",
        "remove",
        "pop",
        "clear",
        "reverse",
    ],
)
def test_detached_assignment_groups_reject_mutations(
    backend, owner_kind, detach, operation
):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    run.assign(slot, first)
    run.assign(slot, second)
    owner = run if owner_kind == "run" else next(iter(run.steps.values()))
    backend.session.flush()
    if detach == "reload_then_replace":
        backend.session.expire(owner, ["assignments"])
    group = owner.assignments[slot]
    rows = list(group)
    row_ids = {row.id for row in rows}
    if detach == "expire":
        backend.session.expire(owner, ["assignments"])
    else:
        owner.assignments = {slot: rows}

    candidate = ResourceAssignment(id=uuid4(), resource_slot=slot, resource=second)
    mutations = {
        "append": lambda: group.append(candidate),
        "insert": lambda: group.insert(0, candidate),
        "extend": lambda: group.extend([candidate]),
        "empty_extend": lambda: group.extend([]),
        "iadd": lambda: operator.iadd(group, [candidate]),
        "setitem": lambda: operator.setitem(group, 0, candidate),
        "setslice": lambda: operator.setitem(group, slice(None), []),
        "deleteitem": lambda: operator.delitem(group, 0),
        "deleteslice": lambda: operator.delitem(group, slice(None)),
        "remove": lambda: group.remove(rows[0]),
        "pop": group.pop,
        "clear": group.clear,
        "reverse": group.reverse,
    }
    with pytest.raises(ValueError, match="detached.*ORM relationship"):
        mutations[operation]()

    assert list(group) == rows
    assert candidate.process_run is None
    assert candidate.step is None
    assert candidate not in backend.session
    candidate.resource = None  # Discard the unattached fixture's resource backlink.
    backend.session.flush()
    backend.session.expire(owner, ["assignments"])
    assert {row.id for row in owner.assignments[slot]} == row_ids
    assert backend.session.get(ResourceAssignment, candidate.id) is None


def test_standalone_assignment_group_can_mutate_and_reuse_empty_selection(backend):
    _, slot, _, _ = _run_with_slot(backend, multiple=True)
    collection = AssignmentCollection()
    group = collection.setdefault(slot, [])
    first, second = (
        ResourceAssignment(resource_slot=slot),
        ResourceAssignment(resource_slot=slot),
    )
    group.append(first)
    group.extend([second])
    group.reverse()
    group[:] = [first, second]
    group.insert(0, second)
    assert list(group) == [first, second]
    missing = ResourceAssignment(resource_slot=slot)
    with pytest.raises(ValueError):
        collection.remove(missing)
    group.append(first)
    assert list(group) == [first, second]
    assert group.pop() is second
    group.remove(first)
    group.clear()
    group.extend([])
    group.append(second)
    assert collection[slot] is group
    assert list(group) == [second]
    group.clear()
    group.extend([first, second, first])
    assert list(group) == [first, second]
    assert second.process_run is None


@pytest.mark.parametrize("owner_kind", ["standalone", "run", "step"])
def test_failed_group_insert_allows_retry(backend, owner_kind):
    run, slot, first, _ = _run_with_slot(backend, multiple=True)
    if owner_kind == "standalone":
        owner = None
        collection = AssignmentCollection()
    else:
        owner = run if owner_kind == "run" else next(iter(run.steps.values()))
        collection = owner.assignments
    group = collection.setdefault(slot, [])
    row = ResourceAssignment(resource_slot=slot, resource=first)
    if owner_kind == "step":
        row.process_run = run

    with pytest.raises(TypeError):
        group.insert("bad-index", row)
    assert list(group) == []
    group.append(row)
    group.append(row)
    assert list(group) == [row]
    assert collection[slot] is group
    if owner is not None:
        backlink = "process_run" if owner_kind == "run" else "step"
        assert getattr(row, backlink) is owner
        backend.session.flush()
        row_id = row.id
        backend.session.expire(owner, ["assignments"])
        assert [item.id for item in owner.assignments[slot]] == [row_id]


class _IdentityOnlyAssignment:
    __hash__ = object.__hash__

    def __init__(self, slot):
        self.resource_slot = slot

    def __eq__(self, other):
        raise AssertionError("Assignment membership must not scan row equality")


def test_group_add_deduplicates_without_equality_scans(backend):
    _, slot, _, _ = _run_with_slot(backend, multiple=True)
    collection = AssignmentCollection()
    rows = [_IdentityOnlyAssignment(slot) for _ in range(50)]
    for row in rows:
        collection.add(row)
    collection.add(rows[0])
    assert [id(row) for row in collection[slot]] == [id(row) for row in rows]


def test_group_replacement_preserves_order_without_equality_scans(backend, monkeypatch):
    _, slot, _, _ = _run_with_slot(backend, multiple=True)
    collection = AssignmentCollection()
    rows = [_IdentityOnlyAssignment(slot) for _ in range(50)]
    # Allow baseline construction so the regression isolates replacement scans.
    with monkeypatch.context() as patch:
        patch.setattr(_IdentityOnlyAssignment, "__eq__", object.__eq__)
        collection[slot] = rows[:25]
    collection[slot] = rows[::-1]
    assert [id(row) for row in collection[slot]] == [id(row) for row in rows[::-1]]


def test_group_keys_remain_valid_when_transient_slot_gets_an_id(backend):
    run, slot, first, _ = _run_with_slot(backend, multiple=True)
    transient = ResourceSlot(
        name="transient",
        process_template=run.template,
        resource_type=slot.resource_type,
        direction=Direction.input,
        multiple=True,
    )
    with backend.session.no_autoflush:
        row = ResourceAssignment(
            process_run=run, resource_slot=transient, resource=first
        )
        root = next(iter(run.steps.values()))
        root.assignments[transient] = [row]
        assert root.assignments[transient][0] is row
    backend.session.flush()
    assert root.assignments_for(transient.id) == [row]
    assert root.assignments[transient][0] is row


def test_step_resources_use_transient_slot_keys(backend):
    run, slot, first, _ = _run_with_slot(backend, multiple=True)
    with backend.session.no_autoflush:
        transient = ResourceSlot(
            name="transient",
            process_template=run.template,
            resource_type=slot.resource_type,
            direction=Direction.input,
            multiple=True,
        )
        root = next(iter(run.steps.values()))
        root.template.resource_slots["transient"] = transient
        row = ResourceAssignment(
            process_run=run, resource_slot=transient, resource=first
        )
        root.assignments[transient] = [row]
        assert root.resources == {"transient": [first]}


def test_slot_lookup_does_not_iterate_other_assignments(backend, monkeypatch):
    run, slot, first, _ = _run_with_slot(backend, multiple=True)
    row = run.assign(slot, first)
    root = next(iter(run.steps.values()))
    root_rows = list(root.assignments[slot])

    def forbid_iteration(*args):
        raise AssertionError("Slot lookup must not scan the assignment collection")

    with monkeypatch.context() as patch:
        patch.setattr(type(run.assignments), "__iter__", forbid_iteration)
        patch.setattr(type(run.assignments), "rows", forbid_iteration)
        assert run.assignments_for(slot) == [row]
        assert root.assignments_for(slot.id) == root_rows


@pytest.mark.parametrize("operation", ["pop", "popitem", "clear"])
def test_mapping_removal_tracks_each_row(backend, operation):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    rows = [run.assign(slot, first), run.assign(slot, second)]
    backend.session.flush()
    row_ids = [row.id for row in rows]
    if operation == "pop":
        assert list(run.assignments.pop(slot)) == rows
    elif operation == "popitem":
        removed_slot, removed_rows = run.assignments.popitem()
        assert removed_slot is slot
        assert list(removed_rows) == rows
    else:
        getattr(run.assignments, operation)()
    assert not run.assignments
    assert all(row.process_run is None for row in rows)
    backend.session.flush()
    assert all(backend.session.get(ResourceAssignment, key) is None for key in row_ids)


def test_empty_group_can_be_filled_then_removed_and_reused(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    group = run.assignments.setdefault(slot, [])
    assert slot not in run.assignments
    row = ResourceAssignment(resource_slot=slot, resource=first)
    group.append(row)
    assert run.assignments[slot] is group
    assert row.process_run is run
    backend.session.flush()
    group.clear()
    assert slot not in run.assignments
    other = ResourceAssignment(resource_slot=slot, resource=second)
    group.append(other)
    assert run.assignments[slot] is group
    assert other.process_run is run
    backend.session.flush()


def test_wrong_group_key_is_rejected_before_backlink_changes(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    row = run.assign(slot, first)
    other_run, other_slot, _, _ = _run_with_slot(backend, multiple=True)
    wrong = ResourceAssignment(resource_slot=other_slot, resource=second)
    with pytest.raises(ValueError, match="does not belong"):
        run.assignments[slot].append(wrong)
    assert wrong.process_run is None
    with pytest.raises(ValueError, match="does not belong"):
        run.assignments = {slot: [wrong]}
    wrong.resource = None
    assert list(run.assignments[slot]) == [row]
    assert row.process_run is run
    assert other_run.assignments_for(other_slot) == []


@pytest.mark.parametrize("owner_kind", ["run", "step"])
def test_group_sequence_edits_preserve_row_membership(backend, owner_kind):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    run.assign(slot, first)
    run.assign(slot, second)
    owner = run if owner_kind == "run" else next(iter(run.steps.values()))
    backlink = "process_run" if owner_kind == "run" else "step"
    group = owner.assignments[slot]
    first_row, second_row = group
    group.reverse()
    assert list(group) == [second_row, first_row]
    group[:] = [first_row, second_row]
    group[0] = first_row
    group.insert(0, second_row)
    group[:] = [first_row, second_row, first_row]
    assert list(group) == [first_row, second_row]
    del group[0]
    assert getattr(first_row, backlink) is None
    group.insert(0, first_row)
    group.append(first_row)
    assert list(group) == [first_row, second_row]
    assert getattr(first_row, backlink) is owner
    assert getattr(second_row, backlink) is owner
    backend.session.flush()
    first_id = first_row.id
    group[:1] = []
    backend.session.flush()
    assert backend.session.get(ResourceAssignment, first_id) is None
    assert list(group) == [second_row]


def test_step_resources_follow_the_slot_declaration(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    run.assign(slot, first)
    run.assign(slot, second)
    step = next(iter(run.steps.values()))
    assert step.resources == {"inputs": [first, second]}
    single_run, single_slot, only, _ = _run_with_slot(backend, multiple=False)
    single_run.assign(single_slot, only)
    assert next(iter(single_run.steps.values())).resources == {"inputs": only}


def test_children_inherit_until_explicit_selection(backend):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    root = next(iter(run.steps.values()))
    with backend.session.no_autoflush:
        child = Step(template=root.template, name="child", parent=root, process_run=run)
        backend.session.add(child)
    backend.session.flush()
    run.assign(slot, first)
    run.assign(slot, second)
    assert child.assignments_for(slot.id) == []
    assert child.resources == {"inputs": [first, second]}
    selected = ResourceAssignment(
        process_run=run, resource_slot=slot, step=child, resource=second
    )
    backend.session.add(selected)
    assert child.resources == {"inputs": [second]}
    backend.session.flush()
    backend.session.expire_all()
    assert {row.resource for row in run.assignments_for(slot)} == {first, second}
    assert {row.resource for row in root.assignments_for(slot.id)} == {first, second}
    assert child.resources == {"inputs": [second]}
    assert {(item.slot, item.resource) for item in run.assigned_resources} == {
        (slot, first),
        (slot, second),
    }


def test_single_slot_same_resource_keeps_one_mirrored_row(backend):
    run, slot, first, _ = _run_with_slot(backend, multiple=False)
    assignment = run.assign(slot, first)
    assert run.assign(slot, first) is assignment
    backend.session.flush()
    root = next(iter(run.steps.values()))
    assert len(root.assignments_for(slot.id)) == 1


def test_assignment_can_reference_an_immutable_resource(backend):
    run, slot, first, _ = _run_with_slot(backend, multiple=False)
    first.activate()
    backend.session.flush()
    run.assign(slot, first)
    backend.session.flush()
    assert run.assignments_for(slot)[0].resource is first


@pytest.mark.parametrize("relation", ["resources", "assigned_resources"])
def test_collector_preserves_many_slot_wire_shape(backend, relation):
    run, slot, first, second = _run_with_slot(backend, multiple=True)
    run.assign(slot, first)
    run.assign(slot, second)
    backend.session.flush()
    collector = EntityBatchCollector()
    collector.add_root(run, {relation})
    batch = collector.collect()
    edge = next(
        edge for edge in batch.adjacency if edge.relation == "assigned_resources"
    )
    assert len(edge.targets[slot.name]) == 2
    assert len(set(edge.targets[slot.name])) == 2


@pytest.mark.parametrize("relation", ["resources", "resource_overrides"])
def test_collector_preserves_many_slot_child_wire_shape(backend, relation):
    run, slot, first, _ = _run_with_slot(backend, multiple=True)
    run.assign(slot, first)
    root = next(iter(run.steps.values()))
    with backend.session.no_autoflush:
        child = Step(template=root.template, name="child", parent=root, process_run=run)
        backend.session.add(child)
        selected = ResourceAssignment(
            process_run=run, resource_slot=slot, step=child, resource=first
        )
        backend.session.add(selected)
    backend.session.flush()
    collector = EntityBatchCollector()
    collector.add_root(child, {relation})
    batch = collector.collect()
    edge = next(
        edge
        for edge in batch.adjacency
        if edge.source.id == child.id and edge.relation == relation
    )
    assert [target.id for target in edge.targets["inputs"]] == [first.id]


def test_assign_resource_prevents_duplicate_slot_usage(client):
    with client.build_process_template("PT3", "1") as pt:
        pt.add_resource_slot(
            "slot-z", "container", Direction.input, create_resource_type=True
        )
    with client.build_resource_template(name="RT3", type_names=["container"]):
        pass
    res1 = client.create_resource("R-active-1", "RT3")
    res2 = client.create_resource("R-active-2", "RT3")
    with client.build_process_run("run3", "", "PT3", "1") as builder:
        builder.assign_resource("slot-z", res1)
        run_id = builder.process_run.id

    with (
        pytest.raises(ValueError, match="already occupied"),
        client.build_process_run(process_run_id=run_id) as builder,
    ):
        builder.assign_resource("slot-z", res2)
