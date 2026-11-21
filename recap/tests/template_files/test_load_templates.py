from copy import deepcopy
from unittest.mock import patch

import pytest
import yaml

from recap import LifecycleStatus
from recap.dsl.drafts import process_template_draft, resource_template_draft
from recap.dsl.query import QuerySpec
from recap.exceptions import RecapValidationError
from recap.schemas.process import ProcessTemplateSchema
from recap.schemas.resource import ResourceTemplateSchema
from recap.template_files.generators import (
    GeneratorRegistry,
    default_generator_registry,
)
from recap.tests.helpers.template_files import EXAMPLE_YAML, sample_source


@pytest.fixture
def scoped(command_client):
    command_client.create_namespace("lab")
    return command_client.namespace("lab")


def read_template(
    scoped, name="Sample", version="0.0.1", schema=ResourceTemplateSchema
):
    matches = scoped.connection_state.backend.query(
        schema,
        QuerySpec(
            filters={"name": name, "version": version},
            include_mutable=True,
            include_archived=True,
            load_mode="eager",
        ),
        namespace_path=scoped.namespace_path,
    )
    return next(t for t in matches if t.namespace_id == scoped.namespace_context.id)


def volume_default(template):
    return template.attribute_group_templates[0].attribute_templates[0].default_value


def test_load_creates_and_finalizes(scoped, tmp_path):
    path = tmp_path / "templates.yaml"
    path.write_text(EXAMPLE_YAML)
    result = scoped.load_templates(path)
    assert [t.action for t in result.templates] == ["created", "created", "created"]
    plate = read_template(scoped, "Plate")
    assert plate.status is LifecycleStatus.ACTIVE
    assert len(plate.children) == 6
    assert list(plate.children) == ["A01", "A02", "A03", "B01", "B02", "B03"]


def test_reload_of_unchanged_file_is_a_no_op(scoped):
    source = yaml.safe_load(EXAMPLE_YAML)
    scoped.load_templates(source)
    before = [
        (read_template(scoped, name).id, read_template(scoped, name).revision)
        for name in ("Plate", "Sample")
    ]
    result = scoped.load_templates(source)
    assert [t.action for t in result.templates] == ["unchanged"] * 3
    assert before == [
        (read_template(scoped, name).id, read_template(scoped, name).revision)
        for name in ("Plate", "Sample")
    ]


def test_changed_definition_fails_before_any_write(scoped):
    from recap.exceptions import TemplateMismatchError

    source = sample_source()
    scoped.load_templates(source, finalize=False)
    source["resource_templates"][0]["property_groups"]["sample"][0]["default"] = 4
    source["resource_templates"].insert(
        0, {"name": "New", "version": "1.0", "type_names": ["new"]}
    )
    with pytest.raises(TemplateMismatchError) as error:
        scoped.load_templates(source)
    assert error.value.mismatches[0].reason == "changed"
    assert "property_groups" in error.value.mismatches[0].fields
    with pytest.raises(StopIteration):
        read_template(scoped, "New", "1.0")
    assert volume_default(read_template(scoped)) == 1.0


def test_overwrite_replaces_mutable_template(scoped):
    source = sample_source()
    scoped.load_templates(source, finalize=False)
    before_id = read_template(scoped).id
    source["resource_templates"][0]["property_groups"]["sample"][0]["default"] = 4
    result = scoped.load_templates(source, overwrite=True)
    assert result.templates[0].action == "updated"
    stored = read_template(scoped)
    assert volume_default(stored) == 4.0
    assert stored.id == before_id
    assert stored.status is LifecycleStatus.ACTIVE


def test_overwrite_cannot_replace_finalized_template(scoped):
    from recap.exceptions import TemplateMismatchError

    source = sample_source()
    scoped.load_templates(source)
    source["resource_templates"][0]["property_groups"]["sample"][0]["default"] = 4
    with pytest.raises(TemplateMismatchError) as error:
        scoped.load_templates(source, overwrite=True)
    assert error.value.mismatches[0].reason == "locked"
    assert volume_default(read_template(scoped)) == 1.0


