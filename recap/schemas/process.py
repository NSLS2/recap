"""Pydantic schemas for process templates and process runs.

This module defines the top-level provenance objects:

* :class:`ProcessTemplateSchema` — the workflow blueprint that declares
  ordered steps and resource slots.
* :class:`ProcessRunSchema` — a concrete execution of a template, carrying
  live step parameter values, assigned resources, and provenance metadata.
* :class:`ProcessTemplateRef` and :class:`ProcessRunRef` — lightweight
  reference types used to avoid circular serialisation.
"""

from typing import Annotated, ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from recap.dsl.drafts import ChildStepDraft, ProcessRunStepDraft, ResourceIds
from recap.run_resource import INPUT_RUNS_SLOT
from recap.schemas.common import (
    SIMPLE_FIELD,
    LoadAwareMixin,
    NamespaceOwnedFields,
    NormalizedLabels,
)
from recap.schemas.resource import ResourceAssignmentSchema, ResourceSlotSchema
from recap.schemas.step import StepSchema, StepTemplateSchema


class ProcessTemplateRef(NamespaceOwnedFields):
    """Lightweight reference to a process template.

    Used inside :class:`ProcessRunRef` and similar contexts where the full
    :class:`ProcessTemplateSchema` (including all step and slot details) is
    not required.

    Attributes:
        name: Human-readable template name.
        version: Version string (e.g. ``"1.0"``).
    """

    name: Annotated[str, SIMPLE_FIELD]
    version: Annotated[str, SIMPLE_FIELD]
    labels: NormalizedLabels = []


class ProcessTemplateSchema(LoadAwareMixin, NamespaceOwnedFields):
    """Blueprint for a workflow, defining its ordered steps and resource slots.

    A :class:`ProcessTemplateSchema` is created once and reused across
    multiple :class:`ProcessRunSchema` instances.  It declares:

    * An ordered set of :class:`~recap.schemas.step.StepTemplateSchema`
      instances that represent the phases of the workflow.
    * A list of :class:`~recap.schemas.resource.ResourceSlotSchema` entries
      that specify which resource types can be assigned to the process and
      in which direction (input / output).

    Attributes:
        name: Unique human-readable template name.
        version: Version string (e.g. ``"1.0"``).
        is_active: When ``False`` the template is retired and new runs cannot
            be created against it.
        step_templates: Ordered mapping of step name →
            :class:`~recap.schemas.step.StepTemplateSchema`.
        resource_slots: List of
            :class:`~recap.schemas.resource.ResourceSlotSchema` entries
            declaring the typed input/output slots.
    """

    name: Annotated[str, SIMPLE_FIELD]
    version: Annotated[str, SIMPLE_FIELD]
    labels: NormalizedLabels = []
    step_templates: dict[str, StepTemplateSchema] = {}
    resource_slots: list["ResourceSlotSchema"] = []
    _relation_fields = frozenset({"step_templates", "resource_slots"})

    def set_loaded_relations(self, loaded_relations, *, on_unloaded="warn"):
        LoadAwareMixin.set_loaded_relations(
            self, loaded_relations, on_unloaded=on_unloaded
        )
        return self


class ProcessRunRef(NamespaceOwnedFields):
    """Lightweight reference to a process run.

    Used in list views or parent-link contexts where the full
    :class:`ProcessRunSchema` (with steps and assigned resources) is not
    needed.

    Attributes:
        name: Display name of the run.
        description: Free-text description.
        namespace_id: UUID of the owning Namespace.
        template: Lightweight :class:`ProcessTemplateRef` identifying which
            template was used.
    """

    name: Annotated[str, SIMPLE_FIELD]
    description: Annotated[str, SIMPLE_FIELD] = ""
    template: ProcessTemplateSchema | None = None


class ProcessRunCopyChanges(BaseModel):
    description: str | None = None
    assignments: dict[str, ResourceIds] | None = None
    copy_assignments: tuple[str, ...] = ()
    steps: dict[str, ProcessRunStepDraft | dict[str, dict[str, object]]] | None = None
    child_steps: tuple[ChildStepDraft, ...] = ()


