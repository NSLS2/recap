from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    TypeAdapter,
    model_serializer,
    model_validator,
)

from recap.run_resource import BUILTIN_SLOT_NAMES
from recap.schemas.attribute import AttributeTemplateValidator, TypeName
from recap.utils.dsl import ReadOnlyMixin, read_only_view
from recap.utils.general import Direction

if TYPE_CHECKING:
    from recap.schemas.attribute import AttributeGroupTemplateSchema
    from recap.schemas.process import ProcessTemplateSchema
    from recap.schemas.resource import ResourceSlotSchema, ResourceTemplateSchema


class DraftModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _as_resource_ids(value: object) -> object:
    """Canonicalize legacy scalar selections and ordered, distinct ID groups."""
    if isinstance(value, UUID | str):
        value = (value,)
    if not isinstance(value, list | tuple):
        return value
    ids = []
    seen = set()
    for item in value:
        item = UUID(item) if isinstance(item, str) else item
        if isinstance(item, UUID):
            if item in seen:
                continue
            seen.add(item)
        ids.append(item)
    return tuple(ids)


def _dump_resource_ids(ids: tuple[UUID, ...]) -> UUID | list[UUID]:
    """Keep singleton wire bodies and fingerprints compatible with scalar IDs."""
    return ids[0] if len(ids) == 1 else list(ids)


ResourceIds = Annotated[
    tuple[UUID, ...],
    BeforeValidator(_as_resource_ids),
    PlainSerializer(_dump_resource_ids),
]
RESOURCE_IDS_BY_NAME = TypeAdapter(dict[str, ResourceIds])


def draft_copy(model: BaseModel) -> BaseModel:
    """Detach owned state while exposing external canonical references read-only.

    Owned objects take precedence over shared references, preserving back-links
    such as a copied child's parent pointing to the copied root.
    """
    if isinstance(model, ReadOnlyMixin):
        return model
    memo = _draft_copy_memo(model)
    # Pydantic's hook registers the model only after copying its fields. Seed
    # the root first so child-to-root back-links cannot create a second root.
    result = object.__new__(type(model))
    memo[id(model)] = result
    copied = model.__deepcopy__(memo)
    for name in (
        "__dict__",
        "__pydantic_extra__",
        "__pydantic_fields_set__",
        "__pydantic_private__",
    ):
        object.__setattr__(result, name, object.__getattribute__(copied, name))
    return result


def _draft_copy_memo(model: BaseModel) -> dict[int, BaseModel]:
    owned = set()
    shared = {}
    visited = set()

    def visit(value, *, external=False):
        if isinstance(value, ReadOnlyMixin):
            return
        if isinstance(value, BaseModel):
            if external:
                shared[id(value)] = value
                return
            if id(value) in owned:
                return
            owned.add(id(value))
            boundary = getattr(type(value), "_draft_shared_fields", frozenset())
            for name in type(value).model_fields:
                visit(value.__dict__.get(name), external=name in boundary)
        elif isinstance(value, dict | list | tuple | set):
            key = (id(value), external)
            if key in visited:
                return
            visited.add(key)
            for item in value.values() if isinstance(value, dict) else value:
                visit(item, external=external)

    visit(model)
    return {
        key: read_only_view(value) for key, value in shared.items() if key not in owned
    }


class AttributeDraft(DraftModel):
    name: str = Field(min_length=1)
    type: TypeName
    unit: str = ""
    default: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_definition(self):
        AttributeTemplateValidator.model_validate(self.model_dump())
        return self


class AttributeGroupDraft(DraftModel):
    name: str = Field(min_length=1)
    attributes: tuple[AttributeDraft, ...] = ()

    @model_validator(mode="after")
    def validate_attribute_names(self):
        _require_unique(self.attributes, "attribute")
        return self


class ResourceSlotDraft(DraftModel):
    name: str = Field(min_length=1)
    resource_type: str = Field(min_length=1)
    direction: Direction
    required: bool = True
    create_resource_type: bool = False
    multiple: bool = False

    @model_serializer(mode="wrap")
    def serialize_slot(self, handler):
        data = handler(self)
        if not self.multiple:
            # Preserve existing single-slot payloads and idempotency fingerprints.
            data.pop("multiple", None)
        return data


class StepTemplateDraft(DraftModel):
    name: str = Field(min_length=1)
    parameter_groups: tuple[AttributeGroupDraft, ...] = ()
    role_bindings: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_group_names(self):
        _require_unique(self.parameter_groups, "parameter group")
        if any(not role or not slot for role, slot in self.role_bindings.items()):
            raise ValueError("Role and resource slot names must not be empty")
        return self


