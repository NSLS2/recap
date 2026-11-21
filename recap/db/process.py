import typing
from collections import namedtuple
from collections.abc import Iterable
from contextlib import nullcontext
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Enum,
    ForeignKey,
    Index,
    UniqueConstraint,
    event,
    inspect,
    select,
)
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import (
    Mapped,
    Session,
    mapped_collection,
    mapped_column,
    object_session,
    relationship,
    validates,
)
from sqlalchemy.orm.collections import collection

from recap.db.assignment_collection import (
    AssignmentCollection,
    AssignmentGroup,
    flatten_assignment_groups,
)
from recap.db.namespace import Namespace
from recap.db.step import Step, StepTemplate, StepTemplateEdge
from recap.exceptions import DuplicateResourceError
from recap.lifecycle import LifecycleStatus, validate_transition
from recap.utils.general import Direction, make_slug

from .base import Base, RevisionedLifecycleMixin, TimestampMixin

if typing.TYPE_CHECKING:
    from recap.db.resource import Resource, ResourceType

AssignedResource = namedtuple("AssignedResource", ["slot", "resource"])


class RunStepCollection(mapped_collection(lambda step: step.id)):
    """UUID-keyed storage with compatibility lookup for root step names."""

    def __getitem__(self, key):
        if isinstance(key, str):
            step = next(
                (
                    step
                    for step in self.values()
                    if step.parent_id is None
                    and step.parent is None
                    and step.name == key
                ),
                None,
            )
            if step is not None:
                return step
        return super().__getitem__(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    @collection.internally_instrumented
    def __setitem__(self, key, value, _sa_initiator=None):
        if value.id is None:
            value.id = uuid4()
        super().__setitem__(value.id, value, _sa_initiator=_sa_initiator)


class ProcessTemplate(RevisionedLifecycleMixin, TimestampMixin, Base):
    __tablename__ = "process_template"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    namespace_id: Mapped[UUID] = mapped_column(
        ForeignKey("namespace.id"), nullable=False
    )
    namespace: Mapped[Namespace] = relationship()
    name: Mapped[str] = mapped_column(nullable=False)
    version: Mapped[str] = mapped_column(nullable=False)
    labels: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(JSON), nullable=False, default=list
    )
    step_templates: Mapped[dict[str, "StepTemplate"]] = relationship(
        back_populates="process_template",
        collection_class=mapped_collection(lambda st: st.name),
    )
    edges: Mapped["StepTemplateEdge"] = relationship(
        "StepTemplateEdge",
        primaryjoin=id == StepTemplateEdge.process_template_id,
        cascade="all, delete-orphan",
    )
    resource_slots: Mapped[list["ResourceSlot"]] = relationship(
        "ResourceSlot", back_populates="process_template"
    )
    __table_args__ = (
        UniqueConstraint(
            "namespace_id",
            "name",
            "version",
            name="uq_process_template_namespace_name_version",
        ),
    )

    @validates("labels")
    def _normalize_labels(self, key, labels):
        return [make_slug(label) for label in labels]

    def activate(self, *, bump_revision: bool = True):
        source_status = self.status or LifecycleStatus.MUTABLE
        validate_transition(source_status, LifecycleStatus.ACTIVE)
        if source_status is LifecycleStatus.ACTIVE:
            return
        self.status = LifecycleStatus.ACTIVE
        if bump_revision and inspect(self).persistent and self.revision is not None:
            self.revision += 1

    def archive(self, *, bump_revision: bool = True):
        source_status = self.status or LifecycleStatus.MUTABLE
        validate_transition(source_status, LifecycleStatus.ARCHIVED)
        if source_status is LifecycleStatus.ARCHIVED:
            return
        self.status = LifecycleStatus.ARCHIVED
        if bump_revision and inspect(self).persistent and self.revision is not None:
            self.revision += 1


