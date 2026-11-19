from uuid import UUID

import pytest
from pydantic import BaseModel, ValidationError

from recap.adapter.entity_batch import EntityBatchCollector
from recap.adapter.entity_records import EntityRef, SingleAdjacency
from recap.adapter.transport import (
    FlatQueryResult,
    decode_query_batch,
    encode_query_batch,
)
from recap.client.identity import IdentityMap
from recap.client.materialization import BatchMaterializer
from recap.exceptions import RecapProtocolError
from recap.schemas.process import ProcessRunSchema
from recap.schemas.resource import ResourceAssignmentSchema, ResourceSchema
from recap.tests.helpers.entity_fixtures import (
    _seed_resource_graph,
    _seed_run_with_resource_chain,
    seed_many_slot_run,
)


@pytest.fixture(params=["native", "wire"])
def materializer(request):
    class ParityMaterializer(BatchMaterializer):
        def materialize(self, schema, batch):
            if request.param == "wire":
                envelope = encode_query_batch(batch, entity=batch.roots[0].kind)
                batch = decode_query_batch(
                    schema,
                    FlatQueryResult.model_validate_json(envelope.model_dump_json()),
                )
            return super().materialize(schema, batch)

    return ParityMaterializer(IdentityMap())


def _batch(parent, *, requested=None):
    collector = EntityBatchCollector()
    collector.add_root(
        parent, requested or {"template", "parent", "children", "properties"}
    )
    from sqlalchemy.orm import object_session

    with object_session(parent).no_autoflush:
        return collector.collect()


def _many_batch(run):
    return _batch(run, requested={"template", "steps", "resources"})


class _CountingMember:
    comparisons = 0

    def __init__(self, value):
        self.value = value

    def __hash__(self):
        return hash(self.value)

    def __eq__(self, other):
        type(self).comparisons += 1
        return isinstance(other, _CountingMember) and self.value == other.value


def test_incomplete_sequence_merge_has_linear_equality_cost():
    existing = [_CountingMember(value) for value in range(200)]
    original = tuple(existing)
    incoming = [_CountingMember(value) for value in range(100, 300)]
    container = {"slot": existing}
    _CountingMember.comparisons = 0

    BatchMaterializer._merge_named_membership(container, {"slot": incoming}, False)

    assert container["slot"] is existing
    assert [member.value for member in existing] == list(range(300))
    assert all(old is new for old, new in zip(original, existing[:200], strict=True))
    assert _CountingMember.comparisons <= 400


def test_incomplete_sequence_merge_distinguishes_equal_models_by_identity():
    class _Member(BaseModel):
        name: str

    first = _Member(name="same")
    twin = _Member(name="same")
    existing = [first]

    BatchMaterializer._merge_sequence_membership(existing, [first, twin, twin], False)

    assert len(existing) == 2
    assert existing[0] is first
    assert existing[1] is twin


def test_incomplete_sequence_merge_tags_model_identity_separately_from_scalars():
    class _Member(BaseModel):
        name: str

    member = _Member(name="member")
    existing = [member]

    BatchMaterializer._merge_sequence_membership(existing, [id(member)], False)

    assert len(existing) == 2
    assert existing[0] is member
    assert existing[1] == id(member)


@pytest.mark.parametrize("complete", [False, True])
def test_sequence_merge_matches_distinct_uuid_instances_by_value(complete):
    first = UUID(int=1)
    equal = UUID(int=1)
    second = UUID(int=2)
    third = UUID(int=3)
    existing = [first, second]
    container = {"slot": existing}

    BatchMaterializer._merge_named_membership(
        container, {"slot": [equal, third, third]}, complete
    )

    assert container["slot"] is existing
    if complete:
        assert existing == [equal, third, third]
        assert existing[0] is equal
    else:
        assert existing == [first, second, third]
        assert existing[0] is first
        assert existing[1] is second