class ProcessRunCopyOptions(BaseModel):
    changes: ProcessRunCopyChanges = Field(default_factory=ProcessRunCopyChanges)


class ProcessRunSchema(LoadAwareMixin, NamespaceOwnedFields):
    """A concrete execution of a :class:`ProcessTemplateSchema`.

    A :class:`ProcessRunSchema` is the primary provenance record.  It links
    together:

    * The workflow that was executed (``template``).
    * The resources that were used (``assigned_resources``).
    * The parameter values captured at each step (``steps``).
    * The namespace it belongs to (``namespace_id``).

    Chain multiple process runs by using the output resource of one run as
    the input of the next, creating a queryable provenance graph.

    Attributes:
        name: Display name for this run (e.g. ``"Run 001"``).
        description: Free-text description of what this run represents.
        namespace_id: UUID of the owning Namespace.
        template: The :class:`ProcessTemplateSchema` this run instantiates.
        steps: Mapping of step name → :class:`~recap.schemas.step.StepSchema`
            with live parameter values.
        assigned_resources: Mapping of slot name →
            :class:`~recap.schemas.resource.ResourceAssignmentSchema`
            binding resources to their slots.  Keyed by
            :attr:`~recap.schemas.resource.ResourceSlotSchema.name` so that
            a specific assignment can be retrieved directly, e.g.
            ``run.assigned_resources["crystal_plate"]``.
    """

    name: Annotated[str, SIMPLE_FIELD]
    description: Annotated[str, SIMPLE_FIELD] = ""
    copied_from_id: Annotated[UUID | None, SIMPLE_FIELD] = None
    template: ProcessTemplateSchema | None = None
    steps: dict[str, StepSchema] = {}
    assigned_resources: dict[
        str, ResourceAssignmentSchema | list[ResourceAssignmentSchema]
    ] = {}
    _draft_shared_fields: ClassVar[frozenset[str]] = frozenset({"template"})
    model_config = ConfigDict(arbitrary_types_allowed=True, from_attributes=True)
    _relation_fields = frozenset({"template", "steps", "assigned_resources"})
    # ``assigned_resources`` is populated via ``include('resources')``.
    _include_hints = {"assigned_resources": "resources"}

    @property
    def input_run_ids(self) -> list[UUID]:
        """Referenced input runs in the loaded assignment list's order."""
        return [
            assignment.resource.process_run_id
            for assignment in self.assigned_resources.get(INPUT_RUNS_SLOT, [])
            if assignment.resource.process_run_id is not None
        ]

    @field_validator("steps", mode="before")
    @classmethod
    def _root_steps(cls, steps):
        return {
            step.name if hasattr(step, "name") else key: step
            for key, step in steps.items()
            if (step.parent_id if hasattr(step, "parent_id") else step.get("parent_id"))
            is None
        }

    @field_validator("assigned_resources", mode="before")
    @classmethod
    def _coerce_assigned_resources(cls, v):
        """Group legacy ORM projections by slot while keeping singleton slots scalar."""
        if isinstance(v, list):
            grouped = {}
            for item in v:
                if item.slot.multiple:
                    grouped.setdefault(item.slot.name, []).append(item)
                else:
                    grouped[item.slot.name] = item
            return grouped
        return v

    def set_loaded_relations(
        self,
        loaded_relations: dict[str, bool],
        *,
        on_unloaded: Literal["silent", "warn", "raise"] = "warn",
    ) -> "ProcessRunSchema":
        LoadAwareMixin.set_loaded_relations(
            self, loaded_relations, on_unloaded=on_unloaded
        )
        return self


ProcessTemplateRef = ProcessTemplateSchema  # noqa: F811
ProcessRunRef = ProcessRunSchema  # noqa: F811
ProcessTemplateSchema.model_rebuild(force=True)
ProcessRunSchema.model_rebuild(force=True)
