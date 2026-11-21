from pathlib import Path

import yaml


def test_documented_example_loads(command_client):
    page = Path(__file__).parents[3] / "docs/how-to/define-templates-in-files.qmd"
    content = page.read_text()
    example = content.split("```yaml\n", 1)[1].split("```", 1)[0]
    command_client.create_namespace("documented")
    client = command_client.namespace("documented")
    result = client.load_templates(yaml.safe_load(example))
    assert [t.action for t in result.templates] == ["created", "created", "created"]
    assert [
        t.action for t in client.load_templates(yaml.safe_load(example)).templates
    ] == ["unchanged"] * 3
