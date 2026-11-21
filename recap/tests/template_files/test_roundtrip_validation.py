import pytest

from recap.dsl.query import QuerySpec
from recap.exceptions import TemplateFileError
from recap.schemas.process import ProcessTemplateSchema
from recap.schemas.resource import ResourceTemplateSchema
from recap.tests.helpers.template_files import sample_source


@pytest.mark.parametrize("kind", ["resource", "process"])
@pytest.mark.parametrize(
    "timestamp", ["2026-01-02T03:04:05.123456", "2026-01-02T03:04:05+0500"]
)
def test_unreadable_datetime_default_is_rejected_before_writes(
    command_client, kind, timestamp
):
    command_client.create_namespace("validation")
    client = command_client.namespace("validation")
    source = sample_source()
    attribute = {"name": "t", "type": "datetime", "default": timestamp}
    if kind == "resource":
        source["resource_templates"][0]["property_groups"] = {"sample": [attribute]}
    else:
        source["process_templates"] = [
            {
                "name": "P",
                "version": "1.0",
                "steps": [{"name": "Step", "parameter_groups": {"g": [attribute]}}],
            }
        ]
    with pytest.raises(TemplateFileError, match="datetime"):
        client.load_templates(source)
    for schema in (ResourceTemplateSchema, ProcessTemplateSchema):
        assert (
            client.connection_state.backend.query(
                schema,
                QuerySpec(
                    filters={
                        "name": "Sample" if schema is ResourceTemplateSchema else "P"
                    },
                    include_mutable=True,
                    include_archived=True,
                ),
                namespace_path="validation",
            )
            == []
        )


@pytest.mark.parametrize("kind", ["resource", "process"])
@pytest.mark.parametrize("default", [float("nan"), "nan", float("inf"), float("-inf")])
def test_nonfinite_defaults_are_rejected_before_writes(command_client, kind, default):
    command_client.create_namespace("validation")
    client = command_client.namespace("validation")
    source = sample_source()
    attribute = {"name": "x", "type": "float", "default": default}
    if kind == "resource":
        source["resource_templates"][0]["property_groups"] = {"sample": [attribute]}
    else:
        source["process_templates"] = [
            {
                "name": "P",
                "version": "1.0",
                "steps": [{"name": "Step", "parameter_groups": {"g": [attribute]}}],
            }
        ]
    with pytest.raises(TemplateFileError, match="finite"):
        client.load_templates(source, finalize=False)
    assert (
        client.connection_state.backend.query(
            ResourceTemplateSchema,
            QuerySpec(filters={"name": "Sample"}, include_mutable=True),
            namespace_path="validation",
        )
        == []
    )


@pytest.mark.parametrize("default", [[1, [float("nan")]], [{"value": float("inf")}]])
def test_nonfinite_array_defaults_are_rejected_before_writes(command_client, default):
    command_client.create_namespace("validation")
    client = command_client.namespace("validation")
    source = sample_source()
    source["resource_templates"][0]["property_groups"]["sample"] = [
        {"name": "values", "type": "array", "default": default}
    ]
    with pytest.raises(TemplateFileError, match="finite"):
        client.load_templates(source)


@pytest.mark.parametrize("nested", [False, True])
def test_duplicate_type_names_are_rejected_before_writes(command_client, nested):
    command_client.create_namespace("validation")
    client = command_client.namespace("validation")
    source = sample_source()
    entry = source["resource_templates"][0]
    if nested:
        entry["children"] = [{"name": "Child", "type_names": ["sample", "sample"]}]
    else:
        entry["type_names"] = ["sample", "sample"]
    with pytest.raises(TemplateFileError, match="Duplicate.*type"):
        client.load_templates(source)
    assert (
        client.connection_state.backend.query(
            ResourceTemplateSchema,
            QuerySpec(filters={"name": "Sample"}, include_mutable=True),
            namespace_path="validation",
        )
        == []
    )