class ResourceSlot(TimestampMixin, Base):
    __tablename__ = "resource_slot"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column()
    process_template_id: Mapped[UUID] = mapped_column(
        ForeignKey("process_template.id"), nullable=False
    )
    process_template: Mapped[ProcessTemplate] = relationship(
        ProcessTemplate, back_populates="resource_slots"
    )
    resource_type_id: Mapped[UUID] = mapped_column(
        ForeignKey("resource_type.id"), nullable=False
    )
    resource_type: Mapped["ResourceType"] = relationship("ResourceType")
    direction: Mapped[Direction] = mapped_column(
        Enum(Direction, name="direction_enum"), nullable=False
    )
    required: Mapped[bool] = mapped_column(default=True, server_default="1")
    multiple: Mapped[bool] = mapped_column(default=False, server_default="0")

    __table_args__ = (
        UniqueConstraint(
            "process_template_id", "name", name="uq_process_template_name"
        ),
    )


class ProcessRun(RevisionedLifecycleMixin, TimestampMixin, Base):
    __tablename__ = "process_run"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)

    namespace_id: Mapped[UUID] = mapped_column(
        ForeignKey("namespace.id"), nullable=False
    )
    namespace: Mapped[Namespace] = relationship()
    name: Mapped[str] = mapped_column(nullable=False)
    description: Mapped[str] = mapped_column(unique=False, nullable=False)
    copied_from_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("process_run.id"), nullable=True
    )
    copied_from: Mapped["ProcessRun | None"] = relationship(
        "ProcessRun", foreign_keys=[copied_from_id], remote_side=[id]
    )

    process_template_id: Mapped[UUID] = mapped_column(
        ForeignKey("process_template.id"), nullable=False
    )
    template: Mapped[ProcessTemplate] = relationship()

    assignments: Mapped[dict["ResourceSlot", AssignmentGroup]] = relationship(
        "ResourceAssignment",
        primaryjoin="and_(ProcessRun.id==ResourceAssignment.process_run_id, ResourceAssignment.step_id==None)",
        back_populates="process_run",
        cascade="all, delete-orphan",
        collection_class=AssignmentCollection,
    )
    steps: Mapped[dict[str, "Step"]] = relationship(
        back_populates="process_run",
        collection_class=RunStepCollection,
    )
    __table_args__ = (
        Index(
            "uq_process_run_namespace_name_root",
            "namespace_id",
            "name",
            unique=True,
            sqlite_where=(copied_from_id.is_(None)),
        ),
    )

    def __init__(self, *args, **kwargs):
        template: ProcessTemplate | None = kwargs.get("template")
        if template is None:
            raise ValueError("Missing template for ProcessRun")
        step_templates = list(template.step_templates.values())
        super().__init__(*args, **kwargs)
        for step_template in step_templates:
            step = Step(template=step_template, name=step_template.name)
            # Attach via the mapped collection to ensure the dict key is derived
            # from the final name instead of a default/None during construction.
            self.steps[step.name] = step

    def assignments_for(self, slot: ResourceSlot) -> list["ResourceAssignment"]:
        return list(self.assignments.get(slot, ()))

    def assign(self, slot: ResourceSlot, resource: "Resource") -> "ResourceAssignment":
        if slot.process_template is not self.template:
            raise ValueError(
                f"Slot {slot.name} does not belong to process template {self.template.name}"
            )

        # Resource must advertise the slot's type via its template's types
        resource_type_ids = {rt.id for rt in resource.template.types}
        if slot.resource_type_id not in resource_type_ids:
            raise ValueError(
                f"Resource {resource.name} does not match required type for slot {slot.name}"
            )

        existing_rows = self.assignments.get(slot, ())
        for existing in existing_rows:
            if existing.resource is resource or (
                resource.id is not None and existing.resource_id == resource.id
            ):
                return existing
        if not slot.multiple and len(existing_rows) > 0:
            raise ValueError(f"Slot {slot.name} is already occupied in run {self.id}")

        sess = object_session(self)
        with sess.no_autoflush if sess is not None else nullcontext():
            assignment = ResourceAssignment(resource_slot=slot, resource=resource)
            self.assignments.add(assignment)
            # Root steps mirror run defaults; children inherit until explicitly selected.
            for step in self.steps.values():
                if step.parent_id is not None or step.parent is not None:
                    continue
                if not any(
                    binding.resource_slot is slot
                    or (slot.id is not None and binding.resource_slot_id == slot.id)
                    for binding in step.template.bindings.values()
                ):
                    continue
                if any(
                    row.resource is resource
                    or (resource.id is not None and row.resource_id == resource.id)
                    for row in step.assignments.get(slot, ())
                ):
                    continue
                step.assignments.add(
                    ResourceAssignment(
                        process_run=self,
                        resource_slot=slot,
                        resource_slot_id=slot.id,
                        step_id=step.id,
                        resource=resource,
                    )
                )

        return assignment

    @property
    def assigned_resources(self) -> list[AssignedResource]:
        return [
            AssignedResource(slot=row.resource_slot, resource=row.resource)
            for row in self.assignments.rows()
        ]

    def finalize(self, *, bump_revision: bool = True):
        source_status = self.status or LifecycleStatus.MUTABLE
        validate_transition(source_status, LifecycleStatus.ACTIVE)
        if source_status is LifecycleStatus.ACTIVE:
            return
        self.status = LifecycleStatus.ACTIVE
        if bump_revision and inspect(self).persistent and self.revision is not None:
            self.revision += 1

    def archive(self, *, bump_revision: bool = True):
        source_status = self.status or LifecycleStatus.MUTABLE
        validate_transition(source_status, LifecycleStatus.ARCHIVED)
        if source_status is LifecycleStatus.ARCHIVED:
            return
        self.status = LifecycleStatus.ARCHIVED
        if bump_revision and inspect(self).persistent and self.revision is not None:
            self.revision += 1