class ProcessTemplateDraft(DraftModel):
    id: UUID | None = None
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    labels: tuple[str, ...] = ()
    resource_slots: tuple[ResourceSlotDraft, ...] = ()
    steps: tuple[StepTemplateDraft, ...] = ()

    @model_validator(mode="after")
    def validate_nested_names_and_references(self):
        for slot in self.resource_slots:
            if slot.name in BUILTIN_SLOT_NAMES:
                raise ValueError(f"Resource slot name {slot.name!r} is reserved")
        _require_unique(self.resource_slots, "resource slot")
        _require_unique(self.steps, "step")
        slot_names = {slot.name for slot in self.resource_slots} | BUILTIN_SLOT_NAMES
        for step in self.steps:
            for role, slot_name in step.role_bindings.items():
                if slot_name not in slot_names:
                    raise ValueError(
                        f"Role {role!r} on step {step.name!r} references unknown "
                        f"resource slot {slot_name!r}"
                    )
        return self


class ResourceTemplateDraft(DraftModel):
    id: UUID | None = None
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    labels: tuple[str, ...] = ()
    type_names: tuple[str, ...] = ()
    property_groups: tuple[AttributeGroupDraft, ...] = ()
    children: tuple[ResourceTemplateDraft, ...] = ()

    @model_validator(mode="after")
    def validate_nested_names(self):
        _require_unique(self.property_groups, "property group")
        _require_unique(self.children, "child template")
        return self


class ProcessRunStepDraft(DraftModel):
    parameters: dict[str, dict[str, Any]] = Field(default_factory=dict)
    resources: dict[str, ResourceIds] = Field(default_factory=dict)


class ChildStepDraft(DraftModel):
    id: UUID
    parent_id: UUID
    template_id: UUID
    name: str = Field(min_length=1)
    parameters: dict[str, dict[str, Any]] = Field(default_factory=dict)
    resources: dict[str, ResourceIds] = Field(default_factory=dict)


class ProcessRunDraft(DraftModel):
    id: UUID | None = None
    name: str = Field(min_length=1)
    description: str
    template_id: UUID
    assignments: dict[str, ResourceIds] = Field(default_factory=dict)
    copy_assignments: tuple[str, ...] = ()
    steps: dict[str, ProcessRunStepDraft] = Field(default_factory=dict)
    child_steps: tuple[ChildStepDraft, ...] = ()


def attribute_group_drafts(
    groups: Iterable[AttributeGroupTemplateSchema],
) -> tuple[AttributeGroupDraft, ...]:
    """Convert loaded attribute groups to detached definition drafts."""
    return tuple(
        AttributeGroupDraft(
            name=group.name,
            attributes=tuple(
                AttributeDraft(
                    name=attribute.name,
                    type=attribute.value_type,
                    unit=attribute.unit or "",
                    default=attribute.default_value,
                    metadata=attribute.metadata or {},
                )
                for attribute in group.attribute_templates
            ),
        )
        for group in groups
    )


def resource_slot_drafts(
    slots: Iterable[ResourceSlotSchema],
) -> list[ResourceSlotDraft, ...]:
    """Convert loaded slots, retaining required and multiplicity semantics."""
    return [
            ResourceSlotDraft(
                name=slot.name,
                resource_type=slot.resource_type.name,
                direction=slot.direction,
                required=slot.required,
                multiple=slot.multiple,
            )
            for slot in template.resource_slots
            if slot.name not in BUILTIN_SLOT_NAMES
        ]


def resource_template_draft(model: ResourceTemplateSchema) -> ResourceTemplateDraft:
    """Convert a loaded resource template and its owned descendants."""
    return ResourceTemplateDraft(
        id=model.id,
        name=model.name,
        version=model.version,
        labels=model.labels,
        type_names=[resource_type.name for resource_type in model.types],
        property_groups=attribute_group_drafts(model.attribute_group_templates),
        children=[resource_template_draft(child) for child in model.children.values()],
    )


def process_template_draft(model: ProcessTemplateSchema) -> ProcessTemplateDraft:
    """Convert a loaded process template, preserving step order and bindings."""
    return ProcessTemplateDraft(
                id=model.id,
                name=model.name,
                version=model.version,
                labels=model.labels,
                resource_slots=[
                    ResourceSlotDraft(
                        name=slot.name,
                        resource_type=slot.resource_type.name,
                        direction=slot.direction,
                        required=slot.required,
                        multiple=slot.multiple,
                    )
                    for slot in model.resource_slots
                    if slot.name not in BUILTIN_SLOT_NAMES
                ],
                steps=[
                    StepTemplateDraft(
                        name=step.name,
                        role_bindings={
                            role: slot.name
                            for role, slot in step.resource_slots.items()
                        },
                        parameter_groups=[
                            AttributeGroupDraft(
                                name=group.name,
                                attributes=[
                                    AttributeDraft(
                                        name=attribute.name,
                                        type=attribute.value_type,
                                        unit=attribute.unit or "",
                                        default=attribute.default_value,
                                        metadata=attribute.metadata or {},
                                    )
                                    for attribute in group.attribute_templates
                                ],
                            )
                            for group in step.attribute_group_templates
                        ],
                    )
                    for step in model.step_templates.values()
                ],
            )

def _require_unique(items, kind: str) -> None:
    seen: set[str] = set()
    for item in items:
        if item.name in seen:
            raise ValueError(f"Duplicate {kind} name: {item.name!r}")
        seen.add(item.name)
