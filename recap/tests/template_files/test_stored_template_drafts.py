from recap import Direction
from recap.dsl import drafts
from recap.dsl.query import QuerySpec
from recap.schemas.process import ProcessTemplateSchema
from recap.schemas.resource import ResourceTemplateSchema


def test_resource_template_draft_matches_stored_template(client):
    client.create_namespace("drafts")
    scoped = client.namespace("drafts")
    with scoped.build_resource_template(
        name="Plate", version="0.0.1", type_names=["container", "plate"]
    ) as builder:
        builder.add_properties(
            {"dimensions": [{"name": "rows", "type": "int", "default": 8}]}
        )
        builder.add_child("A01", ["well"]).close_child()
    stored = scoped.connection_state.backend.query(
        ResourceTemplateSchema,
        QuerySpec(
            filters={"id": builder.template.id}, include_mutable=True, load_mode="eager"
        ),
        namespace_path="drafts",
    )[0]
    draft = drafts.resource_template_draft(stored)
    assert draft.id == stored.id
    assert set(draft.type_names) == {"container", "plate"}
    assert draft.property_groups[0].attributes[0].default == 8
    assert draft.property_groups[0].attributes[0].unit == ""
    assert draft.children[0].name == "A01"
    assert draft.children[0].id == stored.children["A01"].id


def test_process_template_draft_matches_stored_template(client):
    client.create_namespace("drafts")
    scoped = client.namespace("drafts")
    with scoped.build_process_template("Mix", "0.0.1") as builder:
        builder.add_resource_slot(
            "in", "sample", Direction.input, create_resource_type=True, multiple=True
        )
        builder.add_step("Mix").add_parameters(
            {
                "mix": [
                    {"name": "duration", "type": "float", "default": 2.5, "unit": "s"}
                ]
            }
        ).bind_slot("source", "in").close_step()
    stored = scoped.connection_state.backend.query(
        ProcessTemplateSchema,
        QuerySpec(
            filters={"id": builder.template.id}, include_mutable=True, load_mode="eager"
        ),
        namespace_path="drafts",
    )[0]
    draft = drafts.process_template_draft(stored)
    assert draft.id == stored.id
    assert draft.resource_slots[0].resource_type == "sample"
    assert draft.resource_slots[0].multiple is True
    assert draft.resource_slots[0].direction is Direction.input
    assert draft.steps[0].role_bindings == {"source": "in"}
    assert draft.steps[0].parameter_groups[0].attributes[0].default == 2.5