event.listen(
    ProcessRun.assignments, "bulk_replace", flatten_assignment_groups, include_key=True
)


@event.listens_for(ProcessTemplate, "before_update", propagate=True)
@event.listens_for(ProcessRun, "before_update", propagate=True)
def _guard_process_namespace_id(mapper, connection, target):
    if inspect(target).attrs.namespace_id.history.has_changes():
        raise ValueError("namespace_id is immutable")


class ResourceAssignment(TimestampMixin, Base):
    __tablename__ = "resource_assignment"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    process_run_id: Mapped[UUID] = mapped_column(
        ForeignKey("process_run.id"), nullable=False
    )
    resource_slot_id: Mapped[UUID] = mapped_column(
        ForeignKey("resource_slot.id"), nullable=False
    )
    step_id: Mapped[UUID | None] = mapped_column(ForeignKey("step.id"), nullable=True)
    resource_id: Mapped[UUID] = mapped_column(ForeignKey("resource.id"), nullable=False)

    process_run: Mapped["ProcessRun"] = relationship("ProcessRun")
    resource_slot: Mapped["ResourceSlot"] = relationship()
    resource: Mapped["Resource"] = relationship(
        "Resource", back_populates="assignments"
    )
    step: Mapped["Step | None"] = relationship("Step", back_populates="assignments")

    @validates("resource")
    def _check_resource_namespace_uniqueness(self, key, resource: "Resource"):
        if self.process_run:
            if self.process_run_id is None or self.resource_slot_id is None:
                return resource
            namespace_id = self.process_run.namespace_id
            this_step_id = self.step_id or (
                self.step.id if self.step is not None else None
            )
            this_run_id = self.process_run_id or (
                self.process_run.id if self.process_run is not None else None
            )
            this_slot_id = self.resource_slot_id or (
                self.resource_slot.id if self.resource_slot is not None else None
            )
            for assignment in resource.assignments:
                if assignment is self:
                    continue
                other_run_id = assignment.process_run_id or (
                    assignment.process_run.id
                    if assignment.process_run is not None
                    else None
                )
                other_slot_id = assignment.resource_slot_id or (
                    assignment.resource_slot.id
                    if assignment.resource_slot is not None
                    else None
                )
                if other_run_id is None or other_slot_id is None:
                    continue
                other_step_id = assignment.step_id or (
                    assignment.step.id if assignment.step is not None else None
                )
                # Run-level and step-level assignment pair for the same run/slot
                # represent one logical assignment; allow this combination.
                if (
                    this_run_id is not None
                    and this_slot_id is not None
                    and other_run_id == this_run_id
                    and other_slot_id == this_slot_id
                    and ((this_step_id is None) != (other_step_id is None))
                ):
                    continue
                if (
                    assignment.process_run
                    and assignment.process_run.namespace_id == namespace_id
                    and assignment.resource.parent_id == resource.parent_id
                    and other_step_id == this_step_id
                ):
                    raise DuplicateResourceError(
                        resource.name,
                        assignment.process_run.namespace.path,
                        assignment.process_run.name,
                        assignment.step.name if assignment.step else None,
                    )
        return resource

    __table_args__ = (
        UniqueConstraint(
            "process_run_id",
            "resource_slot_id",
            "step_id",
            "resource_id",
            name="uq_run_slot_step_resource",
        ),
    )