def test_finalize_false_leaves_templates_mutable(scoped):
    scoped.load_templates(sample_source(), finalize=False)
    assert read_template(scoped).status is LifecycleStatus.MUTABLE


def test_reload_finalizes_unchanged_mutable_template(scoped):
    scoped.load_templates(sample_source(), finalize=False)
    result = scoped.load_templates(sample_source())
    assert result.templates[0].action == "unchanged"
    assert read_template(scoped).status is LifecycleStatus.ACTIVE


def test_equivalent_file_is_unchanged(scoped):
    source = sample_source()
    entry = source["resource_templates"][0]
    entry["type_names"] = ["sample", "container"]
    entry["labels"] = ["Beam Line"]
    entry["property_groups"]["sample"].extend(
        [
            {"name": "n", "type": "int", "default": 2},
            {"name": "t", "type": "datetime", "default": "2026-01-02T03:04:05"},
            {"name": "a", "type": "array", "default": [1, 2]},
        ]
    )
    scoped.load_templates(source)
    entry["type_names"].reverse()
    entry["labels"] = ["beam_line"]
    entry["property_groups"]["sample"][1]["default"] = 2.0
    entry["property_groups"]["sample"].reverse()
    assert scoped.load_templates(source).templates[0].action == "unchanged"


def test_reordered_steps_are_a_change(scoped):
    from recap.exceptions import TemplateMismatchError

    source = {
        "process_templates": [
            {
                "name": "P",
                "version": "1.0",
                "steps": [{"name": "First"}, {"name": "Second"}],
            }
        ]
    }
    scoped.load_templates(source, finalize=False)
    source["process_templates"][0]["steps"].reverse()
    with pytest.raises(TemplateMismatchError) as error:
        scoped.load_templates(source)
    assert error.value.mismatches[0].fields == ("steps",)


def test_parent_namespace_template_is_not_compared(scoped):
    source = sample_source()
    scoped.load_templates(source)
    scoped.create_namespace("lab/child")
    child = scoped.namespace("child")
    source["resource_templates"][0]["property_groups"]["sample"][0]["default"] = 4
    assert child.load_templates(source).templates[0].action == "created"
    assert volume_default(read_template(child)) == 4.0
    assert volume_default(read_template(scoped)) == 1.0


def test_child_template_name_does_not_shadow_top_level(scoped):
    scoped.load_templates(yaml.safe_load(EXAMPLE_YAML))
    result = scoped.load_templates(
        {
            "resource_templates": [
                {"name": "A01", "version": "1.0", "type_names": ["tube"]}
            ]
        }
    )
    assert result.templates[0].action == "created"
    assert (
        scoped.load_templates(
            {
                "resource_templates": [
                    {"name": "A01", "version": "1.0", "type_names": ["tube"]}
                ]
            }
        )
        .templates[0]
        .action
        == "unchanged"
    )


def test_process_templates_load_after_resource_templates(scoped):
    source = yaml.safe_load(EXAMPLE_YAML)
    source = {
        "process_templates": source["process_templates"],
        "resource_templates": source["resource_templates"],
    }
    assert [t.kind for t in scoped.load_templates(source).templates] == [
        "resource_template",
        "resource_template",
        "process_template",
    ]


def test_reload_recovers_from_partial_write(scoped):
    source = sample_source()
    source["process_templates"] = [
        {
            "name": "P",
            "version": "1.0",
            "resource_slots": [
                {"name": "source", "resource_type": "not_a_type", "direction": "input"}
            ],
        }
    ]
    with pytest.raises(RecapValidationError):
        scoped.load_templates(source)
    assert read_template(scoped).status is LifecycleStatus.ACTIVE
    source["process_templates"][0]["resource_slots"][0]["resource_type"] = "sample"
    assert [t.action for t in scoped.load_templates(source).templates] == [
        "unchanged",
        "created",
    ]


