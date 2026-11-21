"""Explicitly registered client-side functions producing complete children."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from string import Formatter
from typing import Any

from recap.dsl.drafts import (
    AttributeGroupDraft,
    ProcessTemplateDraft,
    ResourceTemplateDraft,
    StepTemplateDraft,
)
from recap.exceptions import TemplateFileError
from recap.template_files.models import ChildEntry, GenerateEntry, TemplateFile
from recap.utils.general import generate_uppercase_alphabets

ChildGenerator = Callable[..., Iterable[Mapping[str, Any]]]


def _format_grid_string(text: str, values: Mapping[str, Any]) -> str:
    for _, field, spec, conversion in Formatter().parse(text):
        if field is not None and (
            field not in values or conversion is not None or "{" in spec
        ):
            raise ValueError(f"Unsupported grid placeholder: {field!r}")
    return text.format_map(values)


def _format_grid_value(value, values):
    if isinstance(value, str):
        return _format_grid_string(value, values)
    if isinstance(value, Mapping):
        return {key: _format_grid_value(item, values) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_format_grid_value(item, values) for item in value]
    return deepcopy(value)


def grid(
    *,
    rows: int,
    columns: int,
    child: Mapping[str, Any],
    name: str = "{row}{column:02d}",
) -> list[dict[str, Any]]:
    """Produce row-major children named A01, A02, ...; interpolate child values.

    Rows are alphabetic (A through Z, then AA, AB, ...). Column indices start
    at one. Only plain row, column, and name placeholders are supported in
    child strings. Literal braces must be doubled. Names use row and column.
    """
    if any(type(n) is not int or n < 1 for n in (rows, columns)):
        raise ValueError("grid rows and columns must be positive integers")
    if "name" in child:
        raise ValueError("grid child must not provide name; use the name pattern")
    children = []
    for row in generate_uppercase_alphabets(rows):
        for column in range(1, columns + 1):
            values = {"row": row, "column": column}
            values["name"] = _format_grid_string(name, values)
            children.append(
                {"name": values["name"], **_format_grid_value(child, values)}
            )
    return children


class GeneratorRegistry:
    """An explicit allowlist of trusted child-generating Python functions."""

    def __init__(self):
        self._generators: dict[str, ChildGenerator] = {"grid": grid}

    def register(self, name: str, generator: ChildGenerator) -> None:
        """Register a callable; duplicate names cannot replace built-ins."""
        if not isinstance(name, str) or not name or not callable(generator):
            raise ValueError("Generators require a nonempty name and a callable")
        if name in self._generators:
            raise ValueError(f"Generator already registered: {name!r}")
        self._generators[name] = generator

    def get(self, name: str) -> ChildGenerator:
        """Resolve a registered name without importing code named by a file."""
        return self._generators[name]


default_generator_registry = GeneratorRegistry()


@dataclass(frozen=True)
class ExpandedTemplates:
    resource_templates: tuple[ResourceTemplateDraft, ...]
    process_templates: tuple[ProcessTemplateDraft, ...]


def _group_drafts(groups):
    return tuple(
        AttributeGroupDraft(name=name, attributes=attributes)
        for name, attributes in groups.items()
    )


def _require_final_child(child: ChildEntry) -> None:
    for nested in child.children:
        if isinstance(nested, GenerateEntry):
            raise ValueError(
                "Generator output must be final; nested generate entries are not allowed"
            )
        _require_final_child(nested)


def _resource_draft(
    entry: ChildEntry, registry: GeneratorRegistry
) -> ResourceTemplateDraft:
    children = []
    generator_names = [
        item.generate for item in entry.children if isinstance(item, GenerateEntry)
    ]
    try:
        for item in entry.children:
            if isinstance(item, GenerateEntry):
                try:
                    output = registry.get(item.generate)(**deepcopy(item.args))
                    for value in output:
                        child = ChildEntry.model_validate(value)
                        _require_final_child(child)
                        children.append(_resource_draft(child, registry))
                except Exception as error:
                    raise TemplateFileError(
                        f"Template {entry.name!r}, generator {item.generate!r}: {error}"
                    ) from error
            else:
                children.append(_resource_draft(item, registry))
        return ResourceTemplateDraft(
            name=entry.name,
            version=entry.version,
            labels=entry.labels,
            type_names=entry.type_names,
            property_groups=_group_drafts(entry.property_groups),
            children=children,
        )
    except ValueError as error:
        raise TemplateFileError(
            f"Template {entry.name!r}, generators {generator_names!r}: {error}"
        ) from error


def expand_templates(
    file: TemplateFile, generators: GeneratorRegistry
) -> ExpandedTemplates:
    """Expand child functions and validate all drafts before database writes."""
    resources = tuple(
        _resource_draft(entry, generators) for entry in file.resource_templates
    )
    processes = []
    for entry in file.process_templates:
        try:
            processes.append(
                ProcessTemplateDraft(
                    name=entry.name,
                    version=entry.version,
                    labels=entry.labels,
                    resource_slots=entry.resource_slots,
                    steps=[
                        StepTemplateDraft(
                            name=step.name,
                            parameter_groups=_group_drafts(step.parameter_groups),
                            role_bindings=step.role_bindings,
                        )
                        for step in entry.steps
                    ],
                )
            )
        except ValueError as error:
            raise TemplateFileError(f"Template {entry.name!r}: {error}") from error
    return ExpandedTemplates(resources, tuple(processes))