def _relationship_value(obj, name):
    value = getattr(obj, name, None)
    if value is not None:
        return value
    state = inspect(obj)
    if name not in state.attrs:
        return None
    deleted = state.attrs[name].history.deleted
    return deleted[0] if deleted else None


def _resource_root(resource):
    current = resource
    while (parent := _relationship_value(current, "parent")) is not None:
        current = parent
    return current


def resources_frozen_by(  # noqa: C901
    session: Session,
    run: ProcessRun,
    assignments: Iterable[ResourceAssignment] | None = None,
) -> list["Resource"]:
    """Return roots owned by outputs or inputs without another run-level producer.

    Producer lifecycle does not matter. A selected input or any of its ancestors
    may be produced elsewhere; step overrides do not establish that ownership.
    Persisted producer rows are reconciled with the session's unflushed changes.
    """
    from recap.adapter.entity_loading import load_resource_ancestors

    with session.no_autoflush:
        rows = list(run.assignments.rows() if assignments is None else assignments)
        rows = [row for row in rows if row.step_id is None and row.step is None]
        resources = list(
            dict.fromkeys(row.resource for row in rows if row.resource is not None)
        )
        # Pending children can have persisted parents. Prepare all missing lineage
        # together, without loading the resource's assignment backlinks.
        missing = set()
        for resource in resources:
            current = resource
            while current is not None:
                if "parent" in inspect(current).unloaded:
                    if current.parent_id is not None and current.id is not None:
                        missing.add(current.id)
                    break
                current = current.parent
        if missing:
            load_resource_ancestors(session, missing)

        lineage = {}
        for resource in resources:
            ancestors = [resource]
            while (parent := _relationship_value(ancestors[-1], "parent")) is not None:
                ancestors.append(parent)
            lineage[resource] = ancestors
        candidates = {
            ancestor
            for row in rows
            if row.resource is not None
            and row.resource_slot.direction is Direction.input
            for ancestor in lineage[row.resource]
        }
        candidate_ids = {
            resource.id for resource in candidates if resource.id is not None
        }
        producers = {}
        if candidate_ids:
            stmt = (
                select(ResourceAssignment.id, ResourceAssignment.resource_id)
                .join(
                    ResourceSlot, ResourceAssignment.resource_slot_id == ResourceSlot.id
                )
                .where(
                    ResourceAssignment.resource_id.in_(candidate_ids),
                    ResourceAssignment.step_id.is_(None),
                    ResourceSlot.direction == Direction.output,
                )
            )
            if run.id is not None:
                stmt = stmt.where(ResourceAssignment.process_run_id != run.id)
            producers = dict(session.execute(stmt).all())

        deleted = set(session.deleted)
        removed_from_collection = set()
        for owner in tuple(session.dirty):
            if isinstance(owner, ProcessRun):
                removed_from_collection.update(
                    inspect(owner).attrs.assignments.history.deleted
                )
        changed = (
            set(session.new) | set(session.dirty) | deleted | removed_from_collection
        )
        pending_produced = set()

        # Relationship edits do not synchronize their foreign keys until flush;
        # direct FK edits likewise can leave a loaded relationship stale.
        def link(row, name):
            foreign_key = f"{name}_id"
            if inspect(row).attrs[foreign_key].history.has_changes():
                return None, getattr(row, foreign_key)
            value = getattr(row, name)
            return value, value.id if value is not None else getattr(row, foreign_key)

        for row in changed:
            if not isinstance(row, ResourceAssignment):
                continue
            producers.pop(row.id, None)
            if row in deleted:
                continue
            # Collection history also records transfers. Only rows with no
            # surviving mapped owner are orphans; other producers still count.
            if row in removed_from_collection and row.process_run is None:
                continue
            owner, owner_id = link(row, "process_run")
            step, step_id = link(row, "step")
            resource, resource_id = link(row, "resource")
            slot, slot_id = link(row, "resource_slot")
            if slot is None and slot_id is not None:
                slot = session.get(ResourceSlot, slot_id)
            if (
                owner is run
                or (run.id is not None and owner_id == run.id)
                or (owner is None and owner_id is None)
                or step is not None
                or step_id is not None
                or slot is None
                or slot.direction is not Direction.output
            ):
                continue
            if resource in candidates:
                pending_produced.add(resource)
            if resource_id in candidate_ids:
                producers[row] = resource_id
        produced_ids = set(producers.values())
        roots = []
        for row in rows:
            if row.resource is None:
                continue
            ancestors = lineage[row.resource]
            if row.resource_slot.direction is Direction.output or not any(
                ancestor in pending_produced or ancestor.id in produced_ids
                for ancestor in ancestors
            ):
                root = _resource_root(row.resource)
                if root not in roots:
                    roots.append(root)
        return roots


