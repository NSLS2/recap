from copy import deepcopy

import pytest
import yaml

from recap.exceptions import TemplateFileError
from recap.template_files.generators import GeneratorRegistry, expand_templates, grid
from recap.template_files.models import parse_template_source
from recap.tests.helpers.template_files import EXAMPLE_YAML


def well_definition():
    return {
        "type_names": ["well"],
        "property_groups": {
            "location": [{"name": "coordinate", "type": "str", "default": "{name}"}]
        },
    }


def generated_source(name, args=None):
    return {
        "resource_templates": [
            {
                "name": "Rack",
                "version": "1.0",
                "type_names": ["rack"],
                "children": [{"generate": name, "args": args or {}}],
            }
        ]
    }


def test_grid_names_and_fills_children():
    child = well_definition()
    before = deepcopy(child)
    children = grid(rows=2, columns=3, child=child)
    assert [c["name"] for c in children] == ["A01", "A02", "A03", "B01", "B02", "B03"]
    assert children[3]["property_groups"]["location"][0]["default"] == "B01"
    assert child == before
    children[0]["type_names"].append("extra")
    assert children[1]["type_names"] == ["well"]


def test_grid_custom_name_pattern():
    assert (
        grid(rows=1, columns=1, child=well_definition(), name="{row}-{column}")[0][
            "name"
        ]
        == "A-1"
    )


def test_grid_rejects_unknown_placeholder():
    with pytest.raises(ValueError, match="colmun"):
        grid(rows=1, columns=1, child=well_definition(), name="{colmun}")


def test_grid_rejects_attribute_access_placeholder():
    with pytest.raises(ValueError):
        grid(rows=1, columns=1, child=well_definition(), name="{name.__class__}")


def test_grid_keeps_doubled_braces():
    child = well_definition()
    child["property_groups"]["location"][0]["default"] = "{{x}}"
    assert (
        grid(rows=1, columns=1, child=child)[0]["property_groups"]["location"][0][
            "default"
        ]
        == "{x}"
    )


@pytest.mark.parametrize(
    "rows, columns", [(0, 1), (1, 0), (-1, 1), (True, 1), (1, 1.5)]
)
def test_grid_rejects_invalid_dimensions(rows, columns):
    with pytest.raises(ValueError):
        grid(rows=rows, columns=columns, child=well_definition())


def test_expand_example_file():
    expanded = expand_templates(
        parse_template_source(yaml.safe_load(EXAMPLE_YAML)), GeneratorRegistry()
    )
    assert len(expanded.resource_templates[0].children) == 6
    well = expanded.resource_templates[0].children[0]
    assert well.version == "1.0"
    assert [a.name for a in well.property_groups[1].attributes] == [
        "description",
        "concentration",
        "buffer",
    ]
    assert expanded.process_templates[0].steps[0].role_bindings == {
        "from": "source",
        "to": "plate",
    }


def test_user_generator_builds_heterogeneous_children():
    registry = GeneratorRegistry()
    registry.register(
        "rack",
        lambda: [
            {
                "name": "blank",
                "type_names": ["blank"],
                "property_groups": {"blank": [{"name": "buffer", "type": "str"}]},
            },
            {"name": "sample", "type_names": ["sample"]},
        ],
    )
    expanded = expand_templates(
        parse_template_source(generated_source("rack")), registry
    )
    children = expanded.resource_templates[0].children
    assert children[0].property_groups[0].name == "blank"
    assert children[1].property_groups == ()
    assert children[1].type_names == ("sample",)


def test_hand_written_and_generated_children_mix():
    source = generated_source(
        "grid", {"rows": 1, "columns": 1, "child": well_definition()}
    )
    source["resource_templates"][0]["children"].insert(
        0, {"name": "manual", "type_names": ["tube"]}
    )
    result = expand_templates(parse_template_source(source), GeneratorRegistry())
    assert [c.name for c in result.resource_templates[0].children] == ["manual", "A01"]


def test_unknown_generator_is_rejected():
    with pytest.raises(TemplateFileError, match="Rack.*unknown"):
        expand_templates(
            parse_template_source(generated_source("unknown")), GeneratorRegistry()
        )


@pytest.mark.parametrize(
    "output",
    [
        [{"type_names": ["well"]}],
        [{"name": "a", "type_names": ["well"], "children": [{"generate": "grid"}]}],
        "not children",
    ],
)
def test_generator_output_is_validated(output):
    registry = GeneratorRegistry()
    registry.register("invalid", lambda: output)
    with pytest.raises(TemplateFileError, match="Rack.*invalid"):
        expand_templates(parse_template_source(generated_source("invalid")), registry)


def test_generated_name_clashing_with_sibling_is_rejected():
    source = generated_source(
        "grid", {"rows": 1, "columns": 1, "child": well_definition()}
    )
    source["resource_templates"][0]["children"].append(
        {"name": "A01", "type_names": ["tube"]}
    )
    with pytest.raises(TemplateFileError, match="(?s)Rack.*grid.*Duplicate"):
        expand_templates(parse_template_source(source), GeneratorRegistry())


def test_generator_exception_is_wrapped():
    registry = GeneratorRegistry()

    def broken():
        raise RuntimeError("cannot generate")

    registry.register("broken", broken)
    with pytest.raises(TemplateFileError, match="Rack.*broken"):
        expand_templates(parse_template_source(generated_source("broken")), registry)


def test_registering_existing_name_is_rejected():
    registry = GeneratorRegistry()
    with pytest.raises(ValueError, match="grid"):
        registry.register("grid", lambda: [])