def test_many_slot_run_materializes_lists(db_session, materializer):
    run = seed_many_slot_run(db_session)
    model = materializer.materialize(ProcessRunSchema, _many_batch(run))[0]
    assert isinstance(model.assigned_resources["plate"], ResourceAssignmentSchema)
    assert [a.resource.name for a in model.assigned_resources["samples"]] == [
        "S1",
        "S2",
    ]
    measure = model.steps["Measure"]
    assert measure.resources["container"].name == "Plate"
    assert [r.name for r in measure.resources["inputs"]] == ["S1", "S2"]
    child = measure["only S2"]
    assert [r.name for r in child.resources["inputs"]] == ["S2"]
    assert child.resource_overrides == {"inputs": [child.resources["inputs"][0].id]}
    assert measure.resource_overrides == {}
    assert child.resources["container"] is measure.resources["container"]
    assert measure.resources["inputs"][1] is child.resources["inputs"][0]
    assert (
        model.assigned_resources["samples"][0].resource
        is measure.resources["inputs"][0]
    )


def test_many_slot_length_one_run_still_materializes_lists(db_session, materializer):
    run = seed_many_slot_run(db_session)
    slot = next(slot for slot in run.assignments if slot.name == "samples")
    second = run.assignments[slot][1]
    run.assignments[slot].remove(second)
    run.steps["Measure"].assignments[slot].pop()
    db_session.flush()
    model = materializer.materialize(ProcessRunSchema, _many_batch(run))[0]
    assert [a.resource.name for a in model.assigned_resources["samples"]] == ["S1"]
    assert [r.name for r in model.steps["Measure"].resources["inputs"]] == ["S1"]
    parsed = ProcessRunSchema.model_validate_json(model.model_dump_json())
    assert [a.resource.name for a in parsed.assigned_resources["samples"]] == ["S1"]


def test_many_slot_inherited_child_has_no_override(db_session, materializer):
    from recap.db.step import Step

    run = seed_many_slot_run(db_session)
    root = run.steps["Measure"]
    with db_session.no_autoflush:
        child = Step(
            name="inherited", template=root.template, parent=root, process_run=run
        )
        db_session.add(child)
    db_session.flush()
    model = materializer.materialize(ProcessRunSchema, _many_batch(run))[0]
    measure = model.steps["Measure"]
    inherited = measure["inherited"]
    assert [r.name for r in inherited.resources["inputs"]] == ["S1", "S2"]
    assert inherited.resource_overrides == {}
    assert inherited.resources["inputs"][0] is measure.resources["inputs"][0]


def test_generated_child_does_not_share_its_parents_list(db_session, materializer):
    run = seed_many_slot_run(db_session)
    measure = materializer.materialize(ProcessRunSchema, _many_batch(run))[0].steps[
        "Measure"
    ]
    child = measure.generate_child(name="copy")
    assert child.resources["inputs"] is not measure.resources["inputs"]
    assert child.resources["inputs"][0] is measure.resources["inputs"][0]
    assert child.resources["container"] is measure.resources["container"]
    child.resources["inputs"].pop()
    assert len(measure.resources["inputs"]) == 2
    assert child.resource_overrides == {}


def test_many_slot_schema_json_and_orm_coercion_preserve_cardinality(
    db_session, materializer
):
    run = seed_many_slot_run(db_session)
    model = materializer.materialize(ProcessRunSchema, _many_batch(run))[0]
    payload = model.model_dump(mode="json")
    assert isinstance(payload["assigned_resources"]["plate"], dict)
    assert isinstance(payload["steps"]["Measure"]["resources"]["container"], dict)
    assert len(payload["assigned_resources"]["samples"]) == 2
    assert (
        len(payload["steps"]["Measure"]["children"]["only S2"]["resources"]["inputs"])
        == 1
    )
    parsed = ProcessRunSchema.model_validate_json(model.model_dump_json())
    assert parsed.model_dump(mode="json") == payload
    coerced = ProcessRunSchema.model_validate(
        {
            **payload,
            "assigned_resources": run.assigned_resources,
        }
    )
    assert isinstance(coerced.assigned_resources["plate"], ResourceAssignmentSchema)
    assert [a.resource.name for a in coerced.assigned_resources["samples"]] == [
        "S1",
        "S2",
    ]


