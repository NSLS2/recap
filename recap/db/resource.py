from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Column,
    ForeignKey,
    Table,
    UniqueConstraint,
    event,
    inspect,
    literal,
    select,
)
from sqlalchemy.ext.associationproxy import association_proxy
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

from recap.db.namespace import Namespace
from recap.db.process import ResourceAssignment
from recap.lifecycle import LifecycleStatus, validate_transition
from recap.run_resource import (
    PROCESS_RUN_RESOURCE_TEMPLATE_ID,
    PROCESS_RUN_RESOURCE_TEMPLATE_NAME,
    PROCESS_RUN_RESOURCE_TYPE,
)
from recap.utils.database import get_or_create
from recap.utils.general import make_slug

if TYPE_CHECKING:
    from recap.db.attribute import AttributeGroupTemplate

from .base import Base, RevisionedLifecycleMixin, TimestampMixin

# Sentinel for root ResourceTemplate
ROOT_RESOURCE_TEMPLATE_ID = UUID("00000000-0000-0000-0000-000000000001")


def _reject_new(key, _value):
    raise KeyError(
        f"{key!r} is not a valid AttributeValue for this Parameter -"
        "keys are fixed by the template"
    )


class Property(TimestampMixin, Base):
    __tablename__ = "property"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)

    resource_id: Mapped[UUID] = mapped_column(ForeignKey("resource.id"), nullable=False)
    resource: Mapped["Resource"] = relationship(back_populates="properties")

    attribute_group_template_id: Mapped[UUID] = mapped_column(
        ForeignKey("attribute_group_template.id")
    )
    template: Mapped["AttributeGroupTemplate"] = relationship("AttributeGroupTemplate")

    _values = relationship(
        "AttributeValue",
        collection_class=mapped_collection(lambda av: av.template.name),
        back_populates="property",
        cascade="all, delete-orphan",
    )

    values = association_proxy(
        "_values",
        "value",
        creator=_reject_new,
    )

    def __init__(self, *args, **kwargs):
        from .attribute import AttributeValue  # noqa

        template: AttributeGroupTemplate = kwargs.get("template")
        super().__init__(*args, **kwargs)
        for vt in template.attribute_templates:
            AttributeValue(template=vt, property=self)


resource_template_type_association = Table(
    "resource_template_type_association",
    Base.metadata,
    Column(
        "resource_template_id", ForeignKey("resource_template.id"), primary_key=True
    ),
    Column("resource_type_id", ForeignKey("resource_type.id"), primary_key=True),
)


class ResourceTemplate(RevisionedLifecycleMixin, TimestampMixin, Base):
    __tablename__ = "resource_template"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    namespace_id: Mapped[UUID] = mapped_column(
        ForeignKey("namespace.id"), nullable=False
    )
    namespace: Mapped[Namespace] = relationship()
    name: Mapped[str] = mapped_column(nullable=False)
    slug: Mapped[str] = mapped_column(nullable=True)
    version: Mapped[str] = mapped_column(nullable=False, default="1.0")
    labels: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(JSON), nullable=False, default=list
    )

    types: Mapped[list["ResourceType"]] = relationship(
        "ResourceType",
        secondary=resource_template_type_association,
    )
    parent_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("resource_template.id"), nullable=True
    )
    parent: Mapped["ResourceTemplate"] = relationship(
        "ResourceTemplate", back_populates="children", remote_side=[id]
    )

    children: Mapped[dict[str, "ResourceTemplate"]] = relationship(
        "ResourceTemplate",
        back_populates="parent",
        collection_class=mapped_collection(lambda c: c.name),
    )

    attribute_group_templates: Mapped[list["AttributeGroupTemplate"]] = relationship(
        "AttributeGroupTemplate",
        back_populates="resource_template",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint(
            "namespace_id",
            "parent_id",
            "name",
            "version",
            name="uq_resource_template_namespace_parent_name_version",
        ),
    )

    @validates("labels")
    def _normalize_labels(self, key, labels):
        return [make_slug(label) for label in labels]

    @validates("children")
    def _inherit_child_namespace(self, key, child):
        child.namespace = self.namespace
        return child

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