def test_file_matches_equivalent_builder_template(scoped):
    from recap.template_files.loader import definition_key

    scoped.create_namespace("lab/py")
    python_scoped = scoped.namespace("py")
    with python_scoped.build_resource_template(
        name="Sample", version="0.0.1", type_names=["sample"]
    ) as b:
        b.add_properties(
            {
                "sample": [
                    {"name": "volume", "type": "float", "default": 1.0, "unit": "uL"}
                ]
            }
        )
        b.finalize()
    scoped.load_templates(sample_source())
    assert definition_key(
        resource_template_draft(read_template(scoped))
    ) == definition_key(resource_template_draft(read_template(python_scoped)))


def test_explicit_generator_registry_is_used(scoped):
    registry = GeneratorRegistry()
    registry.register(
        "tube_rack",
        lambda positions: [
            {"name": f"T{i}", "type_names": ["tube"]} for i in range(positions)
        ],
    )
    source = {
        "resource_templates": [
            {
                "name": "Rack",
                "version": "1.0",
                "type_names": ["rack"],
                "children": [{"generate": "tube_rack", "args": {"positions": 2}}],
            }
        ]
    }
    scoped.load_templates(source, generators=registry)
    assert list(read_template(scoped, "Rack", "1.0").children) == ["T0", "T1"]
    with pytest.raises(KeyError):
        default_generator_registry.get("tube_rack")


def test_plate_load_sends_two_commands(client):
    client.create_namespace("lab")
    scoped = client.namespace("lab")
    source = yaml.safe_load(EXAMPLE_YAML)
    source["resource_templates"] = source["resource_templates"][:1]
    del source["process_templates"]
    source["resource_templates"][0]["children"][0]["args"].update(rows=8, columns=12)
    writer = scoped.connection_state.backend.writer
    with patch.object(
        type(writer),
        "execute_batch",
        autospec=True,
        side_effect=type(writer).execute_batch,
    ) as execute:
        scoped.load_templates(source)
        assert execute.call_count == 2
    assert len(read_template(scoped, "Plate").children) == 96


def test_process_overwrite_and_reload_preserve_slot_semantics(scoped):
    source = yaml.safe_load(EXAMPLE_YAML)
    source["process_templates"][0]["resource_slots"][0]["multiple"] = True
    scoped.load_templates(source, finalize=False)
    source["process_templates"][0]["steps"][0]["parameter_groups"]["transfer"][0][
        "default"
    ] = 2.5
    result = scoped.load_templates(source, overwrite=True)
    assert result.templates[-1].action == "updated"
    assert scoped.load_templates(source).templates[-1].action == "unchanged"
    draft = process_template_draft(
        read_template(scoped, "Transfer", schema=ProcessTemplateSchema)
    )
    assert (
        next(slot for slot in draft.resource_slots if slot.name == "source").multiple
        is True
    )
    assert draft.steps[0].parameter_groups[0].attributes[0].default == 2.5


def test_archived_identical_template_is_unchanged(scoped):
    from recap.exceptions import TemplateMismatchError

    scoped.load_templates(sample_source())
    with scoped.build_resource_template(
        resource_template_id=read_template(scoped).id
    ) as b:
        b.archive()
    assert scoped.load_templates(sample_source()).templates[0].action == "unchanged"
    changed = sample_source()
    changed["resource_templates"][0]["property_groups"]["sample"][0]["default"] = 4
    with pytest.raises(TemplateMismatchError) as error:
        scoped.load_templates(changed, overwrite=True)
    assert error.value.mismatches[0].reason == "locked"


def test_mismatches_are_aggregated(scoped):
    from recap.exceptions import TemplateMismatchError

    source = sample_source()
    other = deepcopy(source["resource_templates"][0])
    other["name"] = "Other"
    source["resource_templates"].append(other)
    scoped.load_templates(source, finalize=False)
    for entry in source["resource_templates"]:
        entry["property_groups"]["sample"][0]["default"] = 4
    with pytest.raises(TemplateMismatchError) as error:
        scoped.load_templates(source)
    assert [m.name for m in error.value.mismatches] == ["Sample", "Other"]