def test_many_slot_assignment_views_reuse_identity_across_reads(
    db_session, materializer
):
    run = seed_many_slot_run(db_session)
    model = materializer.materialize(ProcessRunSchema, _many_batch(run))[0]
    assignments = list(model.assigned_resources["samples"])
    single = model.assigned_resources["plate"]
    resource = assignments[0].resource
    assert (
        materializer.materialize(
            ResourceSchema,
            _batch(
                run.assignments_for(
                    next(slot for slot in run.assignments if slot.name == "samples")
                )[0].resource
            ),
        )[0]
        is resource
    )
    refreshed = materializer.materialize(ProcessRunSchema, _many_batch(run))[0]
    assert refreshed is model
    assert all(
        old is new
        for old, new in zip(
            assignments, refreshed.assigned_resources["samples"], strict=True
        )
    )
    assert refreshed.steps["Measure"].resources["inputs"][0] is resource
    assert refreshed.assigned_resources["plate"] is single
    reordered = _many_batch(run)
    edge = next(
        edge for edge in reordered.adjacency if edge.relation == "assigned_resources"
    )
    edge.targets["samples"].reverse()
    materializer.materialize(ProcessRunSchema, reordered)
    assert model.assigned_resources["samples"][0] is assignments[1]
    assert model.assigned_resources["samples"][1] is assignments[0]


@pytest.mark.parametrize("complete", [False, True])
def test_many_slot_partial_membership_preserves_or_replaces(
    db_session, materializer, complete
):
    run = seed_many_slot_run(db_session)
    batch = _many_batch(run)
    model = materializer.materialize(ProcessRunSchema, batch)[0]
    originals = list(model.assigned_resources["samples"])
    for edge in batch.adjacency:
        if edge.source.id == run.id and edge.relation == "assigned_resources":
            edge.targets = {"samples": edge.targets["samples"][1:]}
            edge.complete = complete
        if edge.source.id == run.steps["Measure"].id and edge.relation == "resources":
            edge.targets = {"inputs": edge.targets["inputs"][1:]}
            edge.complete = complete
    materializer.materialize(ProcessRunSchema, batch)
    assert [a.resource.name for a in model.assigned_resources["samples"]] == (
        ["S2"] if complete else ["S1", "S2"]
    )
    assert [r.name for r in model.steps["Measure"].resources["inputs"]] == (
        ["S2"] if complete else ["S1", "S2"]
    )
    assert ("plate" in model.assigned_resources) is not complete
    assert model.assigned_resources["samples"][-1] is originals[-1]


def test_many_slot_incomplete_batch_extends_selection_without_duplicates(
    db_session, materializer
):
    run = seed_many_slot_run(db_session)
    first_batch = _many_batch(run)
    edge = next(
        edge for edge in first_batch.adjacency if edge.relation == "assigned_resources"
    )
    edge.targets["samples"] = edge.targets["samples"][:1]
    model = materializer.materialize(ProcessRunSchema, first_batch)[0]
    assignment = model.assigned_resources["samples"][0]
    full = _many_batch(run)
    edge = next(
        edge for edge in full.adjacency if edge.relation == "assigned_resources"
    )
    edge.complete = False
    materializer.materialize(ProcessRunSchema, full)
    materializer.materialize(ProcessRunSchema, full)
    assert [a.resource.name for a in model.assigned_resources["samples"]] == [
        "S1",
        "S2",
    ]
    assert model.assigned_resources["samples"][0] is assignment


@pytest.mark.parametrize("complete", [False, True])
def test_many_slot_override_membership_merges_ids(db_session, materializer, complete):
    run = seed_many_slot_run(db_session)
    batch = _many_batch(run)
    model = materializer.materialize(ProcessRunSchema, batch)[0]
    measure = model.steps["Measure"]
    child = measure["only S2"]
    edge = next(
        edge
        for edge in batch.adjacency
        if edge.relation == "resource_overrides" and edge.targets
    )
    first_resource = next(
        record
        for record in batch.entities
        if record.kind == "resource" and record.fields["name"] == "S1"
    )
    edge.targets["inputs"] = [EntityRef(kind="resource", id=first_resource.id)]
    edge.complete = complete
    materializer.materialize(ProcessRunSchema, batch)
    materializer.materialize(ProcessRunSchema, batch)
    expected = (
        [measure.resources["inputs"][0].id]
        if complete
        else [measure.resources["inputs"][1].id, measure.resources["inputs"][0].id]
    )
    assert child.resource_overrides == {"inputs": expected}