def _resource_template_root(template):
    from recap.db.resource import ROOT_RESOURCE_TEMPLATE_ID

    current = template
    while (
        parent := _relationship_value(current, "parent")
    ) is not None and parent.id != ROOT_RESOURCE_TEMPLATE_ID:
        current = parent
    return current


def _aggregate_root(session, obj):  # noqa: C901
    from recap.db.attribute import (
        AttributeGroupTemplate,
        AttributeTemplate,
        AttributeValue,
    )
    from recap.db.resource import Property, Resource, ResourceTemplate
    from recap.db.step import (
        Parameter,
        Step,
        StepTemplateResourceSlotBinding,
    )

    if isinstance(obj, ProcessTemplate | ProcessRun):
        return obj
    if isinstance(obj, StepTemplate):
        return _relationship_value(obj, "process_template")
    if isinstance(obj, ResourceSlot):
        return _relationship_value(obj, "process_template")
    if isinstance(obj, StepTemplateResourceSlotBinding):
        step_template = _relationship_value(obj, "step_template")
        return _aggregate_root(session, step_template) if step_template else None
    if isinstance(obj, ResourceTemplate):
        return _resource_template_root(obj)
    if isinstance(obj, AttributeGroupTemplate):
        owner = _relationship_value(obj, "resource_template") or _relationship_value(
            obj, "step_template"
        )
        return _aggregate_root(session, owner) if owner else None
    if isinstance(obj, AttributeTemplate):
        group = _relationship_value(obj, "attribute_group_template")
        return _aggregate_root(session, group) if group else None
    if isinstance(obj, Resource):
        return _resource_root(obj)
    if isinstance(obj, Property):
        resource = _relationship_value(obj, "resource")
        return _resource_root(resource) if resource else None
    if isinstance(obj, AttributeValue):
        prop = _relationship_value(obj, "property")
        if prop is not None:
            return _aggregate_root(session, prop)
        parameter = _relationship_value(obj, "parameter")
        return _aggregate_root(session, parameter) if parameter else None
    if isinstance(obj, Parameter):
        step = _relationship_value(obj, "step")
        return _aggregate_root(session, step) if step else None
    if isinstance(obj, Step):
        return _relationship_value(obj, "process_run")
    return None


