"""Closed models for portable template definitions, without database identity."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictStr,
    field_validator,
    model_validator,
)

from recap.dsl.drafts import AttributeDraft, AttributeGroupDraft, ResourceSlotDraft
from recap.exceptions import TemplateFileError
from recap.schemas.attribute import AttributeTemplateValidator
from recap.template_files.reader import read_template_file

Name = Annotated[StrictStr, Field(min_length=1)]


def _file_attribute(value):
    if isinstance(value, Mapping):
        default = value.get("default")
        if (
            value.get("type") == "datetime"
            and isinstance(default, str)
            and (not default.strip() or default.strip().lower() == "now")
        ):
            raise ValueError(
                "datetime defaults must be explicit timestamps, not 'now' or empty strings"
            )
        validated = AttributeTemplateValidator.model_validate(value)
        return validated.model_dump()
    return value


FileAttribute = Annotated[AttributeDraft, BeforeValidator(_file_attribute)]


def _flatten_attributes(value):
    if isinstance(value, list | tuple):
        return [
            item
            for entry in value
            for item in (entry if isinstance(entry, list | tuple) else (entry,))
        ]
    return value


Attributes = Annotated[tuple[FileAttribute, ...], BeforeValidator(_flatten_attributes)]
Groups = dict[Name, Attributes]


class FileModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GroupedEntry(FileModel):
    @model_validator(mode="after")
    def validate_group_attributes(self):
        for field in ("property_groups", "parameter_groups"):
            for name, attributes in getattr(self, field, {}).items():
                AttributeGroupDraft(name=name, attributes=attributes)
        return self


class GenerateEntry(FileModel):
    generate: Name
    args: dict[str, Any] = Field(default_factory=dict)


class ChildEntry(GroupedEntry):
    name: Name
    version: Name = "1.0"
    type_names: tuple[Name, ...]
    labels: tuple[Name, ...] = ()
    property_groups: Groups = Field(default_factory=dict)
    children: tuple[ChildEntry | GenerateEntry, ...] = ()

    @field_validator("version", mode="before")
    @classmethod
    def require_string_version(cls, value):
        if not isinstance(value, str):
            raise ValueError("version must be a string; quote it in YAML")
        return value


class ResourceTemplateEntry(ChildEntry):
    version: Name


class StepEntry(GroupedEntry):
    name: Name
    parameter_groups: Groups = Field(default_factory=dict)
    role_bindings: dict[Name, Name] = Field(default_factory=dict)


class ProcessTemplateEntry(FileModel):
    name: Name
    version: Name
    labels: tuple[Name, ...] = ()
    resource_slots: tuple[ResourceSlotDraft, ...] = ()
    steps: tuple[StepEntry, ...] = ()

    @field_validator("version", mode="before")
    @classmethod
    def require_string_version(cls, value):
        return ChildEntry.require_string_version(value)


class TemplateFile(FileModel):
    definitions: Any = None
    resource_templates: tuple[ResourceTemplateEntry, ...] = ()
    process_templates: tuple[ProcessTemplateEntry, ...] = ()

    @model_validator(mode="after")
    def validate_template_identities(self):
        for kind in ("resource_templates", "process_templates"):
            seen = set()
            for template in getattr(self, kind):
                key = (template.name, template.version)
                if key in seen:
                    raise ValueError(f"Duplicate {kind} name/version: {key!r}")
                seen.add(key)
        return self


def parse_template_source(source: str | Path | Mapping[str, Any]) -> TemplateFile:
    """Read and validate a supported file path or an already parsed mapping."""
    try:
        data = source if isinstance(source, Mapping) else read_template_file(source)
        return TemplateFile.model_validate(data)
    except ValueError as error:
        if isinstance(error, TemplateFileError):
            raise
        raise TemplateFileError(str(error)) from error