def test_many_slot_stale_and_unloaded_batches_preserve_cached_state(
    db_session, materializer
):
    run = seed_many_slot_run(db_session)
    batch = _many_batch(run)
    model = materializer.materialize(ProcessRunSchema, batch)[0]
    assignment = model.assigned_resources["samples"][0]
    resource = assignment.resource
    for record in batch.entities:
        if record.kind in {"process_run", "resource"}:
            record.revision -= 1
            record.fields["name"] = "stale"
        if record.kind == "step":
            record.fields["name"] = "stale"
    for edge in batch.adjacency:
        if edge.relation in {"assigned_resources", "resources", "resource_overrides"}:
            edge.targets = {}
    materializer.materialize(ProcessRunSchema, batch)
    assert model.assigned_resources["samples"][0] is assignment

    assert assignment.resource is resource
    assert resource.name == "S1"
    assert model.steps["Measure"]["only S2"].resource_overrides == {
        "inputs": [model.steps["Measure"].resources["inputs"][1].id]
    }
    batch = _many_batch(run)
    for edge in batch.adjacency:
        if edge.relation in {"assigned_resources", "resources", "resource_overrides"}:
            edge.loaded = False
            edge.targets = {}
    materializer.materialize(ProcessRunSchema, batch)
    assert model.assigned_resources["samples"][0] is assignment


def test_many_slot_stale_assignment_edges_do_not_change_owned_views(
    db_session, materializer
):
    run = seed_many_slot_run(db_session)
    batch = _many_batch(run)
    model = materializer.materialize(ProcessRunSchema, batch)[0]
    assignment = model.assigned_resources["samples"][0]
    run_record = next(
        record for record in batch.entities if record.kind == "process_run"
    )
    run_record.revision -= 1
    assignment_edge = next(
        edge for edge in batch.adjacency if edge.relation == "assigned_resources"
    )
    first_ref, second_ref = assignment_edge.targets["samples"]
    second_resource = next(
        edge.target
        for edge in batch.adjacency
        if edge.source == second_ref and edge.relation == "resource"
    )
    edge = next(
        edge
        for edge in batch.adjacency
        if edge.source == first_ref and edge.relation == "resource"
    )
    edge.target = second_resource
    materializer.materialize(ProcessRunSchema, batch)
    assert model.assigned_resources["samples"][0] is assignment
    assert assignment.resource.name == "S1"


@pytest.mark.parametrize("slot_name", ["plate", "samples"])
@pytest.mark.parametrize("coverage", ["unloaded", "loaded", "stale_loaded"])
def test_assignment_refresh_respects_owning_edge_coverage(
    db_session, materializer, slot_name, coverage
):
    run = seed_many_slot_run(db_session)
    batch = _many_batch(run)
    model = materializer.materialize(ProcessRunSchema, batch)[0]
    container = model.assigned_resources
    selection = container[slot_name]
    assignments = list(selection) if isinstance(selection, list) else [selection]
    assignment = assignments[0]
    original_resource = assignment.resource
    membership = tuple(container)
    owning_edge = next(
        edge for edge in batch.adjacency if edge.relation == "assigned_resources"
    )
    target = owning_edge.targets[slot_name]
    assignment_ref = target[0] if isinstance(target, list) else target
    resource_edge = next(
        edge
        for edge in batch.adjacency
        if edge.source == assignment_ref and edge.relation == "resource"
    )
    replacement = next(
        record
        for record in batch.entities
        if record.kind == "resource" and record.fields["name"] == "S2"
    )
    resource_edge.target = EntityRef(kind="resource", id=replacement.id)
    assert resource_edge.loaded
    owning_edge.loaded = coverage != "unloaded"
    if coverage == "stale_loaded":
        run_record = next(
            record for record in batch.entities if record.kind == "process_run"
        )
        run_record.revision -= 1

    refreshed = materializer.materialize(ProcessRunSchema, batch)[0]

    assert refreshed is model
    assert model.assigned_resources is container
    assert tuple(container) == membership
    assert container[slot_name] is selection
    current = list(selection) if isinstance(selection, list) else [selection]
    assert len(current) == len(assignments)
    assert all(old is new for old, new in zip(assignments, current, strict=True))
    if coverage == "loaded":
        assert assignment.resource.id == replacement.id
        assert (
            assignment.resource
            is model.steps["Measure"]["only S2"].resources["inputs"][0]
        )
    else:
        assert assignment.resource is original_resource
        assert assignment.resource.name == ("Plate" if slot_name == "plate" else "S1")


