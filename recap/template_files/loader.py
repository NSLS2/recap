"""Compare expanded definitions and persist through shared client commands."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from recap.commands.models import (
    CommandContext,
    CreateProcessTemplate,
    CreateResourceTemplate,
    SetLifecycleStatus,
    UpdateProcessTemplate,
    UpdateResourceTemplate,
)
from recap.db.resource import ROOT_RESOURCE_TEMPLATE_ID
from recap.dsl.drafts import (
    ProcessTemplateDraft,
    ResourceTemplateDraft,
    process_template_draft,
    resource_template_draft,
)
from recap.dsl.query import QuerySpec
from recap.exceptions import RecapConflictError, TemplateMismatch, TemplateMismatchError
from recap.lifecycle import LifecycleStatus
from recap.schemas.namespace import NamespaceContext
from recap.schemas.process import ProcessTemplateSchema
from recap.schemas.resource import ResourceTemplateSchema
from recap.template_files.generators import GeneratorRegistry, expand_templates
from recap.template_files.models import parse_template_source
from recap.utils.general import from_json_value, make_slug

if TYPE_CHECKING:
    from recap.client.backend import ClientBackend

TemplateDraft = ResourceTemplateDraft | ProcessTemplateDraft
StoredTemplate = ResourceTemplateSchema | ProcessTemplateSchema
TemplateKind = Literal["resource_template", "process_template"]
LoadAction = Literal["created", "updated", "unchanged"]


@dataclass(frozen=True)
class LoadedTemplate:
    """The disposition of one top-level definition in the load result."""

    kind: TemplateKind
    name: str
    version: str
    action: LoadAction


@dataclass(frozen=True)
class TemplateLoadResult:
    """Successful load actions in resource-then-process order."""

    templates: tuple[LoadedTemplate, ...]


def _groups_key(groups):
    return {
        group.name: {
            attribute.name: {
                "type": attribute.type,
                "unit": attribute.unit or "",
                "default": from_json_value(attribute.type, attribute.default),
                "metadata": attribute.metadata or {},
            }
            for attribute in group.attributes
        }
        for group in groups
    }


def definition_key(draft: TemplateDraft) -> dict[str, Any]:
    """Compare definition semantics, not database identities or display ordering.

    Step order is meaningful and retained. Attribute groups, children, slots,
    labels and type tags are compared independently of storage ordering.
    """
    result = {
        "name": draft.name,
        "version": draft.version,
        "labels": sorted(make_slug(label) for label in draft.labels),
    }
    if isinstance(draft, ResourceTemplateDraft):
        result.update(
            type_names=sorted(draft.type_names),
            property_groups=_groups_key(draft.property_groups),
            children={child.name: definition_key(child) for child in draft.children},
        )
    else:
        result.update(
            resource_slots={
                slot.name: {
                    "resource_type": slot.resource_type,
                    "direction": slot.direction,
                    "required": slot.required,
                    "multiple": slot.multiple,
                }
                for slot in draft.resource_slots
            },
            steps=[
                {
                    "name": step.name,
                    "parameter_groups": _groups_key(step.parameter_groups),
                    "role_bindings": dict(step.role_bindings),
                }
                for step in draft.steps
            ],
        )
    return result


@dataclass(frozen=True)
class _LoadEntry:
    kind: TemplateKind
    draft: TemplateDraft
    stored: StoredTemplate | None
    action: LoadAction


def _find_stored(backend, context, draft):
    resource = isinstance(draft, ResourceTemplateDraft)
    schema = ResourceTemplateSchema if resource else ProcessTemplateSchema
    matches = backend.query(
        schema,
        QuerySpec(
            filters={"name": draft.name, "version": draft.version},
            include_mutable=True,
            include_archived=True,
            load_mode="eager",
        ),
        namespace_path=context.path,
    )
    own = [
        item
        for item in matches
        if item.namespace_id == context.id
        and (
            not resource
            or item.parent is None
            or item.parent.id == ROOT_RESOURCE_TEMPLATE_ID
        )
    ]
    if len(own) > 1:
        raise RecapConflictError(
            f"Ambiguous top-level template {draft.name!r} version {draft.version!r}"
        )
    return own[0] if own else None


def _classify(backend, context, expanded, overwrite):
    entries = []
    mismatches = []
    for kind, drafts, convert in (
        ("resource_template", expanded.resource_templates, resource_template_draft),
        ("process_template", expanded.process_templates, process_template_draft),
    ):
        for draft in drafts:
            stored = _find_stored(backend, context, draft)
            action = "created"
            if stored is not None:
                before, after = definition_key(convert(stored)), definition_key(draft)
                fields = tuple(key for key in after if before[key] != after[key])
                action = "unchanged"
                if fields:
                    locked = stored.status is not LifecycleStatus.MUTABLE
                    if locked or not overwrite:
                        mismatches.append(
                            TemplateMismatch(
                                kind,
                                draft.name,
                                draft.version,
                                "locked" if locked else "changed",
                                fields,
                            )
                        )
                    else:
                        action = "updated"
            entries.append(_LoadEntry(kind, draft, stored, action))
    if mismatches:
        raise TemplateMismatchError(tuple(mismatches))
    return entries


def _persist_entry(entry, backend, context, command_context, finalize):
    stored = entry.stored
    resource = entry.kind == "resource_template"
    if entry.action == "created":
        command_type = CreateResourceTemplate if resource else CreateProcessTemplate
        stored = backend._execute(
            command_type(namespace_path=context.path, draft=entry.draft),
            command_context(),
        )
    elif entry.action == "updated":
        command_type = UpdateResourceTemplate if resource else UpdateProcessTemplate
        stored = backend._execute(
            command_type(
                template_id=stored.id,
                expected_revision=stored.revision,
                draft=entry.draft.model_copy(update={"id": stored.id}),
            ),
            command_context(),
        )
    if finalize and stored.status is LifecycleStatus.MUTABLE:
        backend._execute(
            SetLifecycleStatus(
                object_type=entry.kind,
                object_id=stored.id,
                expected_revision=stored.revision,
                status="ACTIVE",
            ),
            command_context(),
        )


def load_templates(
    source: str | Path | Mapping[str, Any],
    *,
    backend: ClientBackend,
    namespace_context: NamespaceContext,
    command_context: Callable[[], CommandContext],
    overwrite: bool,
    finalize: bool,
    generators: GeneratorRegistry,
) -> TemplateLoadResult:
    """Preflight all definitions, then apply existing aggregate commands.

    Whole-file atomicity is not promised. A runtime write failure can leave
    earlier definitions persisted; an equivalent reload is safe to retry.
    """
    expanded = expand_templates(parse_template_source(source), generators)
    entries = _classify(backend, namespace_context, expanded, overwrite)
    for entry in entries:
        _persist_entry(entry, backend, namespace_context, command_context, finalize)
    return TemplateLoadResult(
        tuple(
            LoadedTemplate(
                entry.kind, entry.draft.name, entry.draft.version, entry.action
            )
            for entry in entries
        )
    )
