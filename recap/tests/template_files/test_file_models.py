import pytest
import yaml

from recap.exceptions import TemplateFileError
from recap.template_files.models import GenerateEntry, parse_template_source
from recap.tests.helpers.template_files import EXAMPLE_YAML, sample_source


def test_parses_example_file(tmp_path):
    path = tmp_path / "templates.yaml"
    path.write_text(EXAMPLE_YAML)
    file = parse_template_source(path)
    assert len(file.resource_templates) == 2
    assert len(file.process_templates) == 1
    assert isinstance(file.resource_templates[0].children[0], GenerateEntry)
    assert file.resource_templates[0].children[0].generate == "grid"


def test_attribute_lists_flatten_aliases():
    source = yaml.safe_load(EXAMPLE_YAML)
    source["resource_templates"][1]["property_groups"]["sample"] = [
        source["definitions"]["sample"],
        {"name": "buffer", "type": "str"},
    ]
    file = parse_template_source(source)
    assert [a.name for a in file.resource_templates[1].property_groups["sample"]] == [
        "description",
        "concentration",
        "buffer",
    ]


def test_unquoted_version_is_rejected():
    source = yaml.safe_load(
        "resource_templates: [{name: T, type_names: [sample], version: 1.10}]"
    )
    with pytest.raises(TemplateFileError, match="quote"):
        parse_template_source(source)


def test_missing_version_is_rejected():
    source = sample_source()
    del source["resource_templates"][0]["version"]
    with pytest.raises(TemplateFileError, match="version"):
        parse_template_source(source)


@pytest.mark.parametrize("key", ["namespace", "id", "typo"])
def test_unknown_key_is_rejected(key):
    source = sample_source()
    source["resource_templates"][0][key] = "nope"
    with pytest.raises(TemplateFileError, match=key):
        parse_template_source(source)


def test_duplicate_name_and_version_is_rejected():
    source = sample_source()
    source["resource_templates"].append(source["resource_templates"][0])
    with pytest.raises(TemplateFileError, match="Duplicate"):
        parse_template_source(source)


@pytest.mark.parametrize("default", ["now", "NOW", "", "   "])
def test_datetime_default_now_is_rejected(default):
    source = sample_source()
    source["resource_templates"][0]["property_groups"] = {
        "g": [{"name": "t", "type": "datetime", "default": default}]
    }
    with pytest.raises(TemplateFileError, match="datetime"):
        parse_template_source(source)


def test_definitions_only_file_is_empty():
    file = parse_template_source({"definitions": {"unused": 1}})
    assert file.resource_templates == ()
    assert file.process_templates == ()


def test_invalid_default_reports_location():
    source = sample_source()
    source["resource_templates"][0]["property_groups"]["sample"][0]["default"] = (
        "bad float"
    )
    with pytest.raises(TemplateFileError, match="property_groups"):
        parse_template_source(source)