def _source_status(root):
    history = inspect(root).attrs.status.history
    return history.deleted[0] if history.deleted else root.status


def _validate_status_change(root):
    history = inspect(root).attrs.status.history
    if history.has_changes() and history.deleted:
        validate_transition(history.deleted[0], root.status)


IN_PLACE_ROOTS_KEY = "recap_in_place_roots"


def allow_in_place_edit(session: Session, root) -> None:
    """Permit explicit edits to one frozen aggregate for this session.

    Explicit ``in_place`` update commands call this before mutating an ACTIVE
    resource graph or finalized process run. Only ACTIVE ``Resource`` or
    ``ProcessRun`` aggregates whose root is registered bypass the provenance
    guard; ARCHIVED roots and templates are still blocked, and lifecycle
    transitions are still validated. The allow-list lives in ``session.info``
    and is discarded with the session.
    """
    if root.id is None:
        raise ValueError("In-place edit requires a persisted aggregate root")
    session.info.setdefault(IN_PLACE_ROOTS_KEY, set()).add(root.id)


@event.listens_for(Session, "before_flush")
def _enforce_provenance_lifecycle(session, flush_context, instances):  # noqa: C901
    from recap.db.resource import Resource

    # Resource creation freezes its template definition. Process-run inputs and
    # outputs freeze only when the run is finalized.
    for obj in tuple(session.new):
        if isinstance(obj, Resource) and obj.template is not None:
            _resource_template_root(obj.template).activate()

    for obj in tuple(session.dirty):
        if not isinstance(obj, ProcessRun) or obj.status is not LifecycleStatus.ACTIVE:
            continue
        history = inspect(obj).attrs.status.history
        if not history.has_changes():
            continue
        if obj.template is not None:
            obj.template.activate()
        for resource in resources_frozen_by(session, obj):
            resource.activate()

    lifecycle_roots = {
        obj
        for obj in session.dirty
        if isinstance(obj, ProcessTemplate | ProcessRun | Resource)
    }
    from recap.db.resource import ResourceTemplate

    lifecycle_roots.update(
        obj for obj in session.dirty if isinstance(obj, ResourceTemplate)
    )
    for root in lifecycle_roots:
        _validate_status_change(root)

    changed = set(session.new) | set(session.dirty) | set(session.deleted)
    in_place_roots = session.info.get(IN_PLACE_ROOTS_KEY, ())
    for obj in changed:
        root = _aggregate_root(session, obj)
        if root is None or root in session.new:
            continue
        source_status = _source_status(root)
        if (
            root.id in in_place_roots
            and isinstance(root, Resource | ProcessRun)
            and source_status is LifecycleStatus.ACTIVE
        ):
            continue
        if source_status is LifecycleStatus.MUTABLE:
            continue
        if isinstance(root, Resource) and isinstance(obj, Resource):
            state = inspect(obj)
            changed_keys = {
                attr.key
                for attr in state.attrs
                if attr.history.has_changes()
                and attr.key
                not in {"assignments", "revision", "status", "modified_date"}
            }
            # Provenance assignments may target a child resource. They change
            # only the relationship, not immutable resource content.
            if not changed_keys and obj not in session.deleted:
                continue
        if obj is root:
            state = inspect(obj)
            changed_keys = {
                attr.key
                for attr in state.attrs
                if attr.history.has_changes()
                and attr.key
                not in {"assignments", "revision", "status", "modified_date"}
            }
            if not changed_keys and obj not in session.deleted:
                continue
        if isinstance(root, ProcessTemplate):
            raise ValueError("Cannot mutate an active process template aggregate")
        if isinstance(root, ProcessRun):
            raise ValueError("Cannot mutate a finalized process run aggregate")
        if isinstance(root, ResourceTemplate):
            raise ValueError("Cannot mutate an active resource template aggregate")
        raise ValueError("Cannot mutate an active resource aggregate")
