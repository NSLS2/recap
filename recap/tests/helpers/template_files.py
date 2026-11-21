"""Independent sample definitions shared by template-file tests."""

EXAMPLE_YAML = """
definitions:
  sample: &sample
    - {name: description, type: str}
    - {name: concentration, type: float, unit: mg/mL}
resource_templates:
  - name: Plate
    version: "0.0.1"
    type_names: [container, plate]
    property_groups:
      dimensions:
        - {name: rows, type: int, default: 2}
        - {name: columns, type: int, default: 3}
    children:
      - generate: grid
        args:
          rows: 2
          columns: 3
          child:
            type_names: [container, well]
            property_groups:
              location: [{name: coordinate, type: str, default: "{name}"}]
              sample: [*sample, {name: buffer, type: str}]
  - name: Sample
    version: "0.0.1"
    type_names: [sample]
    property_groups: {sample: *sample}
process_templates:
  - name: Transfer
    version: "0.0.1"
    resource_slots:
      - {name: source, resource_type: sample, direction: input}
      - {name: plate, resource_type: plate, direction: output, required: false}
    steps:
      - name: Dispense
        parameter_groups:
          transfer: [{name: volume, type: float, unit: uL, default: 1}]
        role_bindings: {from: source, to: plate}
"""


def sample_source():
    """Return a fresh mutable document, never shared across tests."""
    return {
        "resource_templates": [
            {
                "name": "Sample",
                "version": "0.0.1",
                "type_names": ["sample"],
                "property_groups": {
                    "sample": [
                        {
                            "name": "volume",
                            "type": "float",
                            "default": 1.0,
                            "unit": "uL",
                        }
                    ]
                },
            }
        ]
    }
