import warnings
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, create_model
from sqlalchemy.exc import NoResultFound

from recap.client.backend import ClientBackend
from recap.commands.models import (
    CommandContext,
    CopyProcessRun,
    CreateProcessRun,
    CreateProcessTemplate,
    SetLifecycleStatus,
    UpdateProcessRun,
    UpdateProcessTemplate,
)
from recap.dsl.attribute_builder import AttributeGroupBuilder
from recap.dsl.builder_state import BuilderChanges, BuilderTransactionState
from recap.dsl.drafts import (
    RESOURCE_IDS_BY_NAME,
    AttributeDraft,
    AttributeGroupDraft,
    ChildStepDraft,
    ProcessRunDraft,
    ProcessRunStepDraft,
    ProcessTemplateDraft,
    ResourceSlotDraft,
    StepTemplateDraft,
    draft_copy,
)
from recap.dsl.query import QuerySpec
from recap.exceptions import (
    ExistingProcessRunError,
    ExistingProcessRunWarning,
    ExistingProcessTemplateError,
    ExistingProcessTemplateWarning,
    RecapNotFoundError,
)
from recap.lifecycle import LifecycleStatus
from recap.schemas.attribute import AttributeTemplateValidator
from recap.schemas.namespace import NamespaceContext
from recap.schemas.process import (
    ProcessRunSchema,
    ProcessTemplateRef,
    ProcessTemplateSchema,
)
from recap.schemas.resource import ResourceAssignmentSchema, ResourceSchema
from recap.schemas.step import StepSchema, StepTemplateRef
from recap.utils.dsl import (
    attribute_group_payload,
    bind_attribute_observers,
    build_step_parameters_model,
    lock_instance_fields,
    mark_attribute_groups_changed,
    read_only_view,
)
from recap.utils.general import Direction


@dataclass(frozen=True)
class _ChildStepIdentity:
    name: str
    parent_id: UUID | None
    process_run_id: UUID | None
    template_id: UUID
    resource_roles: frozenset[str]


@dataclass(frozen=True)
class _ProcessRunBaseline:
    """Independent editable payloads and identities, without referenced graphs."""

    description: str
    assignments: dict[str, tuple[UUID, ...]]
    steps: dict[str, dict]
    children: dict[UUID, _ChildStepIdentity]

    @classmethod
    def from_model(cls, model):
        return cls(
            description=model.description,
            assignments=ProcessRunBuilder._assignment_ids(model),
            steps=ProcessRunBuilder._model_steps_payload(model),
            children={
                child.id: _ChildStepIdentity(
                    child.name,
                    child.parent_id,
                    child.process_run_id,
                    child.template.id,
                    frozenset(child.resources),
                )
                for parent in model.steps.values()
                for child in parent.children.values()
            },
        )