def test_many_slot_reads_have_local_rest_parity(read_client, read_client_pair):
    local, _ = read_client_pair
    with local.connection_state.backend.reader._session_scope() as session:
        run = seed_many_slot_run(session)
        run.namespace.path = f"{local.namespace_path}/{run.namespace.path}"
        for assignment in run.assignments.rows():
            assignment.resource.activate()
        run.finalize()
        run_id, path = run.id, run.namespace.path
        session.commit()
    scoped = read_client.namespace(path.removeprefix(f"{local.namespace_path}/"))
    query = scoped.query_maker()
    model = query.process_runs(load="eager").filter(id=run_id).first()
    assert isinstance(model.assigned_resources["plate"], ResourceAssignmentSchema)
    assignments = model.assigned_resources["samples"]
    assert {a.resource.name for a in assignments} == {"S1", "S2"}
    assert len(assignments) == 2
    measure = model.steps["Measure"]
    assert len(measure.resources["inputs"]) == 2
    child = measure["only S2"]
    assert [r.name for r in child.resources["inputs"]] == ["S2"]
    assert child.resource_overrides == {"inputs": [child.resources["inputs"][0].id]}
    direct = query.resources().filter(id=child.resources["inputs"][0].id).first()
    assert direct is child.resources["inputs"][0]
    cached = {a.resource.name: a for a in assignments}
    refreshed = query.process_runs(load="eager").filter(id=run_id).first()
    assert refreshed is model
    assert all(
        cached[a.resource.name] is a for a in refreshed.assigned_resources["samples"]
    )