# --- Keep slug always in sync with name ---
@event.listens_for(ResourceTemplate, "before_insert", propagate=True)
def _before_insert_resource_template(mapper, connection, target: ResourceTemplate):
    target.slug = make_slug(target.name)
    # Ensure the root template exists and default top-level templates to it
    if target.name != "__root__" and target.parent_id is None:
        rt_table = ResourceTemplate.__table__
        root_exists = connection.scalar(
            select(rt_table.c.id).where(rt_table.c.id == ROOT_RESOURCE_TEMPLATE_ID)
        )
        if not root_exists:
            connection.execute(
                rt_table.insert().values(
                    id=ROOT_RESOURCE_TEMPLATE_ID,
                    name="__root__",
                    slug="__root__",
                    version="1.0",
                    namespace_id=target.namespace_id,
                    labels=[],
                    parent_id=None,
                )
            )
        target.parent_id = ROOT_RESOURCE_TEMPLATE_ID


@event.listens_for(ResourceTemplate, "before_update", propagate=True)
def _before_update_resource_template(mapper, connection, target: ResourceTemplate):
    target.slug = make_slug(target.name)


class ResourceType(TimestampMixin, Base):
    __tablename__ = "resource_type"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(unique=True, nullable=False)


def ensure_process_run_resource_template(
    session: Session, namespace: Namespace
) -> ResourceTemplate:
    """Ensure the globally identified system template, without moving its owner."""
    template = session.get(ResourceTemplate, PROCESS_RUN_RESOURCE_TEMPLATE_ID)
    if template is not None:
        return template
    resource_type, _ = get_or_create(
        session, ResourceType, {"name": PROCESS_RUN_RESOURCE_TYPE}
    )
    template = ResourceTemplate(
        id=PROCESS_RUN_RESOURCE_TEMPLATE_ID,
        name=PROCESS_RUN_RESOURCE_TEMPLATE_NAME,
        namespace=namespace,
        version="1.0",
        status=LifecycleStatus.ACTIVE,
        types=[resource_type],
    )
    session.add(template)
    session.flush()
    return template


class Resource(RevisionedLifecycleMixin, TimestampMixin, Base):
    __tablename__ = "resource"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    process_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("process_run.id", name="fk_resource_process_run_id"),
        nullable=True,
    )
    namespace_id: Mapped[UUID] = mapped_column(
        ForeignKey("namespace.id"), nullable=False
    )
    namespace: Mapped[Namespace] = relationship()
    name: Mapped[str] = mapped_column(nullable=False)
    slug: Mapped[str | None] = mapped_column(nullable=True, index=True)
    copied_from_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("resource.id"), nullable=True
    )
    copied_from: Mapped["Resource | None"] = relationship(
        "Resource", foreign_keys=[copied_from_id], remote_side=[id]
    )
    resource_template_id: Mapped[UUID] = mapped_column(
        ForeignKey("resource_template.id"), nullable=True
    )
    template: Mapped["ResourceTemplate"] = relationship()
    parent_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("resource.id"), nullable=True
    )
    parent: Mapped["Resource"] = relationship(
        "Resource",
        back_populates="children",
        remote_side=[id],
        foreign_keys=[parent_id],
    )
    children: Mapped[dict[str, "Resource"]] = relationship(
        "Resource",
        back_populates="parent",
        foreign_keys=[parent_id],
        collection_class=mapped_collection(lambda c: c.name),
    )
    properties = relationship(
        "Property",
        collection_class=mapped_collection(lambda p: p.template.name),
        back_populates="resource",
        cascade="all, delete-orphan",
    )
    assignments: Mapped[list["ResourceAssignment"]] = relationship(
        "ResourceAssignment", back_populates="resource", cascade="all, delete-orphan"
    )
    campaigns = association_proxy("assignments", "process_run.campaign")

    def __init__(
        self,
        *args,
        _init_children: bool = True,
        _visited_children: set[UUID] | None = None,
        _max_depth: int = 10,
        **kwargs,
    ):
        resource_template = kwargs.get("template")
        super().__init__(*args, **kwargs)

        if resource_template and _init_children:
            self._initialize_from_resource_template(
                resource_template, _visited_children, _max_depth
            )

    def _initialize_from_resource_template(
        self,
        resource_template: ResourceTemplate | None = None,
        visited: set[UUID] | None = None,
        max_depth: int = 10,
    ):
        """
        Automatically initialize resource from resource_template
        - Use visited to avoid using the same resource_template to prevent cycles
        - max_depth should prevent too many recursions
        - Only add properties if not present
        """
        if not resource_template:
            return

        if max_depth <= 0:
            return

        if visited is None:
            visited = set()

        if resource_template.id in visited:
            return

        visited.add(resource_template.id)
        for prop in self.template.attribute_group_templates:
            if not any(p.template.id == prop.id for name, p in self.properties.items()):
                self.properties[prop.name] = Property(template=prop)

        for child_ct in self.template.children.values():
            if child_ct.id is not None and child_ct.id in visited:
                continue
            child = Resource(
                name=child_ct.name,
                template=child_ct,
                parent=self,
                namespace=self.namespace,
                _init_children=False,
                _visited_children=visited,
                _max_depth=max_depth - 1,
            )
            session = object_session(self)
            if session is not None:
                session.add(child)
            child._initialize_from_resource_template(child_ct, visited, max_depth - 1)

    __table_args__ = (
        UniqueConstraint("process_run_id", name="uq_resource_process_run_id"),
        UniqueConstraint(
            "parent_id",
            "name",
            name="uq_resource_parent_name",
        ),
    )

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


