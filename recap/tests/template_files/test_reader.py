import json

import pytest
import yaml

from recap.exceptions import TemplateFileError
from recap.template_files.reader import read_template_file
from recap.tests.helpers.template_files import EXAMPLE_YAML


def test_reads_yaml_and_json_equally(tmp_path):
    yaml_path = tmp_path / "templates.yaml"
    yaml_path.write_text(EXAMPLE_YAML)
    json_path = tmp_path / "templates.json"
    json_path.write_text(json.dumps(yaml.safe_load(EXAMPLE_YAML)))
    assert read_template_file(yaml_path) == read_template_file(json_path)


def test_duplicate_yaml_key_is_rejected(tmp_path):
    path = tmp_path / "bad.yml"
    path.write_text("resource_templates: []\nresource_templates: []\n")
    with pytest.raises(TemplateFileError, match="Duplicate"):
        read_template_file(path)


def test_duplicate_json_key_is_rejected(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"resource_templates": [], "resource_templates": []}')
    with pytest.raises(TemplateFileError, match="Duplicate"):
        read_template_file(path)


def test_unknown_extension_is_rejected(tmp_path):
    path = tmp_path / "templates.toml"
    path.write_text("")
    with pytest.raises(TemplateFileError, match="toml"):
        read_template_file(path)


def test_top_level_list_is_rejected(tmp_path):
    path = tmp_path / "templates.yaml"
    path.write_text("[]")
    with pytest.raises(TemplateFileError, match="mapping"):
        read_template_file(path)


def test_unsafe_yaml_tag_is_rejected(tmp_path):
    path = tmp_path / "templates.yml"
    path.write_text("!!python/object/apply:builtins.print [unsafe]")
    with pytest.raises(TemplateFileError):
        read_template_file(path)