class ProcessTemplateBuilder:
    """Builder for process templates, resource slots, and step templates.

    Context-manager exit commits clean work and rolls back exceptions. Existing
    templates load by UUID; ``on_existing`` controls identity reuse, while draft
    validation reports invalid slots, steps, or parameters before submission.
    """

    def __init__(  # noqa: C901
        self,
        name: str | None,
        version: str | None,
        *,
        backend: ClientBackend,
        namespace_context: NamespaceContext,
        command_context: CommandContext,
        process_template_id: UUID | None = None,
        on_existing: Literal["silent", "warn", "raise"] = "warn",
    ):
        self.backend = backend
        self.namespace_context = namespace_context
        self._command_context = command_context
        self._submitted = False
        self._last_draft = None
        self._transaction = BuilderTransactionState()
        self._expected_revision = 1
        self._draft_labels: list[str] = []
        self._draft_resource_slots: list[ResourceSlotDraft] = []
        self._draft_steps: list[StepTemplateBuilder] = []
        if on_existing not in {"silent", "warn", "raise"}:
            raise ValueError("on_existing must be one of: 'silent', 'warn', 'raise'")
        self.on_existing = on_existing
        self.name = name
        self.version = version
        self._template: ProcessTemplateRef | None = None
        self._is_new_template = process_template_id is None
        self._draft_model: ProcessTemplateSchema | None = None
        self._resource_slots = {}
        self._current_step_builder = None
        if process_template_id is not None:
            self._initialize_command_update(process_template_id)
        elif name is None or version is None:
            raise ValueError(
                "name and version are required to create a process template"
            )
        else:
            self._template = ProcessTemplateRef.model_construct(
                id=uuid4(),
                create_date=None,
                modified_date=None,
                namespace_id=self.namespace_context.id,
                status=LifecycleStatus.MUTABLE,
                revision=1,
                name=name,
                version=version,
                labels=[],
            )
            existing = self.backend.query(
                ProcessTemplateSchema,
                QuerySpec(
                    filters={"name": name, "version": version},
                    preloads=["step_templates", "resource_slots"],
                    include_mutable=True,
                ),
                namespace_path=self.namespace_context.path,
            )
            if existing:
                if on_existing == "raise":
                    raise ExistingProcessTemplateError(
                        f"Process template {name!r} version {version!r} already exists"
                    )
                if on_existing == "warn":
                    warnings.warn(
                        f"Process template {name!r} version {version!r} already exists and will be reused; bump the version",
                        ExistingProcessTemplateWarning,
                        stacklevel=2,
                    )
                self._template = existing[0]
                self._expected_revision = existing[0].revision
                self._initialize_command_update(existing[0].id)

    def __enter__(self):
        self._transaction.enter()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._transaction.exit(exc_type):
            self._flush()

    def save(self):
        if not self._transaction.in_context:
            raise RuntimeError("Builder changes require a context manager")
        return self._flush()

    def changes(self) -> BuilderChanges:
        draft = self._build_draft()
        return BuilderChanges(
            fields={"draft": draft.model_dump(mode="json")}
            if draft != self._last_draft
            else {},
            lifecycle=self._transaction.pending_lifecycle,
        )

    def _flush(self):
        draft = self._build_draft()
        if draft != self._last_draft:
            command = (
                CreateProcessTemplate(
                    namespace_path=self.namespace_context.path, draft=draft
                )
                if self._is_new_template
                else UpdateProcessTemplate(
                    template_id=self._template.id,
                    expected_revision=self._expected_revision,
                    draft=draft,
                )
            )
            result = self.backend._execute(command, self._command_context)
            if result is None:
                return self
            self._template = result
            self._expected_revision = result.revision
            self._last_draft = draft
            self._submitted = True
        elif self._template is not None:
            self._last_draft = draft

        pending = self._transaction.pending_lifecycle
        if pending is None:
            return self
        self._ensure_template()
        result = self.backend._execute(
            SetLifecycleStatus(
                object_type="process_template",
                object_id=self.template.id,
                expected_revision=self._template.revision,
                status=pending.value,
            ),
            self._command_context,
        )
        if isinstance(result, ProcessTemplateSchema):
            self._template = result
            self._expected_revision = result.revision
            self._transaction.clear_lifecycle()
        return self

    def finalize(self):
        self._transaction.request_lifecycle(LifecycleStatus.ACTIVE)
        return self

    def archive(self):
        self._transaction.request_lifecycle(LifecycleStatus.ARCHIVED)
        return self

    @property
    def template(self) -> ProcessTemplateRef:
        if not self._template:
            raise RuntimeError(
                "Call .save() first or construct template via builder methods"
            )
        return self._template

    def _ensure_template(self):
        if self._template:
            return
        self.save()

    def add_resource_slot(
        self,
        name: str,
        resource_type: str,
        direction: Direction,
        create_resource_type=False,
        required: bool = True,
        multiple: bool = False,
    ) -> "ProcessTemplateBuilder":
        """Add typed input/output resource slot after validating direction."""
        existing = next(
            (slot for slot in self._draft_resource_slots if slot.name == name), None
        )
        if existing is not None:
            if (
                existing.resource_type != resource_type
                or existing.direction != direction
                or existing.multiple != multiple
            ):
                raise ValueError(
                    f"ResourceSlot {name} already exists with different type/direction"
                )
            return self
        self._draft_resource_slots.append(
            ResourceSlotDraft(
                name=name,
                resource_type=resource_type,
                direction=direction,
                create_resource_type=create_resource_type,
                required=required,
                multiple=multiple,
            )
        )
        return self

    def add_step(
        self,
        name: str,
    ):
        """Open builder for a named process step."""
        existing = next(
            (step for step in self._draft_steps if step._draft_name == name), None
        )
        if existing is not None:
            return existing
        builder = StepTemplateBuilder(parent=self, draft_name=name)
        self._draft_steps.append(builder)
        return builder

    def get_model(self, *, update: bool = False) -> ProcessTemplateSchema:
        """
        Return a pydantic model for the process template, optionally reloading
        from the backend first. Critical fields are locked against mutation.
        """
        if (update and self._transaction.in_context) or (
            self._template is None and self._transaction.in_context
        ):
            self.save()
        if not isinstance(self._template, ProcessTemplateSchema):
            raise RuntimeError("Command backend did not return process template")
        return lock_instance_fields(
            draft_copy(self._template),
            {"id", "create_date", "modified_date", "version"},
        )

    def set_model(self, model: ProcessTemplateSchema | ProcessTemplateRef):
        """Replace working template after verifying UUID identity."""
        if self._template is None:
            raise RuntimeError("Template not initialized")
        if model.id != self._template.id:
            raise ValueError("ID for this ProcessTemplate does not match the builder")
        self._draft_model = draft_copy(model)
        if isinstance(model, ProcessTemplateSchema):
            self.name = model.name
            self.version = model.version
            self._draft_labels = list(model.labels)
        self._submitted = False

    def _build_draft(self) -> ProcessTemplateDraft:
        if self._draft_model is not None:
            model = self._draft_model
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
        return ProcessTemplateDraft(
            id=self._template.id,
            name=self.name,
            version=self.version,
            labels=self._draft_labels,
            resource_slots=self._draft_resource_slots,
            steps=[step._build_draft() for step in self._draft_steps],
        )

    def _initialize_command_update(self, process_template_id: UUID) -> None:
        self._is_new_template = False
        templates = self.backend.query(
            ProcessTemplateSchema,
            QuerySpec(
                filters={"id": process_template_id},
                preloads=["step_templates", "resource_slots"],
                include_mutable=True,
            ),
            namespace_path=self.namespace_context.path,
        )
        if not templates:
            raise RecapNotFoundError(
                f"ProcessTemplate with id {process_template_id} not found"
            )
        template = templates[0]
        self._template = template
        self.name = template.name
        self.version = template.version
        self._expected_revision = template.revision
        self._draft_labels = list(template.labels)
        self._draft_resource_slots = [
            ResourceSlotDraft(
                name=slot.name,
                resource_type=slot.resource_type.name,
                direction=slot.direction,
                required=slot.required,
                multiple=slot.multiple,
            )
            for slot in template.resource_slots
        ]
        for step in template.step_templates.values():
            step_builder = StepTemplateBuilder(parent=self, draft_name=step.name)
            step_builder._draft_role_bindings.update(
                {role: slot.name for role, slot in step.resource_slots.items()}
            )
            for group in step.attribute_group_templates:
                group_builder = DraftAttributeGroupBuilder(group.name, step_builder)
                group_builder._attributes.extend(
                    AttributeDraft(
                        name=attribute.name,
                        type=attribute.value_type,
                        unit=attribute.unit or "",
                        default=attribute.default_value,
                        metadata=attribute.metadata or {},
                    )
                    for attribute in group.attribute_templates
                )
                step_builder._draft_parameter_groups.append(group_builder)
            self._draft_steps.append(step_builder)
        self._last_draft = self._build_draft()
        self._submitted = True