# --- Keep slug always in sync with name ---
@event.listens_for(Resource, "before_insert", propagate=True)
def _before_insert(mapper, connection, target: Resource):
    target.slug = make_slug(target.name)


def _descendant_templates_cte(template_id):
    rt = ResourceTemplate.__table__
    base = select(rt.c.id).where(rt.c.id == template_id).cte(recursive=True)
    descendants = select(rt.c.id).where(rt.c.parent_id == base.c.id)
    return base.union_all(descendants)


def resource_aggregate_root_ids(resource_id):
    """Select the owning root without materializing ancestors or properties."""
    table = Resource.__table__
    ancestors = (
        select(table.c.id, table.c.parent_id)
        .where(table.c.id == resource_id)
        .cte("resource_ownership", recursive=True)
    )
    ancestors = ancestors.union(
        select(table.c.id, table.c.parent_id).join(
            ancestors, table.c.id == ancestors.c.parent_id
        )
    )
    return select(ancestors.c.id).where(ancestors.c.parent_id.is_(None))


def finalizable_resource_ids(resource_id, namespace_id, *, depth):
    """Select a depth-limited resource subtree, pruning archived branches.

    Unlimited traversal uses identity-only UNION to terminate even if malformed
    data contains a cycle. Finite traversal carries the distance from the root.
    """
    table = Resource.__table__
    columns = [table.c.id]
    if depth is not None:
        columns.append(literal(0).label("depth"))
    tree = (
        select(*columns)
        .where(
            table.c.id == resource_id,
            table.c.namespace_id == namespace_id,
            table.c.status != LifecycleStatus.ARCHIVED,
        )
        .cte("finalizable_resources", recursive=True)
    )
    child_columns = [table.c.id]
    if depth is not None:
        child_columns.append(tree.c.depth + 1)
    children = (
        select(*child_columns)
        .join(tree, table.c.parent_id == tree.c.id)
        .where(
            table.c.namespace_id == namespace_id,
            table.c.status != LifecycleStatus.ARCHIVED,
        )
    )
    if depth is not None:
        children = children.where(tree.c.depth < depth)
    return select(tree.union(children).c.id)


@event.listens_for(Resource, "before_update", propagate=True)
def _before_update(mapper, connection, target: Resource):
    target.slug = make_slug(target.name)
    if inspect(target).attrs.namespace_id.history.has_changes():
        raise ValueError("namespace_id is immutable")


@event.listens_for(ResourceTemplate, "before_update", propagate=True)
def _guard_resource_template_namespace_id(mapper, connection, target):
    if inspect(target).attrs.namespace_id.history.has_changes():
        raise ValueError("namespace_id is immutable")
