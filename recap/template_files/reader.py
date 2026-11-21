"""Read supported template documents without executing YAML tags."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from recap.exceptions import TemplateFileError
from recap.utils.yaml_loader import UniqueKeyLoader


def _unique_json_mapping(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def read_template_file(path: str | Path) -> dict[str, Any]:
    """Read one YAML or JSON mapping, rejecting duplicate keys."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in {".yaml", ".yml", ".json"}:
        raise TemplateFileError(f"Unsupported template file extension: {suffix!r}")
    try:
        with path.open(encoding="utf-8") as stream:
            if suffix == ".json":
                data = json.load(stream, object_pairs_hook=_unique_json_mapping)
            else:
                data = yaml.load(stream, Loader=UniqueKeyLoader)
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise TemplateFileError(f"{path}: {error}") from error
    if not isinstance(data, Mapping):
        raise TemplateFileError(f"{path}: expected a top-level mapping")
    return dict(data)