class StepTemplateBuilder:
    """Scoped editor for one step's parameter groups and resource bindings."""

    def __init__(  # noqa: C901
        self,
        parent: ProcessTemplateBuilder,
        step_template: StepTemplateRef | None = None,
        draft_name: str | None = None,
    ):
        self.parent: ProcessTemplateBuilder = parent
        self._draft_name = draft_name
        self._draft_role_bindings: dict[str, str] = {}
        self._draft_parameter_groups: list[DraftAttributeGroupBuilder] = []
        self._template = step_template

    def close_step(self) -> ProcessTemplateBuilder:
        """Return owning process-template builder."""
        return self.parent

    def param_group(
        self, group_name: str
    ) -> "AttributeGroupBuilder[StepTemplateBuilder]":
        """Open parameter-group builder for this step."""
        existing = next(
            (
                group
                for group in self._draft_parameter_groups
                if group.group_name == group_name
            ),
            None,
        )
        if existing is not None:
            return existing
        builder = DraftAttributeGroupBuilder(group_name, self)
        self._draft_parameter_groups.append(builder)
        return builder

    def bind_slot(self, role: str, slot_name: str):
        """Bind process resource slot to step role."""
        self._draft_role_bindings[role] = slot_name
        return self

    def _build_draft(self) -> StepTemplateDraft:
        return StepTemplateDraft(
            name=self._draft_name,
            role_bindings=self._draft_role_bindings,
            parameter_groups=[
                group._build_draft() for group in self._draft_parameter_groups
            ],
        )

    def add_parameters(self, param_def: dict[str, list[dict[str, Any]]]):
        """Validate and add grouped parameter definitions."""
        for group_key, params in param_def.items():
            group = self.param_group(group_key)
            for param in params:
                attribute = AttributeTemplateValidator.model_validate(param)
                group.add_attribute(
                    attribute.name,
                    attribute.type,
                    attribute.unit,
                    attribute.default,
                    metadata=attribute.metadata,
                )
            group.close_group()
        return self


class DraftAttributeGroupBuilder:
    """Draft-only builder for step parameter definitions."""

    def __init__(self, group_name: str, parent: StepTemplateBuilder):
        self.group_name = group_name
        self.parent = parent
        self._attributes: list[AttributeDraft] = []

    def add_attribute(
        self,
        attr_name: str,
        value_type: str,
        unit: str,
        default: Any,
        metadata: dict[str, Any] | None = None,
    ) -> "DraftAttributeGroupBuilder":
        existing = next(
            (item for item in self._attributes if item.name == attr_name), None
        )
        if existing is not None:
            return self
        self._attributes.append(
            AttributeDraft(
                name=attr_name,
                type=value_type,
                unit=unit,
                default=default,
                metadata=metadata or {},
            )
        )
        return self

    def close_group(self) -> StepTemplateBuilder:
        return self.parent

    def _build_draft(self) -> AttributeGroupDraft:
        return AttributeGroupDraft(name=self.group_name, attributes=self._attributes)