@pytest.mark.parametrize("relation", ["children", "properties"])
def test_many_slot_lists_rejected_for_non_slot_relations(
    db_session, materializer, relation
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    edge = next(
        edge
        for edge in batch.adjacency
        if edge.source.id == parent.id and edge.relation == relation
    )
    edge.targets = {name: [target] for name, target in edge.targets.items()}
    with pytest.raises((ValidationError, RecapProtocolError)):
        materializer.materialize(ResourceSchema, batch)
    assert materializer.identity_map.get(("resource", parent.id)) is None


@pytest.mark.parametrize(
    "relation", ["assigned_resources", "resources", "resource_overrides"]
)
def test_many_slot_wrong_target_kinds_rejected(db_session, materializer, relation):
    run = seed_many_slot_run(db_session)
    batch = _many_batch(run)
    edge = next(edge for edge in batch.adjacency if edge.relation == relation)
    edge.targets = {"bad": [batch.roots[0]]}
    with pytest.raises(RecapProtocolError, match="target"):
        materializer.materialize(ProcessRunSchema, batch)
    assert materializer.identity_map.get(("process_run", run.id)) is None


def test_batch_materialization_preserves_cycles_identity_and_typed_values(
    db_session, materializer
):
    parent, child, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    second = materializer.materialize(ResourceSchema, _batch(parent))[0]
    assert first is second
    assert first.is_loaded("children")
    assert first.is_loaded("properties")
    assert first.children["child"].parent is first
    assert first.children["child"].id == child.id
    assert first.properties.measurements.dose.value == 1
    assert first.properties is second.properties
    assert first.properties.measurements.values is second.properties.measurements.values


def test_newer_child_updates_under_unchanged_parent(
    db_session,
    materializer,
):
    parent, child, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    original_child = first.children["child"]
    child.name = "updated"
    child.revision += 1
    second = materializer.materialize(ResourceSchema, _batch(parent))[0]
    assert second is first
    assert original_child.name == "updated"
    assert original_child.revision == child.revision


def test_partial_reads_do_not_downgrade_loaded_data_and_older_reads_are_ignored(
    db_session,
    materializer,
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    children = first.children
    partial = _batch(parent, requested={"template"})
    parent_record = next(
        record for record in partial.entities if record.id == parent.id
    )
    parent_record.revision = 0
    parent_record.fields["name"] = "stale"
    second = materializer.materialize(ResourceSchema, partial)[0]
    assert second.name == "parent"
    assert second.children is children
    assert second.is_loaded("children")


def test_property_updates_preserve_generated_references_and_null_metadata(
    db_session, materializer
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    properties = first.properties
    group = properties.measurements
    values = group.values
    dose = values.dose
    stored = parent.properties["Measurements"]._values["dose"]
    stored.value_json = None
    stored.unit = "mL"
    stored.metadata_json = {"source": "new"}
    parent.revision += 1
    result = materializer.materialize(ResourceSchema, _batch(parent))[0]
    assert result.properties is properties
    assert properties.measurements is group
    assert group.values is values
    assert values.dose is dose
    assert dose.value is None
    assert dose.unit == "mL"
    assert dose.metadata_json == {"source": "new"}


def test_invalid_reference_fails_before_identity_map_mutation(db_session):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    batch.adjacency.append(
        SingleAdjacency(
            source=batch.roots[0],
            relation="template",
            target=EntityRef(kind="resource", id=parent.id),
        )
    )
    identities = IdentityMap()
    with pytest.raises(RecapProtocolError):
        BatchMaterializer(identities).materialize(ResourceSchema, batch)
    assert identities.get(("resource", parent.id)) is None


def test_missing_and_duplicate_records_are_rejected(db_session):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    batch.entities.append(batch.entities[0])
    with pytest.raises(RecapProtocolError, match="Duplicate"):
        BatchMaterializer(IdentityMap()).materialize(ResourceSchema, batch)
    batch.entities = []
    with pytest.raises(RecapProtocolError):
        BatchMaterializer(IdentityMap()).materialize(ResourceSchema, batch)


def test_invalid_typed_value_does_not_change_cached_entity(db_session, materializer):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    incoming = _batch(parent)
    for record in incoming.entities:
        if record.kind == "resource" and record.id == parent.id:
            record.fields["name"] = "invalid refresh"
        if record.kind == "attribute_value":
            record.fields["value"] = "not an integer"
    with pytest.raises(ValidationError):
        materializer.materialize(ResourceSchema, incoming)
    assert first.name == "parent"
    assert first.properties.measurements.dose.value == 1


def test_complete_membership_replacement_and_partial_extension(
    db_session, materializer
):
    parent, child, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    partial = _batch(parent)
    edge = next(
        edge
        for edge in partial.adjacency
        if edge.source.id == parent.id and edge.relation == "children"
    )
    edge.targets = {}
    edge.complete = False
    materializer.materialize(ResourceSchema, partial)
    assert first.children["child"].id == child.id
    edge.complete = True
    materializer.materialize(ResourceSchema, partial)
    assert first.children == {}


def test_array_values_preserve_order_repetition_and_detached_draft(
    db_session, materializer
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    template = parent.properties["Measurements"].template.attribute_templates[0]
    template.value_type = "array"
    template.default_value = "[]"
    stored = parent.properties["Measurements"]._values["dose"]
    stored.value_json = [1, 2, 1, 2]
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    draft = first.model_copy(deep=True)
    draft.properties.measurements.dose.value.append(3)
    stored.value_json = [4, 4]
    parent.revision += 1
    materializer.materialize(ResourceSchema, _batch(parent))
    assert first.properties.measurements.dose.value == [4, 4]
    assert draft.properties.measurements.dose.value == [1, 2, 1, 2, 3]


def test_first_load_requires_scalar_fields_but_refresh_preserves_omissions(
    db_session, materializer
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    record = next(
        record
        for record in batch.entities
        if record.kind == "resource" and record.id == parent.id
    )
    del record.fields["name"]
    with pytest.raises(RecapProtocolError, match="Missing required.*name"):
        materializer.materialize(ResourceSchema, batch)
    assert materializer.identity_map.get(("resource", parent.id)) is None
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    assert materializer.materialize(ResourceSchema, batch)[0] is first
    assert first.name == "parent"


def test_unknown_attribute_name_rejected_without_cached_mutation(
    db_session, materializer
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    properties, group, values = (
        first.properties,
        first.properties.measurements,
        first.properties.measurements.values,
    )
    batch = _batch(parent)
    record = next(
        record
        for record in batch.entities
        if record.kind == "resource" and record.id == parent.id
    )
    record.fields["name"] = "must not apply"
    edge = next(edge for edge in batch.adjacency if edge.relation == "values")
    edge.targets["unknown"] = edge.targets["dose"]
    with pytest.raises(RecapProtocolError, match="Unknown attribute"):
        materializer.materialize(ResourceSchema, batch)
    assert first.name == "parent"
    assert first.properties is properties
    assert properties.measurements is group
    assert group.values is values


def test_template_type_change_replaces_value_container_and_validation(
    db_session, materializer
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    old_values = first.properties.measurements.values
    batch = _batch(parent)
    attribute = next(
        record for record in batch.entities if record.kind == "attribute_template"
    )
    attribute.fields.update(value_type="str", default_value="text")
    value = next(
        record for record in batch.entities if record.kind == "attribute_value"
    )
    value.fields["value"] = "new type"
    materializer.materialize(ResourceSchema, batch)
    current = first.properties.measurements.values
    assert current is not old_values
    assert current.dose.value == "new type"
    current.dose.value = "another string"
    assert old_values.dose.value == 1


def test_partial_value_adjacency_preserves_omitted_values(db_session, materializer):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    batch = _batch(parent)
    edge = next(edge for edge in batch.adjacency if edge.relation == "values")
    edge.targets = {}
    edge.complete = False
    materializer.materialize(ResourceSchema, batch)
    assert first.properties.measurements.dose.value == 1


@pytest.mark.parametrize(
    "value_type,value,metadata",
    [
        ("int", "7", {"min": 0, "max": 10}),
        ("float", "2.5", {"min": 0}),
        ("enum", "ready", {"choices": ["ready", "done"]}),
        ("datetime", "2026-10-23T12:30:00+00:00", {}),
        ("array", [2, 1, 2], {}),
        ("bool", "true", {}),
    ],
)
def test_attribute_types_and_defaults_match_native_and_wire(
    db_session, materializer, value_type, value, metadata
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    attribute = next(
        record for record in batch.entities if record.kind == "attribute_template"
    )
    attribute.fields.update(
        value_type=value_type, default_value=value, metadata=metadata
    )
    stored = next(
        record for record in batch.entities if record.kind == "attribute_value"
    )
    stored.fields.update(
        value=value, unit="mL", metadata_json={"source": ["scan", "scan"]}
    )
    result = materializer.materialize(ResourceSchema, batch)[0]
    from recap.utils.general import from_json_value

    dose = result.properties.measurements.dose
    assert dose.value == from_json_value(value_type, value)
    assert dose.unit == "mL"
    assert dose.metadata_json == {"source": ["scan", "scan"]}
    assert (
        result.template.attribute_group_templates[0]
        .attribute_templates[0]
        .default_value
        == dose.value
    )


@pytest.mark.parametrize(
    "value,metadata", [(11, {"max": 10}), ("bad", {"choices": ["good"]})]
)
def test_bounds_and_enum_failure_preserve_cached_state(
    db_session, materializer, value, metadata
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    batch = _batch(parent)
    attribute = next(
        record for record in batch.entities if record.kind == "attribute_template"
    )
    attribute.fields["metadata"] = metadata
    if "choices" in metadata:
        attribute.fields.update(value_type="enum", default_value="good")
    stored = next(
        record for record in batch.entities if record.kind == "attribute_value"
    )
    stored.fields["value"] = value
    with pytest.raises(ValueError):
        materializer.materialize(ResourceSchema, batch)
    assert first.properties.measurements.dose.value == 1
    assert first.is_loaded("properties")


def test_null_required_template_rejected_before_cached_mutation(
    db_session, materializer
):
    parent, _, _, _ = _seed_resource_graph(db_session)
    first = materializer.materialize(ResourceSchema, _batch(parent))[0]
    properties, template = first.properties, first.template
    batch = _batch(parent)
    record = next(
        record
        for record in batch.entities
        if record.kind == "resource" and record.id == parent.id
    )
    record.fields["name"] = "must not apply"
    edge = next(
        edge
        for edge in batch.adjacency
        if edge.source.id == parent.id and edge.relation == "template"
    )
    edge.target = None
    with pytest.raises(RecapProtocolError, match="required.*template"):
        materializer.materialize(ResourceSchema, batch)
    assert first.name == "parent"
    assert first.template is template
    assert first.properties is properties


def test_omitted_metadata_uses_default_on_first_value_load(db_session, materializer):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    record = next(
        record for record in batch.entities if record.kind == "attribute_value"
    )
    del record.fields["metadata_json"]
    result = materializer.materialize(ResourceSchema, batch)[0]
    assert result.properties.measurements.dose.metadata_json == {}


def test_stale_run_does_not_mutate_owned_steps_or_parameters(db_session, materializer):
    run = _seed_run_with_resource_chain(
        db_session, name="stale-materialization", depth=1
    )
    collector = EntityBatchCollector()
    collector.add_root(run, {"template", "steps", "steps.parameters", "resources"})
    batch = collector.collect()
    first = materializer.materialize(ProcessRunSchema, batch)[0]
    step = next(iter(first.steps.values()))
    group = next(iter(step.parameters.values()))
    run_record = next(
        record for record in batch.entities if record.kind == "process_run"
    )
    run_record.revision -= 1
    step_record = next(record for record in batch.entities if record.kind == "step")
    step_record.fields["name"] = "stale name"
    value_record = next(
        record for record in batch.entities if record.kind == "attribute_value"
    )
    value_record.fields["value"] = 99
    materializer.materialize(ProcessRunSchema, batch)
    assert step.name != "stale name"
    assert group.values.dwell.value == 1
    assert next(iter(first.steps.values())) is step


def test_group_alias_change_replaces_generated_class(db_session, materializer):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    value = next(
        record for record in batch.entities if record.kind == "attribute_value"
    )
    value.fields["unit"] = "mL"
    first = materializer.materialize(ResourceSchema, batch)[0]
    original = first.properties
    template = next(
        record for record in batch.entities if record.kind == "attribute_group_template"
    )
    template.fields["name"] = "Renamed Measurements"
    materializer.materialize(ResourceSchema, batch)
    assert first.properties is not original
    assert (
        type(first.properties).model_fields["measurements"].alias
        == "Renamed Measurements"
    )
    assert first.properties["Renamed Measurements"].dose.value == 1
    del value.fields["unit"]
    materializer.materialize(ResourceSchema, batch)
    assert first.properties["Renamed Measurements"].dose.unit == "mL"


def test_value_refresh_preserves_omitted_metadata_and_unit(db_session, materializer):
    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    value = next(
        record for record in batch.entities if record.kind == "attribute_value"
    )
    value.fields.update(unit="mL", metadata_json={"source": "scan"})
    first = materializer.materialize(ResourceSchema, batch)[0]
    value.fields["value"] = 3
    del value.fields["unit"]
    del value.fields["metadata_json"]
    materializer.materialize(ResourceSchema, batch)
    dose = first.properties.measurements.dose
    assert dose.value == 3
    assert dose.unit == "mL"
    assert dose.metadata_json == {"source": "scan"}


def test_concurrent_materialization_returns_one_canonical_graph(
    db_session, materializer
):
    from concurrent.futures import ThreadPoolExecutor

    parent, _, _, _ = _seed_resource_graph(db_session)
    batch = _batch(parent)
    with ThreadPoolExecutor(max_workers=8) as executor:
        models = list(
            executor.map(
                lambda _index: materializer.materialize(ResourceSchema, batch)[0],
                range(32),
            )
        )
    assert all(model is models[0] for model in models)
    assert all(model.properties is models[0].properties for model in models)
    assert all(model.children["child"].parent is models[0] for model in models)