class ProcessRunBuilder:
    """Builder for process-run assignments, parameters, and child steps.

    Clean context-manager exit commits and exception exit rolls back local work;
    command-backed remote builders submit validated drafts. UUID loading,
    ``on_existing``, lifecycle methods, and validation errors are preserved.
    Edits to a finalized run create a copy unless ``in_place=True``.
    """

    def __init__(  # noqa: C901
        self,
        name: str | None,
        description: str | None,
        template_name: str | None,
        version: str | None = None,
        *,
        backend: ClientBackend,
        namespace_context: NamespaceContext,
        process_run_id: UUID | None = None,
        on_existing: Literal["silent", "warn", "raise"] = "warn",
        command_context: CommandContext,
        template_id: UUID | None = None,
        in_place: bool = False,
    ):
        if command_context is None:
            raise ValueError("ProcessRunBuilder requires command context")
        self.backend = backend
        self.name = name
        self.description = description
        self.namespace_context = namespace_context
        self.template_name = template_name
        self.version = version
        if on_existing not in {"silent", "warn", "raise"}:
            raise ValueError("on_existing must be one of: 'silent', 'warn', 'raise'")
        self.on_existing = on_existing
        self._command_context = command_context
        self._in_place = in_place
        self._template_id = template_id
        self._process_template = None
        self._submitted = False
        self._save_called = False
        self._transaction = BuilderTransactionState()
        self._draft_assignments: dict[str, tuple[UUID, ...]] = {}
        self._draft_copy_assignments: set[str] = set()
        self._draft_steps: dict[str, dict[str, dict[str, object]]] = {}
        if (
            template_id is None
            and process_run_id is None
            and (template_name is None or version is None)
        ):
            raise ValueError(
                "template_id or process_run_id are required for command-backed builders"
            )
        self._process_run = (
            self._reload_process_run(process_run_id)
            if process_run_id is not None
            else None
        )
        self._draft_process_run = None
        self._dirty = False
        if self._process_run is not None:
            self.name = self._process_run.name
            self.description = self._process_run.description
            # self._template_id = self._process_run.__dict__["template"].id
            self._template_id = self._process_run.template.id
        filters = (
            {"id": self._template_id}
            if self._template_id is not None
            else {"name": self.template_name, "version": self.version}
        )
        templates = self.backend.query(
            ProcessTemplateSchema,
            QuerySpec(
                filters=filters,
                preloads=["step_templates", "resource_slots"],
                include_mutable=True,
            ),
            namespace_path=namespace_context.path,
        )
        if not templates:
            raise ValueError(
                f"Process template {self.template_name!r} version {version!r} not found"
            )
        self._process_template = templates[0]
        self._template_id = self._process_template.id
        if self._process_run is None:
            self._draft_process_run = ProcessRunSchema.model_construct(
                id=uuid4(),
                create_date=None,
                modified_date=None,
                namespace_id=self.namespace_context.id,
                status=LifecycleStatus.MUTABLE,
                revision=1,
                name=self.name,
                description=self.description,
                template=self._process_template,
                steps={},
                assigned_resources={},
            )
        if self._process_run is None:
            existing_runs = self.backend.query(
                ProcessRunSchema,
                QuerySpec(
                    filters={"name": name},
                    preloads=["template", "steps", "steps.parameters", "resources"],
                    include_mutable=True,
                ),
                namespace_path=namespace_context.path,
            )
            if existing_runs:
                if on_existing == "raise":
                    raise ExistingProcessRunError(
                        f"Process run {name!r} already exists"
                    )
                if on_existing == "warn":
                    warnings.warn(
                        f"Process run {name!r} already exists and will be reused",
                        ExistingProcessRunWarning,
                        stacklevel=2,
                    )
                self._process_run = existing_runs[0]
                if not isinstance(self._process_run, ProcessRunSchema):
                    raise TypeError(
                        "Process-run builder requires ProcessRunSchema result"
                    )
                self.name = self._process_run.name
                self.description = self._process_run.description
        self._steps = (
            list(self._process_run.steps.values())
            if self._process_run is not None
            else []
        )
        if self._process_run is not None:
            self._draft_process_run = draft_copy(self._process_run)
            self._submitted = True
        self._baseline = (
            _ProcessRunBaseline.from_model(self._process_run)
            if self._process_run is not None
            else None
        )
        self._draft_assignments = self._assignment_ids(self._draft_process_run)
        self._draft_steps = self._model_steps_payload(self._draft_process_run)
        self._resources = {}
        self._child_additions = []
        self._bind_draft_observers()

    def _bind_draft_observers(self):
        for step in self._draft_process_run.steps.values():
            bind_attribute_observers(step)
            for child in step.children.values():
                bind_attribute_observers(child)

    def __enter__(self):
        self._transaction.enter()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._transaction.exit(exc_type):
            self._save()

    def save(self):
        """Validate and persist current process-run changes."""
        if not self._transaction.in_context:
            raise RuntimeError("Builder changes require a context manager")
        return self._save()

    def _save(self):
        assignments = self._assignment_changes()
        copy_assignments = self._copy_assignment_changes()
        steps = self._step_changes()
        description = self._description_change()
        needs_data = (
            not self._submitted
            or bool(assignments)
            or bool(steps)
            or description is not None
            or bool(self._child_additions)
        )
        result = self._process_run
        if needs_data and self._process_run is None:
            command = CreateProcessRun(
                namespace_path=self.namespace_context.path,
                draft=ProcessRunDraft(
                    id=self._draft_process_run.id,
                    name=self.name,
                    description=self.description,
                    template_id=self._template_id,
                    assignments=assignments,
                    copy_assignments=copy_assignments,
                    steps={
                        name: ProcessRunStepDraft(parameters=value)
                        for name, value in self._draft_steps.items()
                    },
                    child_steps=tuple(self._child_additions),
                ),
            )
        elif (
            needs_data
            and self._process_run.status is not LifecycleStatus.MUTABLE
            and not self._in_place
        ):
            command = CopyProcessRun(
                source_process_run_id=self._process_run.id,
                destination_namespace_path=self.namespace_context.path,
                options={
                    "changes": {
                        "description": description,
                        "assignments": assignments or None,
                        "copy_assignments": copy_assignments,
                        "steps": steps or None,
                        "child_steps": tuple(self._child_additions),
                    }
                },
            )
        elif needs_data:
            command = UpdateProcessRun(
                process_run_id=self._process_run.id,
                expected_revision=self._process_run.revision,
                description=description,
                assignments=assignments or None,
                copy_assignments=copy_assignments,
                steps=steps or None,
                in_place=self._in_place,
                child_steps=tuple(self._child_additions),
            )
        if needs_data:
            result = self.backend._execute(command, self._command_context)
            self._save_called = True
            if not isinstance(result, ProcessRunSchema):
                return self
            self._process_run = result
            self._draft_process_run = draft_copy(result)
            self._baseline = _ProcessRunBaseline.from_model(result)
            self._draft_assignments = self._assignment_ids(result)
            self._draft_copy_assignments.clear()
            self._draft_steps = self._model_steps_payload(result)
            self.name = result.name
            self.description = result.description
            self._steps = list(result.steps.values())
            self._bind_draft_observers()
            self._dirty = False
            self._child_additions = []
            self._submitted = True

        pending = self._pending_lifecycle()
        if pending is not None:
            if self._process_run is None:
                return self
            result = self.backend._execute(
                SetLifecycleStatus(
                    object_type="process_run",
                    object_id=self._process_run.id,
                    expected_revision=self._process_run.revision,
                    status=pending.value,
                ),
                self._command_context,
            )
            if isinstance(result, ProcessRunSchema):
                self._process_run = result
                self._draft_process_run = draft_copy(result)
                self._baseline = _ProcessRunBaseline.from_model(result)
                self._bind_draft_observers()
                self._draft_assignments = self._assignment_ids(result)
                self._draft_steps = self._model_steps_payload(result)
                self._steps = list(result.steps.values())
                self._transaction.clear_lifecycle(owner=self)
        return self

    def finalize(self):
        """Transition process run to ACTIVE/finalized state."""
        self._transaction.request_lifecycle(LifecycleStatus.ACTIVE, owner=self)
        return self

    def archive(self):
        """Transition process run to ARCHIVED."""
        self._transaction.request_lifecycle(LifecycleStatus.ARCHIVED, owner=self)
        return self

    def changes(self) -> BuilderChanges:
        fields = {}
        assignments = self._assignment_changes()
        steps = self._step_changes()
        description = self._description_change()
        if assignments:
            fields["assignments"] = assignments
        if steps:
            fields["steps"] = steps
        if description is not None:
            fields["description"] = description
        if self._child_additions:
            fields["child_steps"] = tuple(self._child_additions)
        return BuilderChanges(
            fields=fields,
            lifecycle=self._pending_lifecycle(),
        )

    @property
    def process_run(self) -> ProcessRunSchema:
        return self._draft_process_run

    def set_model(self, model: ProcessRunSchema):
        """Replace working run model after verifying UUID identity."""
        if self._process_run is None:
            raise RuntimeError("ProcessRun not initialized")
        if model.id != self._process_run.id:
            raise ValueError("ID for this ProcessRun does not match the builder")
        assignments = self._assignment_ids(model)
        if self._baseline is not None and any(
            not set(ids) <= set(assignments.get(name, ()))
            for name, ids in self._baseline.assignments.items()
        ):
            raise ValueError("Removing an assigned resource is not supported")
        self._validate_step_structure(model)
        self._draft_process_run = draft_copy(model)
        self._bind_draft_observers()
        for parent in self._draft_process_run.steps.values():
            for step in (parent, *parent.children.values()):
                mark_attribute_groups_changed(step)
        self.name = model.name
        self.description = model.description
        self._draft_assignments = assignments
        self._draft_steps = self._model_steps_payload(model)
        self._dirty = True
        self._save_called = False

    def add_child_step(self, child: StepSchema) -> StepSchema:
        parent = next(
            (
                step
                for step in self._draft_process_run.steps.values()
                if step.id == child.parent_id
            ),
            None,
        )
        if parent is None or parent.parent_id is not None:
            raise ValueError(
                "Children require a template-generated parent step in this run"
            )
        if child.process_run_id != self._draft_process_run.id:
            raise ValueError("Child step belongs to another process run")
        if child.template.id != parent.template.id or child.children:
            raise ValueError("Child must use the parent template and have no children")
        if child.name in parent.children:
            raise ValueError("Child step name already exists under parent")
        child_payload = self._model_steps_payload(
            self._draft_process_run.model_copy(update={"steps": {child.name: child}})
        ).get(str(child.id), {})
        inherited = {
            role: self._draft_assignments.get(slot.name)
            for role, slot in parent.template.resource_slots.items()
        }
        unknown_roles = child.resources.keys() - child.template.resource_slots.keys()
        if unknown_roles:
            raise ValueError(
                f"Unknown child resource roles: {', '.join(sorted(unknown_roles))}"
            )
        self._child_additions.append(
            ChildStepDraft(
                id=child.id,
                parent_id=parent.id,
                template_id=parent.template.id,
                name=child.name,
                parameters=child_payload.get("parameters", {}),
                resources={
                    role: ids
                    for role, ids in child_payload.get("resources", {}).items()
                    if inherited.get(role) != ids
                },
            )
        )
        parent.children[child.name] = draft_copy(child)
        bind_attribute_observers(parent.children[child.name])
        self._dirty = True
        return parent.children[child.name]

    def assign_resource(
        # self, resource_slot_name: str, resource_name: str, resource_template_name: str
        self,
        resource_slot_name: str,
        resource: ResourceSchema,
        *,
        copy: bool = False,
    ) -> "ProcessRunBuilder":
        """Assign a visible resource, or explicitly copy a foreign root on save.

        Many slots append distinct resources; single slots replace the draft value.
        ``copy=True`` copies only resources outside this namespace's ancestry.
        Source read and destination resource-write permissions are still required.
        """
        slot = next(
            (
                slot
                for slot in self._process_template.resource_slots
                if slot.name == resource_slot_name
            ),
            None,
        )
        ids = (
            self._draft_assignments.get(resource_slot_name, ())
            if slot is not None and slot.multiple
            else ()
        )
        self._draft_assignments.update(
            RESOURCE_IDS_BY_NAME.validate_python(
                {resource_slot_name: (*ids, resource.id)}
            )
        )
        if copy:
            self._draft_copy_assignments.add(resource_slot_name)
        elif slot is None or not slot.multiple:
            self._draft_copy_assignments.discard(resource_slot_name)
        if slot is not None:
            assignment = ResourceAssignmentSchema(
                slot=read_only_view(slot), resource=read_only_view(resource)
            )
            if slot.multiple:
                assignments = self._draft_process_run.assigned_resources.setdefault(
                    resource_slot_name, []
                )
                if resource.id not in ids:
                    assignments.append(assignment)
                # New children inherit current run assignments; existing child
                # selections stay independent, including deliberate subsets.
                for step in self._draft_process_run.steps.values():
                    for role, bound_slot in step.template.resource_slots.items():
                        if bound_slot.name == resource_slot_name:
                            step.resources[role] = [
                                item.resource for item in assignments
                            ]
            else:
                self._draft_process_run.assigned_resources[resource_slot_name] = (
                    assignment
                )
        self._dirty = True
        self._save_called = False
        return self

    @property
    def steps(self) -> list[StepSchema]:
        if self._process_run is not None and not self._steps:
            self._steps = list(
                self._reload_process_run(self._process_run.id).steps.values()
            )
        return self._steps

    def get_params(  # noqa: C901
        self,
        step_name: str | None = None,
        step_schema: StepSchema | None = None,
    ) -> type[BaseModel]:
        """Return typed parameter model for selected process step."""
        if self._process_run is None:
            self.save()
        if not self._steps:
            self._steps = list(
                self._reload_process_run(self.process_run.id).steps.values()
            )
        if step_name is None and step_schema is None:
            raise ValueError("Provide step_name or step_schema to get params")
        if not step_schema and step_name:
            for step in self._steps:
                if step.name == step_name:
                    step_schema = step
                    break

        if step_schema is None:
            raise NoResultFound("Step not found with name: {step_name} ")
        if isinstance(step_schema.parameters, dict) and not step_schema.parameters:
            self._steps = list(
                self._reload_process_run(self.process_run.id).steps.values()
            )
            step_schema = next(
                (step for step in self._steps if step.name == step_name), step_schema
            )
        required_slots = {
            slot.name for slot in self._process_template.resource_slots if slot.required
        }
        assigned_slots = set(self._draft_assignments)
        if self._process_run is not None:
            assigned_slots.update(self._process_run.assigned_resources)
        missing_slots = required_slots - assigned_slots
        if missing_slots:
            raise ValueError(
                "Process run is missing resources for slots: "
                + ", ".join(sorted(missing_slots))
            )
        parameters = step_schema.parameters
        if isinstance(parameters, dict):
            parameter_fields = tuple(
                (
                    getattr(parameter.template, "slug", None)
                    or parameter.template.name,
                    parameter.template.name,
                )
                for parameter in parameters.values()
            )
            parameters = build_step_parameters_model(
                step_schema.name, parameter_fields
            ).model_validate(parameters)
        model = create_model(
            f"{step_schema.name}Parameters",
            __base__=type(parameters),
            step_name=(Literal[step_schema.name], step_schema.name),
            step_id=(UUID, step_schema.id),
        )
        return model.model_validate(
            {
                **{
                    name: getattr(parameters, name)
                    for name in type(parameters).model_fields
                },
                "step_name": step_schema.name,
                "step_id": step_schema.id,
            }
        )

    def set_params(self, filled_params: type[BaseModel]):
        """Validate and apply typed parameter values in current transaction."""
        step_data: dict[str, dict[str, object]] = {}
        for field_name, field_info in type(filled_params).model_fields.items():
            if field_name in {"step_name", "step_id"}:
                continue
            group = getattr(filled_params, field_name)
            if not isinstance(group, BaseModel):
                continue
            value_model = getattr(group, "values", group)
            values = {}
            for attr_name, attr_info in type(value_model).model_fields.items():
                value = getattr(value_model, attr_name)
                if not hasattr(value, "value"):
                    continue
                values[attr_info.alias or attr_name] = {
                    "value": value.value,
                    "unit": value.unit,
                    "metadata_json": value.metadata_json,
                }
            step_data[field_info.alias or field_name] = values
        child = next(
            (
                child
                for parent in self._draft_process_run.steps.values()
                for child in parent.children.values()
                if child.id == filled_params.step_id
            ),
            None,
        )
        self._draft_steps[str(child.id) if child else filled_params.step_name] = {
            "parameters": step_data
        }
        self._dirty = True
        self._save_called = False
        return self

    @staticmethod
    def _model_steps_payload(model: ProcessRunSchema, baseline=None):
        """Build comparison state with canonical role tuples, not wire values."""
        result = {}
        all_steps = [
            step
            for parent in model.steps.values()
            for step in (parent, *parent.children.values())
        ]
        for step in all_steps:
            groups = {}
            step_key = str(step.id) if step.parent_id is not None else step.name
            if isinstance(step.parameters, BaseModel):
                for group_name, group_info in type(
                    step.parameters
                ).model_fields.items():
                    group = getattr(step.parameters, group_name)
                    group_key = group_info.alias or group_name
                    previous = (
                        (baseline or {})
                        .get(step_key, {})
                        .get("parameters", {})
                        .get(group_key)
                    )
                    groups[group_key] = attribute_group_payload(group, previous)
            result[step_key] = {"parameters": groups}
            if step.parent_id is not None:
                result[str(step.id)]["resources"] = (
                    RESOURCE_IDS_BY_NAME.validate_python(
                        {
                            role: [item.id for item in resource]
                            if isinstance(resource, list)
                            else resource.id
                            for role, resource in step.resources.items()
                        }
                    )
                )
        return result

    def get_model(self, *, update: bool = False) -> ProcessRunSchema:
        """
        Return a pydantic model representing the process run, optionally reloading
        from the backend first. Critical fields are locked against mutation.
        """
        if update:
            self._process_run = self._reload_process_run(self._process_run.id)
            self._draft_process_run = draft_copy(self._process_run)
            self._baseline = _ProcessRunBaseline.from_model(self._process_run)
            self._draft_assignments = self._assignment_ids(self._process_run)
            self._draft_steps = self._model_steps_payload(self._process_run)
            self._bind_draft_observers()
        model = draft_copy(self._draft_process_run or self._process_run)
        return lock_instance_fields(
            model, {"id", "create_date", "modified_date", "template"}
        )

    def _ensure_command_saved(self):
        if not self._submitted:
            self.save()

    def _pending_lifecycle(self):
        return self._transaction.pending_lifecycle_for(self)

    @staticmethod
    def _assignment_ids(model: ProcessRunSchema | None) -> dict[str, tuple[UUID, ...]]:
        if model is None:
            return {}
        return RESOURCE_IDS_BY_NAME.validate_python(
            {
                name: [item.resource.id for item in assignment]
                if isinstance(assignment, list)
                else assignment.resource.id
                for name, assignment in model.assigned_resources.items()
            }
        )

    def _assignment_changes(self) -> dict[str, tuple[UUID, ...]]:
        current = self._draft_assignments
        if self._baseline is None:
            return dict(current)
        baseline = self._baseline.assignments
        return {
            name: resource_id
            for name, resource_id in current.items()
            if baseline.get(name) != resource_id or name in self._draft_copy_assignments
        }

    def _copy_assignment_changes(self) -> tuple[str, ...]:
        return tuple(
            sorted(self._draft_copy_assignments & self._assignment_changes().keys())
        )

    def _step_changes(self):
        self._validate_step_structure(self._draft_process_run)
        persisted_model = self._baseline.steps if self._baseline is not None else {}
        current_model = self._model_steps_payload(
            self._draft_process_run, persisted_model
        )
        for name, value in current_model.items():
            if any(str(draft.id) == name for draft in self._child_additions):
                child = next(
                    child
                    for parent in self._draft_process_run.steps.values()
                    for child in parent.children.values()
                    if str(child.id) == name
                )
                self._child_additions = [
                    draft.model_copy(
                        update={
                            "parameters": value.get("parameters", {}),
                            "resources": RESOURCE_IDS_BY_NAME.validate_python(
                                {
                                    role: ids
                                    for role, ids in value.get("resources", {}).items()
                                    if self._draft_assignments.get(
                                        child.template.resource_slots[role].name
                                    )
                                    != ids
                                }
                            ),
                        }
                    )
                    if str(draft.id) == name
                    else draft
                    for draft in self._child_additions
                ]
                continue
            if value != persisted_model.get(name) or any(
                step.parameters_dirty
                for parent in self._draft_process_run.steps.values()
                for step in (parent, *parent.children.values())
                if (str(step.id) if step.parent_id is not None else step.name) == name
            ):
                self._draft_steps[name] = value
        # Compare canonical tuples before applying legacy singleton wire shapes.
        return {
            name: {
                **value,
                **(
                    {
                        "resources": RESOURCE_IDS_BY_NAME.dump_python(
                            value["resources"], mode="json"
                        )
                    }
                    if "resources" in value
                    else {}
                ),
            }
            for name, value in self._draft_steps.items()
            if self._baseline is None or persisted_model.get(name) != value
        }

    def _validate_step_structure(self, model):
        if self._baseline is None:
            return
        baseline_children = self._baseline.children
        current_children = {
            child.id: child
            for parent in model.steps.values()
            for child in parent.children.values()
        }
        if not baseline_children.keys() <= current_children.keys():
            raise ValueError("Child deletion is not supported")
        for parent in model.steps.values():
            for name, child in parent.children.items():
                if (
                    child.children
                    or child.parent_id != parent.id
                    or child.template.id != parent.template.id
                ):
                    raise ValueError(
                        "Child parent and template are fixed; grandchildren are not supported"
                    )
                original = baseline_children.get(child.id)
                if original and (
                    name != original.name
                    or child.name != original.name
                    or child.process_run_id != original.process_run_id
                    or child.parent_id != original.parent_id
                    or child.template.id != original.template_id
                ):
                    raise ValueError(
                        "Child identity, name, parent and template are fixed"
                    )
                if original and not original.resource_roles <= child.resources.keys():
                    raise ValueError("Child resource override removal is not supported")

    def _description_change(self):
        if self._baseline is None or self.description != self._baseline.description:
            return self.description
        return None

    def _reload_process_run(self, process_run_id: UUID) -> ProcessRunSchema:
        runs = self.backend.query(
            ProcessRunSchema,
            QuerySpec(
                filters={"id": process_run_id},
                preloads=["template", "steps", "steps.parameters", "resources"],
                include_mutable=True,
            ),
            namespace_path=self.namespace_context.path,
        )
        if not runs:
            raise RecapNotFoundError(f"ProcessRun with id {process_run_id} not found")
        return runs[0]
