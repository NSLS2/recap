from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from functools import wraps
from inspect import signature
from typing import Any, Literal
from uuid import UUID, uuid4

from json_merge_patch import merge
from pydantic import BaseModel, RootModel, field_serializer
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, object_session, sessionmaker

from recap.adapter.entity_loading import (
    load_resource_ancestors,
    prepare_graph_rows,
    prepare_lifecycle_links,
    prepare_run_links,
)
from recap.adapter.entity_records import EntityBatch
from recap.authorization.scopes import Scope
from recap.client.permissions import DenialCode
from recap.commands.audit import DurableAuditSink, record_failure_after_rollback
from recap.commands.errors import (
    CommandConflictError,
    CommandError,
    CommandNotFoundError,
    CommandValidationError,
)
from recap.commands.idempotency import command_fingerprint
from recap.commands.models import (
    CommandContext,
    CommandModel,
    SetLifecycleStatus,
)
from recap.commands.registry import COMMAND_REGISTRY
from recap.db.attribute import AttributeGroupTemplate, AttributeTemplate
from recap.db.audit import MutationAuditRepository
from recap.db.base import compare_and_swap_revision
from recap.db.idempotency import IdempotencyRepository
from recap.db.namespace import Namespace, NamespaceRepository
from recap.db.process import (
    ProcessRun,
    ProcessTemplate,
    ResourceAssignment,
    ResourceSlot,
    _resource_root,
    allow_in_place_edit,
    resources_frozen_by,
)
from recap.db.resource import (
    Property,
    Resource,
    ResourceTemplate,
    ResourceType,
    ensure_process_run_resource_template,
    finalizable_resource_ids,
    resource_aggregate_root_ids,
)
from recap.db.step import Step, StepTemplate, StepTemplateResourceSlotBinding
from recap.dsl.drafts import (
    RESOURCE_IDS_BY_NAME,
    ProcessRunDraft,
    ProcessTemplateDraft,
    ResourceIds,
    ResourceTemplateDraft,
)
from recap.exceptions import AuthorizationDenied
from recap.lifecycle import LifecycleStatus, validate_transition
from recap.run_resource import (
    INPUT_RUNS_SLOT,
    PROCESS_RUN_RESOURCE_TEMPLATE_ID,
    PROCESS_RUN_RESOURCE_TYPE,
    THIS_RUN_SLOT,
)
from recap.schemas.attribute import AttributeTemplateValidator
from recap.schemas.namespace import NamespaceSchema
from recap.schemas.process import (
    ProcessRunCopyOptions,
    ProcessRunSchema,
    ProcessTemplateSchema,
)
from recap.schemas.resource import (
    ResourceCopyOptions,
    ResourceSchema,
    ResourceTemplateSchema,
)
from recap.server.audit import AuditOutcome, AuditRecord
from recap.server.errors import ErrorCode
from recap.utils.database import get_or_create
from recap.utils.general import Direction
from recap.utils.namespace import (
    canonicalize_namespace_path,
    is_namespace_ancestor,
    parent_namespace_path,
)


def _model_result_adapter(handler, schema=None):
    """Preserve direct service signatures while adapting committed results."""

    @wraps(handler)
    def model_result(self, *args, **kwargs):
        return self._model_result(handler(self, *args, **kwargs))

    if schema is not None:
        model_result.__annotations__ = {**handler.__annotations__, "return": schema}
        model_result.__signature__ = signature(handler).replace(
            return_annotation=schema
        )
    return model_result


class _CreateFingerprint(BaseModel):
    metadata: dict[str, Any]


class _CreateResourceFingerprint(BaseModel):
    name: str
    template_id: UUID
    parent_id: UUID | None
    properties: dict[str, dict[str, object]] | None


class _UpdateResourceFingerprint(BaseModel):
    name: str | None
    properties: dict[str, dict[str, object]] | None
    expected_revision: int


class _InPlaceUpdateResourceFingerprint(_UpdateResourceFingerprint):
    # Subclass keeps default-update fingerprints byte-identical to pre-feature.
    in_place: Literal[True] = True


class _CreateResourceChildrenFingerprint(_CreateResourceFingerprint):
    children: tuple


class _UpdateResourceChildrenFingerprint(_UpdateResourceFingerprint):
    children: tuple
    in_place: bool


class _UpdateFingerprint(BaseModel):
    metadata: dict[str, Any] | None
    status: LifecycleStatus | None
    expected_revision: int


class _UpdateProcessTemplateFingerprint(BaseModel):
    draft: ProcessTemplateDraft
    expected_revision: int


class _UpdateResourceTemplateFingerprint(BaseModel):
    draft: ResourceTemplateDraft
    expected_revision: int


class _UpdateProcessRunFingerprint(BaseModel):
    description: str | None
    status: str | None
    assignments: dict[str, ResourceIds] | None
    steps: dict[str, Any] | None
    expected_revision: int

    @field_serializer("steps", mode="wrap")
    def serialize_step_resources(self, steps, handler, info):
        data = handler(steps)
        for name, step_data in (steps or {}).items():
            if isinstance(step_data, dict) and "resources" in step_data:
                resources = RESOURCE_IDS_BY_NAME.validate_python(step_data["resources"])
                data[name]["resources"] = RESOURCE_IDS_BY_NAME.dump_python(
                    resources, mode=info.mode
                )
        return data


class _InPlaceUpdateProcessRunFingerprint(_UpdateProcessRunFingerprint):
    in_place: Literal[True] = True


class _ChildStepUpdateFingerprint(_UpdateProcessRunFingerprint):
    child_steps: tuple


class _InPlaceChildStepUpdateFingerprint(_ChildStepUpdateFingerprint):
    in_place: Literal[True] = True


class _CopyAssignmentsUpdateFingerprint(_UpdateProcessRunFingerprint):
    copy_assignments: tuple[str, ...]


class _InPlaceCopyAssignmentsUpdateFingerprint(_CopyAssignmentsUpdateFingerprint):
    in_place: Literal[True] = True


class _CopyChildStepUpdateFingerprint(_ChildStepUpdateFingerprint):
    copy_assignments: tuple[str, ...]


class _InPlaceCopyChildStepUpdateFingerprint(_CopyChildStepUpdateFingerprint):
    in_place: Literal[True] = True


def _effective_resource_status(resource: Resource, root: Resource) -> LifecycleStatus:
    """Return lifecycle status that governs edits to ``resource``.

    Activation marks only the aggregate root, so descendants of an ACTIVE
    root still carry ``MUTABLE`` themselves.
    """
    statuses = {resource.status, root.status}
    if LifecycleStatus.ARCHIVED in statuses:
        return LifecycleStatus.ARCHIVED
    if LifecycleStatus.ACTIVE in statuses:
        return LifecycleStatus.ACTIVE
    return LifecycleStatus.MUTABLE


class _LifecycleFingerprint(BaseModel):
    object_type: str
    status: str
    expected_revision: int


class _RecursiveLifecycleFingerprint(_LifecycleFingerprint):
    recursive_depth: int | None


class CommandService:
    """Execute namespace writes with one owning database transaction."""

    def __init__(self, session_factory: sessionmaker) -> None:
        self._session_factory = session_factory

    def execute(self, command: CommandModel, context: CommandContext):
        return self._model_result(self.execute_batch(command, context))

    def execute_batch(self, command: CommandModel, context: CommandContext):
        """Execute one transaction and return its normalized committed result."""
        registration = COMMAND_REGISTRY.by_command(command)
        handler = getattr(self, registration.batch_service_handler)
        return handler(
            context,
            **{
                field_name: getattr(command, field_name)
                for field_name in type(command).model_fields
            },
        )

    @staticmethod
    def _model_result(result):
        from recap.adapter.entity_records import POLICIES_BY_KIND, EntityBatch
        from recap.client.identity import IdentityMap
        from recap.client.materialization import BatchMaterializer

        if isinstance(result, EntityBatch):
            if len(result.roots) != 1:
                raise CommandValidationError("Command result must contain one root")
            schema = POLICIES_BY_KIND[result.roots[0].kind].schema
            return BatchMaterializer(IdentityMap()).materialize(schema, result)[0]
        return result

    @staticmethod
    def _graph_result(row, schema):
        from recap.adapter.entity_loading import prepare_batch_graph
        from recap.adapter.entity_records import POLICIES_BY_ORM

        policy = POLICIES_BY_ORM[type(row)]
        if policy.schema is not schema:
            raise CommandValidationError("Command result schema does not match handler")
        requested = set(policy.relations)
        if policy.kind == "resource":
            # Match query/hydrator parent-loading semantics; command refreshes
            # must not upgrade previously unloaded parent state incidentally.
            requested.discard("parent")
        if policy.kind == "process_run":
            requested = {"template", "steps", "steps.parameters", "resources"}
        session = object_session(row)
        if session is None:
            raise CommandValidationError("Command result is not attached to a session")
        return prepare_batch_graph(session, [row], schema, requested, "silent")

    @staticmethod
    def _snapshot(result):
        from recap.adapter.entity_records import EntityBatch
        from recap.adapter.transport import encode_query_batch

        if isinstance(result, EntityBatch):
            return encode_query_batch(result, entity=result.roots[0].kind).model_dump(
                mode="json"
            )
        return result.model_dump(mode="json")

    @staticmethod
    def _replay_graph(payload, schema):
        from recap.adapter.transport import FlatQueryResult, decode_query_batch

        # Persisted snapshots outlive wire versions. Strip the old discriminator
        # only here, without relaxing live envelopes or rewriting stored JSON.
        if payload.get("projection") in ("full", "ref"):
            payload = {
                key: value for key, value in payload.items() if key != "projection"
            }
        return decode_query_batch(schema, FlatQueryResult.model_validate(payload))

    def _set_lifecycle_status(
        self,
        context: CommandContext,
        *,
        object_type: str,
        object_id: UUID,
        expected_revision: int,
        status: str,
        recursive_depth: int | None = 0,
    ):
        models = {
            "process_template": (ProcessTemplate, Scope.PROCESS_TEMPLATE_WRITE),
            "resource_template": (ResourceTemplate, Scope.RESOURCE_TEMPLATE_WRITE),
            "resource": (Resource, Scope.RESOURCE_WRITE),
            "process_run": (ProcessRun, Scope.PROCESS_RUN_WRITE),
        }
        model_scope = models.get(object_type)
        if model_scope is None:
            raise CommandValidationError(f"Unsupported lifecycle object: {object_type}")
        model, scope = model_scope
        try:
            target_status = LifecycleStatus(status)
            SetLifecycleStatus(
                object_type=object_type,
                object_id=object_id,
                expected_revision=expected_revision,
                status=status,
                recursive_depth=recursive_depth,
            )
        except ValueError as error:
            raise CommandValidationError(str(error)) from error
        try:
            with self._session_factory.begin() as session:
                obj = session.get(model, object_id)
                if obj is None:
                    raise CommandNotFoundError(f"{object_type} not found")
                self._authorize_scope(
                    context, obj.namespace.path, scope, "set_lifecycle_status"
                )
                self._guard_lifecycle_resources(
                    session, obj, target_status=target_status, depth=recursive_depth
                )
                fingerprint = command_fingerprint(
                    method="POST",
                    route_template="/api/v1/lifecycle/{object_type}/{object_id}",
                    namespace_path=None,
                    source_id=object_id,
                    body=(
                        _RecursiveLifecycleFingerprint(
                            object_type=object_type,
                            status=status,
                            expected_revision=expected_revision,
                            recursive_depth=recursive_depth,
                        )
                        if recursive_depth != 0
                        else _LifecycleFingerprint(
                            object_type=object_type,
                            status=status,
                            expected_revision=expected_revision,
                        )
                    ),
                )
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency,
                    context,
                    fingerprint,
                    lambda _target_id: None,
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    from recap.adapter.entity_records import POLICIES_BY_KIND

                    return self._replay_graph(
                        decision.response, POLICIES_BY_KIND[object_type].schema
                    )
                if (
                    isinstance(obj, Resource)
                    and target_status is LifecycleStatus.ACTIVE
                ):
                    self._finalize_resource_tree(
                        session,
                        obj,
                        expected_revision=expected_revision,
                        depth=recursive_depth,
                    )
                else:
                    validate_transition(obj.status, target_status)
                    prepare_lifecycle_links(
                        session, obj, activating=target_status is LifecycleStatus.ACTIVE
                    )
                    if target_status is LifecycleStatus.ACTIVE:
                        if isinstance(obj, ProcessRun):
                            obj.finalize(bump_revision=False)
                        else:
                            obj.activate(bump_revision=False)
                    else:
                        obj.archive(bump_revision=False)
                    compare_and_swap_revision(
                        session,
                        model,
                        object_id,
                        expected_revision=expected_revision,
                        values={},
                    )
                session.flush()
                session.refresh(obj)
                from recap.adapter.entity_records import POLICIES_BY_KIND

                result = self._graph_result(obj, POLICIES_BY_KIND[object_type].schema)
                if decision is not None:
                    idempotency.complete(
                        decision,
                        target_id=str(obj.id),
                        response=self._snapshot(result),
                    )
                self._emit_success(
                    session,
                    context,
                    "set_lifecycle_status",
                    str(object_id),
                    resource_type=object_type,
                )
                return result
        except Exception as error:
            self._emit_failure(
                context,
                "set_lifecycle_status",
                str(object_id),
                error,
                resource_type=object_type,
            )
            raise

    @staticmethod
    def _guard_lifecycle_resources(session, obj, *, target_status, depth):
        CommandService._guard_managed_resource(obj)
        if (
            isinstance(obj, Resource)
            and target_status is LifecycleStatus.ACTIVE
            and depth != 0
        ):
            CommandService._guard_finalizable_resources(
                session, finalizable_resource_ids(obj.id, obj.namespace_id, depth=depth)
            )

    @staticmethod
    def _guard_finalizable_resources(session, ids):
        table = Resource.__table__
        managed = session.scalar(
            select(table.c.id)
            .where(
                table.c.id.in_(ids),
                table.c.process_run_id.is_not(None)
                | (table.c.resource_template_id == PROCESS_RUN_RESOURCE_TEMPLATE_ID),
            )
            .limit(1)
        )
        if managed is not None:
            message = "Process run resources are managed by RECAP"
            raise CommandValidationError(message, public_message=message)

    @staticmethod
    def _finalize_resource_tree(session, resource, *, expected_revision, depth):
        table = Resource.__table__
        postgres = session.get_bind().dialect.name == "postgresql"
        if postgres:
            # Ancestor and descendant requests share the same first lock. A
            # request-root-first order can deadlock while locking overlapping
            # subtrees, even if the later descendant locks are sorted by ID.
            session.execute(
                select(table.c.id)
                .where(table.c.id.in_(resource_aggregate_root_ids(resource.id)))
                .with_for_update()
            ).all()
        # Acquire the parent write lock and check the revision atomically, even
        # for a no-op. Explicit timestamp assignment suppresses its onupdate.
        guarded = session.execute(
            update(table)
            .where(table.c.id == resource.id, table.c.revision == expected_revision)
            .values(revision=table.c.revision, modified_date=table.c.modified_date)
        )
        if guarded.rowcount != 1:
            raise CommandConflictError("Expected revision is stale")
        ids = finalizable_resource_ids(resource.id, resource.namespace_id, depth=depth)
        if postgres:
            # SQLite serializes writers at the guarded UPDATE. PostgreSQL also
            # needs descendant locks before re-evaluating the pruned closure.
            session.execute(
                select(table.c.id)
                .where(table.c.id.in_(ids))
                .order_by(table.c.id)
                .with_for_update()
            ).all()
        if depth != 0:
            # Recheck the selected closure under the existing write locks; the
            # pre-claim check also protects replay without widening traversal.
            CommandService._guard_finalizable_resources(session, ids)
        session.execute(
            update(table)
            .where(table.c.id.in_(ids), table.c.status == LifecycleStatus.MUTABLE)
            .values(status=LifecycleStatus.ACTIVE, revision=table.c.revision + 1)
        )

    def _create_resource(  # noqa: C901
        self,
        context: CommandContext,
        *,
        namespace_path: str,
        id: UUID | None = None,
        name: str,
        template_id: UUID,
        parent_id: UUID | None = None,
        properties: dict[str, dict[str, object]] | None = None,
        children=(),
    ) -> EntityBatch:
        try:
            canonical_path = canonicalize_namespace_path(namespace_path)
        except ValueError as error:
            raise CommandValidationError(str(error)) from error
        self._authorize_scope(
            context, canonical_path, Scope.RESOURCE_WRITE, "create_resource"
        )
        fingerprint = command_fingerprint(
            method="POST",
            route_template="/api/v1/resources/{namespace_path:path}",
            namespace_path=canonical_path,
            source_id=None,
            body=(
                _CreateResourceChildrenFingerprint
                if children
                else _CreateResourceFingerprint
            )(
                name=name,
                template_id=template_id,
                parent_id=parent_id,
                properties=properties,
                **({"children": children} if children else {}),
            ),
        )
        try:
            with self._session_factory.begin() as session:
                namespace = session.scalar(
                    select(Namespace).where(Namespace.path == canonical_path)
                )
                if namespace is None:
                    raise CommandNotFoundError("Namespace not found")
                template = session.get(ResourceTemplate, template_id)
                if template is None:
                    raise CommandNotFoundError("Resource template not found")
                self._guard_resource_template(template)
                parent = session.get(Resource, parent_id) if parent_id else None
                if parent_id and parent is None:
                    raise CommandNotFoundError("Parent resource not found")
                if parent and parent.namespace_id != namespace.id:
                    raise CommandValidationError(
                        "Parent resource belongs to another namespace"
                    )
                if parent is not None:
                    self._guard_managed_resource(parent)
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency, context, fingerprint, lambda _id: None
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    return self._replay_graph(decision.response, ResourceSchema)
                prepare_graph_rows(
                    session,
                    [template],
                    ResourceTemplateSchema,
                    {"children", "attribute_group_templates", "parent"},
                )
                resource = Resource(
                    id=id or uuid4(),
                    namespace=namespace,
                    name=name,
                    template=template,
                    parent=parent,
                    _init_children=False,
                )
                session.add(resource)
                resource._initialize_from_resource_template(template)
                self._apply_resource_children(session, resource, children, context)
                if properties:
                    self._apply_resource_changes(resource, properties)
                session.flush()
                result = self._graph_result(resource, ResourceSchema)
                response = self._snapshot(result)
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(resource.id), response=response
                    )
                self._emit_success(
                    session,
                    context,
                    "create_resource",
                    str(resource.id),
                    resource_type="resource",
                )
                return result
        except IntegrityError as error:
            mapped = CommandConflictError("Resource name already exists under parent")
            self._emit_failure(
                context, "create_resource", None, mapped, resource_type="resource"
            )
            raise mapped from error
        except Exception as error:
            self._emit_failure(
                context, "create_resource", None, error, resource_type="resource"
            )
            raise

    def _update_resource(  # noqa: C901
        self,
        context: CommandContext,
        *,
        resource_id: UUID,
        expected_revision: int,
        name: str | None = None,
        properties: dict[str, dict[str, object]] | None = None,
        in_place: bool = False,
        children=(),
    ) -> EntityBatch:
        if expected_revision < 1:
            raise CommandValidationError("Expected revision must be positive")
        if name is None and not properties and not children:
            raise CommandValidationError("Resource update is empty")
        fingerprint = command_fingerprint(
            method="PATCH",
            route_template="/api/v1/resources/{resource_id}",
            namespace_path=None,
            source_id=resource_id,
            body=(
                _UpdateResourceChildrenFingerprint
                if children
                else _InPlaceUpdateResourceFingerprint
                if in_place
                else _UpdateResourceFingerprint
            )(
                name=name,
                properties=properties,
                expected_revision=expected_revision,
                **({"children": children, "in_place": in_place} if children else {}),
            ),
        )
        try:
            with self._session_factory.begin() as session:
                resource = session.get(Resource, resource_id)
                if resource is None:
                    raise CommandNotFoundError("Resource not found")
                self._authorize_scope(
                    context,
                    resource.namespace.path,
                    Scope.RESOURCE_WRITE,
                    "update_resource",
                )
                self._guard_managed_resource(resource)
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency, context, fingerprint, lambda _id: None
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    return self._replay_graph(decision.response, ResourceSchema)
                if resource.parent_id is not None:
                    load_resource_ancestors(session, [resource.id])
                root = _resource_root(resource)
                effective_status = _effective_resource_status(resource, root)
                if effective_status is LifecycleStatus.ARCHIVED:
                    raise CommandConflictError("Cannot update an archived resource")
                if effective_status is LifecycleStatus.ACTIVE:
                    if not in_place:
                        raise CommandConflictError("Cannot update an active resource")
                    allow_in_place_edit(session, root)
                if name is not None:
                    duplicate = session.scalar(
                        select(Resource.id).where(
                            Resource.parent_id == resource.parent_id,
                            Resource.name == name,
                            Resource.id != resource.id,
                        )
                    )
                    if duplicate is not None:
                        raise CommandConflictError(
                            "Resource name already exists under parent"
                        )
                    resource.name = name
                if properties:
                    prepare_graph_rows(
                        session, [resource], ResourceSchema, {"properties"}
                    )
                    self._apply_resource_changes(resource, properties)
                self._apply_resource_children(session, resource, children, context)
                compare_and_swap_revision(
                    session,
                    Resource,
                    resource_id,
                    expected_revision=expected_revision,
                    values={},
                )
                session.flush()
                session.refresh(resource)
                result = self._graph_result(resource, ResourceSchema)
                response = self._snapshot(result)
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(resource.id), response=response
                    )
                self._emit_success(
                    session,
                    context,
                    "update_resource",
                    str(resource.id),
                    resource_type="resource",
                )
                return result
        except Exception as error:
            self._emit_failure(
                context,
                "update_resource",
                str(resource_id),
                error,
                resource_type="resource",
            )
            raise

    def _copy_resource(  # noqa: C901
        self,
        context: CommandContext,
        *,
        source_resource_id: UUID,
        destination_namespace_path: str,
        options: ResourceCopyOptions | None = None,
    ) -> EntityBatch:
        options = options or ResourceCopyOptions()
        try:
            destination_path = canonicalize_namespace_path(destination_namespace_path)
        except ValueError as error:
            raise CommandValidationError(str(error)) from error
        fingerprint = command_fingerprint(
            method="POST",
            route_template="/api/v1/resources/{source_resource_id}/copies",
            namespace_path=destination_path,
            source_id=source_resource_id,
            body=RootModel(
                options.model_dump(
                    mode="json",
                    exclude={"allow_cross_namespace"}
                    if not options.allow_cross_namespace
                    else set(),
                )
            ),
        )
        try:
            with self._session_factory.begin() as session:
                source = session.get(Resource, source_resource_id)
                if source is None:
                    raise CommandNotFoundError("Resource not found")
                destination = session.scalar(
                    select(Namespace).where(Namespace.path == destination_path)
                )
                if destination is None:
                    raise CommandNotFoundError("Destination namespace not found")
                self._authorize_scope(
                    context, source.namespace.path, Scope.RESOURCE_READ, "copy_resource"
                )
                self._authorize_scope(
                    context,
                    destination.path,
                    Scope.RESOURCE_WRITE,
                    "copy_resource",
                    audit_denial=False,
                )
                self._guard_managed_resource(source, copying=True)
                if source.parent_id is not None:
                    raise CommandValidationError(
                        "Source resource must be a resource graph root"
                    )
                if not options.allow_cross_namespace and not is_namespace_ancestor(
                    source.namespace.path, destination.path
                ):
                    raise CommandValidationError(
                        "Destination namespace must be the source namespace or its descendant"
                    )
                parent = (
                    session.get(Resource, options.parent_id)
                    if options.parent_id
                    else None
                )
                if options.parent_id is not None and parent is None:
                    raise CommandNotFoundError("Parent resource not found")
                if parent is not None and parent.namespace_id != destination.id:
                    raise CommandValidationError(
                        "Parent resource belongs to another namespace"
                    )
                if parent is not None:
                    self._guard_managed_resource(parent)
                copy_name = options.name if options.name is not None else source.name
                if (
                    parent is not None
                    and session.scalar(
                        select(Resource.id).where(
                            Resource.parent_id == parent.id,
                            Resource.name == copy_name,
                        )
                    )
                    is not None
                ):
                    raise CommandValidationError(
                        f"Parent resource already has a child named {copy_name!r}"
                    )
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency, context, fingerprint, lambda _id: None
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    return self._replay_graph(decision.response, ResourceSchema)
                copied, _ = self._clone_resource_tree(
                    session, source, destination, parent=parent
                )
                if options.name is not None:
                    copied.name = options.name
                session.add(copied)
                self._apply_resource_changes(copied, options.changes.properties)
                self._apply_resource_children(
                    session, copied, options.changes.children, context
                )
                session.flush()
                result = self._graph_result(copied, ResourceSchema)
                response = self._snapshot(result)
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(copied.id), response=response
                    )
                self._emit_success(
                    session,
                    context,
                    "copy_resource",
                    str(copied.id),
                    resource_type="resource",
                )
                return result
        except Exception as error:
            self._emit_failure(
                context,
                "copy_resource",
                str(source_resource_id),
                error,
                resource_type="resource",
            )
            raise

    @staticmethod
    def _guard_managed_resource(resource, *, copying: bool = False) -> None:
        if isinstance(resource, Resource) and (
            resource.process_run_id is not None
            or resource.resource_template_id == PROCESS_RUN_RESOURCE_TEMPLATE_ID
        ):
            message = (
                "Process run resources cannot be copied"
                if copying
                else "Process run resources are managed by RECAP"
            )
            raise CommandValidationError(message, public_message=message)

    @staticmethod
    def _guard_resource_template(template: ResourceTemplate) -> None:
        if template.id == PROCESS_RUN_RESOURCE_TEMPLATE_ID:
            message = "Process run resources are managed by RECAP"
            raise CommandValidationError(message, public_message=message)

    @staticmethod
    def _clone_resource_tree(session, source, destination, *, parent=None):
        """Clone a tree inside the caller's transaction and return its ID map."""
        flat = CommandService._load_resource_tree(session, source)
        for item in flat:
            CommandService._guard_managed_resource(item, copying=True)
        if parent is not None:
            CommandService._guard_managed_resource(parent)
        children = {}
        for item in flat:
            if item.parent_id is not None:
                children.setdefault(item.parent_id, []).append(item)
        id_map = {}

        def clone(original, parent=None):
            result = Resource(
                id=uuid4(),
                name=original.name,
                template=original.template,
                namespace=destination,
                parent=parent,
                status=LifecycleStatus.MUTABLE,
                revision=1,
                _init_children=False,
            )
            id_map[original.id] = result.id
            for original_property in original.properties.values():
                copied = Property(
                    id=uuid4(), template=original_property.template, resource=result
                )
                for key, value in original_property._values.items():
                    target = copied._values[key]
                    target.id = uuid4()
                    target.value_json = deepcopy(value.value_json)
                    target.unit = value.unit
                    target.metadata_json = deepcopy(value.metadata_json)
            for child in children.get(original.id, []):
                clone(child, result)
            return result

        with session.no_autoflush:
            copied = clone(source, parent=parent)
        copied.copied_from = source
        session.add(copied)
        if source.status is LifecycleStatus.MUTABLE:
            source.activate()
        return copied, id_map

    @staticmethod
    def _load_resource_tree(session, root):
        result = [root]
        pending = [root.id]
        while pending:
            children = list(
                session.scalars(
                    select(Resource).where(Resource.parent_id.in_(pending))
                ).all()
            )
            result.extend(children)
            pending = [child.id for child in children]
        return result

    @staticmethod
    def _apply_resource_children(session, parent, children, context):
        CommandService._guard_managed_resource(parent)
        for draft in children:
            if draft.name in parent.children:
                raise CommandConflictError(
                    "Child resource name already exists under parent"
                )
            template = session.get(ResourceTemplate, draft.template_id)
            if template is None:
                raise CommandNotFoundError("Resource template not found")
            CommandService._guard_resource_template(template)
            with session.no_autoflush:
                child = Resource(
                    id=draft.id,
                    name=draft.name,
                    template=template,
                    namespace=parent.namespace,
                    parent=parent,
                    _init_children=False,
                )
                session.add(child)
                child._initialize_from_resource_template(template)
                if draft.source_id is not None:
                    source = session.get(Resource, draft.source_id)
                    if source is None:
                        raise CommandNotFoundError("Source resource not found")
                    CommandService._authorize_scope(
                        context,
                        source.namespace.path,
                        Scope.RESOURCE_READ,
                        "copy_resource",
                    )
                    CommandService._guard_managed_resource(source, copying=True)
                    child.copied_from = source

                    def copy_descendants(original, target):
                        for item in original.children.values():
                            CommandService._guard_managed_resource(item, copying=True)
                            copied = Resource(
                                id=uuid4(),
                                name=item.name,
                                template=item.template,
                                namespace=parent.namespace,
                                parent=target,
                                _init_children=False,
                            )
                            for prop in item.properties.values():
                                new_property = Property(
                                    template=prop.template, resource=copied
                                )
                                for key, value in prop._values.items():
                                    new_property._values[key].value_json = deepcopy(
                                        value.value_json
                                    )
                                    new_property._values[key].unit = value.unit
                                    new_property._values[key].metadata_json = deepcopy(
                                        value.metadata_json
                                    )
                            session.add(copied)
                            copy_descendants(item, copied)

                    copy_descendants(source, child)
                CommandService._apply_resource_changes(child, draft.properties)
                CommandService._apply_resource_children(
                    session, child, draft.children, context
                )

    @staticmethod
    def _apply_resource_changes(resource, changes):
        for group_name, values in changes.items():
            prop = next(
                (
                    item
                    for item in resource.properties.values()
                    if group_name in {item.template.name, item.template.slug}
                ),
                None,
            )
            if prop is None:
                raise CommandValidationError(
                    f"Copied resource has no property group {group_name!r}"
                )
            for attribute_name, raw_value in values.items():
                value = next(
                    (
                        item
                        for item in prop._values.values()
                        if attribute_name in {item.template.name, item.template.slug}
                    ),
                    None,
                )
                if value is None:
                    raise CommandValidationError(
                        f"Property {attribute_name!r} not found in group {group_name!r}"
                    )
                if isinstance(raw_value, dict):
                    value.set_value(deepcopy(raw_value.get("value")))
                    if "unit" in raw_value:
                        value.unit = raw_value["unit"]
                    if "metadata_json" in raw_value:
                        value.metadata_json = deepcopy(raw_value["metadata_json"])
                else:
                    value.set_value(deepcopy(raw_value))

    def _create_namespace(
        self,
        context: CommandContext,
        *,
        path: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> NamespaceSchema:
        try:
            canonical_path = canonicalize_namespace_path(path)
        except ValueError as error:
            raise CommandValidationError(str(error)) from error
        local_metadata = dict(metadata or {})
        self._authorize(
            context,
            parent_namespace_path(canonical_path),
            mutation="create_namespace",
        )
        fingerprint = command_fingerprint(
            method="PUT",
            route_template="/api/v1/namespaces/{namespace_path:path}",
            namespace_path=canonical_path,
            source_id=None,
            body=_CreateFingerprint(metadata=local_metadata),
        )

        try:
            with self._session_factory.begin() as session:
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency,
                    context,
                    fingerprint,
                    lambda _target_id: None,
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    return NamespaceSchema.model_validate(decision.response)

                try:
                    namespace = NamespaceRepository(session).create(
                        canonical_path, local_metadata
                    )
                except LookupError as error:
                    parent_path = parent_namespace_path(canonical_path)
                    raise CommandValidationError(
                        f"Parent namespace {parent_path!r} does not exist. "
                        f"Create it before creating {canonical_path!r}.",
                        public_message=(
                            "Parent namespace must be explicitly created before "
                            "creating a nested namespace."
                        ),
                    ) from error
                session.flush()
                result = NamespaceSchema.model_validate(namespace)
                response = result.model_dump(mode="json")
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(namespace.id), response=response
                    )
                self._emit_success(
                    session, context, "create_namespace", str(namespace.id)
                )
                return result
        except IntegrityError as error:
            mapped = CommandConflictError("Namespace already exists")
            self._emit_failure(context, "create_namespace", None, mapped)
            raise mapped from error
        except Exception as error:
            self._emit_failure(context, "create_namespace", None, error)
            raise

    def _update_namespace(
        self,
        context: CommandContext,
        *,
        namespace_id: UUID,
        expected_revision: int,
        metadata: Mapping[str, Any] | None = None,
        status: LifecycleStatus | None = None,
    ) -> NamespaceSchema:
        if expected_revision < 1:
            raise CommandValidationError("Expected revision must be positive")
        local_metadata = None if metadata is None else dict(metadata)
        fingerprint = command_fingerprint(
            method="PATCH",
            route_template="/api/v1/namespaces/{namespace_id}",
            namespace_path=None,
            source_id=namespace_id,
            body=_UpdateFingerprint(
                metadata=local_metadata,
                status=status,
                expected_revision=expected_revision,
            ),
        )

        try:
            with self._session_factory.begin() as session:
                namespace = session.get(Namespace, namespace_id)
                if namespace is None:
                    raise CommandNotFoundError("Namespace not found")
                self._authorize(context, namespace.path, mutation="update_namespace")

                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency,
                    context,
                    fingerprint,
                    lambda _target_id: None,
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    return NamespaceSchema.model_validate(decision.response)

                values: dict[str, Any] = {}
                if local_metadata is not None:
                    values["metadata_json"] = merge(
                        namespace.metadata_json, local_metadata
                    )
                if status is not None:
                    try:
                        validate_transition(namespace.status, status)
                    except ValueError as error:
                        raise CommandValidationError(str(error)) from error
                    values["status"] = status
                if not values:
                    raise CommandValidationError("Namespace update is empty")

                compare_and_swap_revision(
                    session,
                    Namespace,
                    namespace_id,
                    expected_revision=expected_revision,
                    values=values,
                )
                session.flush()
                session.refresh(namespace)
                result = NamespaceSchema.model_validate(namespace)
                response = result.model_dump(mode="json")
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(namespace.id), response=response
                    )
                self._emit_success(
                    session, context, "update_namespace", str(namespace.id)
                )
                return result
        except Exception as error:
            self._emit_failure(context, "update_namespace", str(namespace_id), error)
            raise

    def _create_process_template(
        self,
        context: CommandContext,
        *,
        namespace_path: str,
        draft: ProcessTemplateDraft,
    ) -> EntityBatch:
        try:
            canonical_path = canonicalize_namespace_path(namespace_path)
        except ValueError as error:
            raise CommandValidationError(str(error)) from error
        self._authorize(context, canonical_path, mutation="create_process_template")
        fingerprint = command_fingerprint(
            method="POST",
            route_template=("/api/v1/process-templates/{namespace_path:path}"),
            namespace_path=canonical_path,
            source_id=None,
            body=draft,
        )

        try:
            with self._session_factory.begin() as session:
                namespace = session.scalar(
                    select(Namespace).where(Namespace.path == canonical_path)
                )
                if namespace is None:
                    raise CommandNotFoundError("Namespace not found")
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency, context, fingerprint, lambda _target_id: None
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    return self._replay_graph(decision.response, ProcessTemplateSchema)

                template = ProcessTemplate(
                    id=draft.id or uuid4(),
                    namespace=namespace,
                    name=draft.name,
                    version=draft.version,
                    labels=list(draft.labels),
                )
                session.add(template)
                self._materialize_process_template(session, template, draft)
                session.flush()
                result = self._graph_result(template, ProcessTemplateSchema)
                response = self._snapshot(result)
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(template.id), response=response
                    )
                self._emit_success(
                    session,
                    context,
                    "create_process_template",
                    str(template.id),
                    resource_type="process_template",
                )
                return result
        except IntegrityError as error:
            mapped = CommandConflictError("Process template already exists")
            self._emit_failure(
                context,
                "create_process_template",
                None,
                mapped,
                resource_type="process_template",
            )
            raise mapped from error
        except Exception as error:
            self._emit_failure(
                context,
                "create_process_template",
                None,
                error,
                resource_type="process_template",
            )
            raise

    def _update_process_template(
        self,
        context: CommandContext,
        *,
        template_id: UUID,
        expected_revision: int,
        draft: ProcessTemplateDraft,
    ) -> EntityBatch:
        if expected_revision < 1:
            raise CommandValidationError("Expected revision must be positive")
        fingerprint = command_fingerprint(
            method="PATCH",
            route_template="/api/v1/process-templates/{template_id}",
            namespace_path=None,
            source_id=template_id,
            body=_UpdateProcessTemplateFingerprint(
                draft=draft, expected_revision=expected_revision
            ),
        )

        try:
            with self._session_factory.begin() as session:
                template = session.get(ProcessTemplate, template_id)
                if template is None:
                    raise CommandNotFoundError("Process template not found")
                self._authorize(
                    context,
                    template.namespace.path,
                    mutation="update_process_template",
                )
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency, context, fingerprint, lambda _target_id: None
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    return self._replay_graph(decision.response, ProcessTemplateSchema)
                if template.status is not LifecycleStatus.MUTABLE:
                    raise CommandConflictError(
                        "Cannot update an active process template"
                    )

                duplicate = session.scalar(
                    select(ProcessTemplate.id).where(
                        ProcessTemplate.namespace_id == template.namespace_id,
                        ProcessTemplate.name == draft.name,
                        ProcessTemplate.version == draft.version,
                        ProcessTemplate.id != template.id,
                    )
                )
                if duplicate is not None:
                    raise CommandConflictError("Process template already exists")

                compare_and_swap_revision(
                    session,
                    ProcessTemplate,
                    template_id,
                    expected_revision=expected_revision,
                    values={
                        "name": draft.name,
                        "version": draft.version,
                        "labels": list(draft.labels),
                    },
                )
                session.expire(template)
                session.refresh(template)
                self._clear_process_template(session, template)
                self._materialize_process_template(session, template, draft)
                session.flush()
                result = self._graph_result(template, ProcessTemplateSchema)
                response = self._snapshot(result)
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(template.id), response=response
                    )
                self._emit_success(
                    session,
                    context,
                    "update_process_template",
                    str(template.id),
                    resource_type="process_template",
                )
                return result
        except Exception as error:
            self._emit_failure(
                context,
                "update_process_template",
                str(template_id),
                error,
                resource_type="process_template",
            )
            raise

    def _create_resource_template(
        self,
        context: CommandContext,
        *,
        namespace_path: str,
        draft: ResourceTemplateDraft,
    ):
        try:
            canonical_path = canonicalize_namespace_path(namespace_path)
        except ValueError as error:
            raise CommandValidationError(str(error)) from error
        self._authorize(context, canonical_path, mutation="create_resource_template")
        fingerprint = command_fingerprint(
            method="POST",
            route_template="/api/v1/resource-templates/{namespace_path:path}",
            namespace_path=canonical_path,
            source_id=None,
            body=draft,
        )
        try:
            with self._session_factory.begin() as session:
                namespace = session.scalar(
                    select(Namespace).where(Namespace.path == canonical_path)
                )
                if namespace is None:
                    raise CommandNotFoundError("Namespace not found")
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency, context, fingerprint, lambda _id: None
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    from recap.schemas.resource import ResourceTemplateSchema

                    return self._replay_graph(decision.response, ResourceTemplateSchema)
                template = self._materialize_resource_template(
                    session, namespace, draft
                )
                session.flush()
                from recap.schemas.resource import ResourceTemplateSchema

                result = self._graph_result(template, ResourceTemplateSchema)
                response = self._snapshot(result)
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(template.id), response=response
                    )
                self._emit_success(
                    session,
                    context,
                    "create_resource_template",
                    str(template.id),
                    resource_type="resource_template",
                )
                return result
        except IntegrityError as error:
            mapped = CommandConflictError(
                "Resource template name/version already exists in namespace"
            )
            self._emit_failure(
                context,
                "create_resource_template",
                None,
                mapped,
                resource_type="resource_template",
            )
            raise mapped from error
        except Exception as error:
            self._emit_failure(
                context,
                "create_resource_template",
                None,
                error,
                resource_type="resource_template",
            )
            raise

    def _update_resource_template(
        self,
        context: CommandContext,
        *,
        template_id: UUID,
        expected_revision: int,
        draft: ResourceTemplateDraft,
    ):
        if expected_revision < 1:
            raise CommandValidationError("Expected revision must be positive")
        fingerprint = command_fingerprint(
            method="PATCH",
            route_template="/api/v1/resource-templates/{template_id}",
            namespace_path=None,
            source_id=template_id,
            body=_UpdateResourceTemplateFingerprint(
                draft=draft, expected_revision=expected_revision
            ),
        )
        try:
            with self._session_factory.begin() as session:
                template = session.get(ResourceTemplate, template_id)
                if template is None:
                    raise CommandNotFoundError("Resource template not found")
                self._authorize(
                    context,
                    template.namespace.path,
                    mutation="update_resource_template",
                )
                idempotency = IdempotencyRepository(session)
                decision = self._claim(
                    idempotency, context, fingerprint, lambda _id: None
                )
                if decision is not None and decision.replayed:
                    assert decision.response is not None
                    from recap.schemas.resource import ResourceTemplateSchema

                    return self._replay_graph(decision.response, ResourceTemplateSchema)
                if template.status is not LifecycleStatus.MUTABLE:
                    raise CommandConflictError(
                        "Cannot update an active resource template"
                    )
                duplicate = session.scalar(
                    select(ResourceTemplate.id).where(
                        ResourceTemplate.namespace_id == template.namespace_id,
                        ResourceTemplate.parent_id == template.parent_id,
                        ResourceTemplate.name == draft.name,
                        ResourceTemplate.version == draft.version,
                        ResourceTemplate.id != template.id,
                    )
                )
                if duplicate is not None:
                    raise CommandConflictError(
                        "Resource template name/version already exists in namespace"
                    )
                # Build replacement graph under a savepoint before advancing
                # revision. Readers only observe changes after outer commit.
                with session.begin_nested():
                    self._clear_resource_template(session, template)
                    self._materialize_resource_contents(session, template, draft)
                    session.flush()
                compare_and_swap_revision(
                    session,
                    ResourceTemplate,
                    template_id,
                    expected_revision=expected_revision,
                    values={
                        "name": draft.name,
                        "version": draft.version,
                        "labels": list(draft.labels),
                    },
                )
                session.flush()
                session.refresh(template)
                from recap.schemas.resource import ResourceTemplateSchema

                result = self._graph_result(template, ResourceTemplateSchema)
                response = self._snapshot(result)
                if decision is not None:
                    idempotency.complete(
                        decision, target_id=str(template.id), response=response
                    )
                self._emit_success(
                    session,
                    context,
                    "update_resource_template",
                    str(template.id),
                    resource_type="resource_template",
                )
                return result
        except Exception as error:
            self._emit_failure(
                context,
                "update_resource_template",
                str(template_id),
                error,
                resource_type="resource_template",
            )
            raise

    def _create_process_run(
        self, context: CommandContext, *, namespace_path: str, draft: ProcessRunDraft
    ):
        try:
            target_path = canonicalize_namespace_path(namespace_path)
        except ValueError as error:
            raise CommandValidationError(str(error)) from error
        self._authorize_scope(
            context, target_path, Scope.PROCESS_RUN_WRITE, "create_process_run"
        )
        fingerprint = command_fingerprint(
            method="POST",
            route_template="/api/v1/process-runs/{namespace_path:path}",
            namespace_path=target_path,
            source_id=None,
            body=RootModel(
                draft.model_dump(
                    mode="json",
                    exclude={"copy_assignments"}
                    if not draft.copy_assignments
                    else set(),
                )
            ),
        )
        try:
            with self._session_factory.begin() as session:
                namespace = session.scalar(
                    select(Namespace).where(Namespace.path == target_path)
                )
                if namespace is None:
                    raise CommandNotFoundError("Namespace not found")
                template = session.get(ProcessTemplate, draft.template_id)
                if template is None:
                    raise CommandNotFoundError("Process template not found")
                self._authorize_scope(
                    context,
                    template.namespace.path,
                    Scope.PROCESS_TEMPLATE_READ,
                    "create_process_run",
                )
                decision = self._claim(
                    IdempotencyRepository(session),
                    context,
                    fingerprint,
                    lambda _id: None,
                )
                if decision is not None and decision.replayed:
                    replayed = self._replay_graph(decision.response, ProcessRunSchema)
                    self._authorize_replay_assignments(
                        session,
                        namespace.path,
                        draft.assignments,
                        context,
                        draft.copy_assignments,
                        steps=draft.steps,
                        child_steps=draft.child_steps,
                        snapshot=replayed,
                    )
                    return replayed
                prepare_graph_rows(
                    session,
                    [template],
                    ProcessTemplateSchema,
                    {"step_templates", "resource_slots"},
                )
                run = ProcessRun(
                    id=draft.id or uuid4(),
                    namespace=namespace,
                    name=draft.name,
                    description=draft.description,
                    template=template,
                )
                run.assignments = {}
                for step in run.steps.values():
                    step.assignments = {}
                    step.children = []
                session.add(run)
                session.flush()
                self._emit_run_resource(session, run)
                if draft.assignments or draft.steps or draft.child_steps:
                    prepare_run_links(
                        session, run, template_slots=bool(draft.assignments)
                    )
                resource_maps = self._apply_run_assignments(
                    session,
                    run,
                    draft.assignments,
                    context,
                    copy_assignments=draft.copy_assignments,
                )
                self._apply_run_steps(session, run, draft.steps, context, resource_maps)
                self._apply_child_steps(
                    session, run, draft.child_steps, context, resource_maps
                )
                session.flush()
                session.expire_all()
                run = session.get(ProcessRun, run.id)
                result = self._graph_result(run, ProcessRunSchema)
                if decision is not None:
                    idempotency = IdempotencyRepository(session)
                    idempotency.complete(
                        decision,
                        target_id=str(run.id),
                        response=self._snapshot(result),
                    )
                self._emit_success(
                    session,
                    context,
                    "create_process_run",
                    str(run.id),
                    resource_type="process_run",
                )
                return result
        except IntegrityError as error:
            mapped = CommandConflictError("Process run already exists in namespace")
            self._emit_failure(
                context, "create_process_run", None, mapped, resource_type="process_run"
            )
            raise mapped from error
        except Exception as error:
            self._emit_failure(
                context, "create_process_run", None, error, resource_type="process_run"
            )
            raise

    def _update_process_run(  # noqa: C901
        self,
        context: CommandContext,
        *,
        process_run_id: UUID,
        expected_revision: int,
        description: str | None = None,
        status: str | None = None,
        assignments: dict[str, ResourceIds] | None = None,
        steps: dict[str, dict[str, dict[str, object]]] | None = None,
        in_place: bool = False,
        child_steps=(),
        copy_assignments=(),
    ):
        if expected_revision < 1:
            raise CommandValidationError("Expected revision must be positive")
        fingerprint_body = (
            (
                _InPlaceChildStepUpdateFingerprint
                if in_place
                else _ChildStepUpdateFingerprint
            )
            if child_steps
            else _InPlaceUpdateProcessRunFingerprint
            if in_place
            else _UpdateProcessRunFingerprint
        )(
            description=description,
            status=status,
            assignments=assignments,
            steps=steps,
            expected_revision=expected_revision,
            **({"child_steps": child_steps} if child_steps else {}),
        )
        # Retain legacy fingerprints when no explicit copy is requested.
        if copy_assignments:
            fingerprint_type = {
                _UpdateProcessRunFingerprint: _CopyAssignmentsUpdateFingerprint,
                _InPlaceUpdateProcessRunFingerprint: _InPlaceCopyAssignmentsUpdateFingerprint,
                _ChildStepUpdateFingerprint: _CopyChildStepUpdateFingerprint,
                _InPlaceChildStepUpdateFingerprint: _InPlaceCopyChildStepUpdateFingerprint,
            }[type(fingerprint_body)]
            fingerprint_body = fingerprint_type(
                **fingerprint_body.model_dump(),
                copy_assignments=tuple(sorted(set(copy_assignments))),
            )
        assignments = fingerprint_body.assignments
        fingerprint = command_fingerprint(
            method="PATCH",
            route_template="/api/v1/process-runs/{process_run_id}",
            namespace_path=None,
            source_id=process_run_id,
            body=fingerprint_body,
        )
        try:
            with self._session_factory.begin() as session:
                run = session.get(ProcessRun, process_run_id)
                if run is None:
                    raise CommandNotFoundError("Process run not found")
                self._authorize_scope(
                    context,
                    run.namespace.path,
                    Scope.PROCESS_RUN_WRITE,
                    "update_process_run",
                )
                decision = self._claim(
                    IdempotencyRepository(session),
                    context,
                    fingerprint,
                    lambda _id: None,
                )
                if decision is not None and decision.replayed:
                    replayed = self._replay_graph(decision.response, ProcessRunSchema)
                    self._authorize_replay_assignments(
                        session,
                        run.namespace.path,
                        assignments or {},
                        context,
                        copy_assignments,
                        steps=steps,
                        child_steps=child_steps,
                        snapshot=replayed,
                    )
                    return replayed
                if (
                    description is None
                    and status is None
                    and assignments is None
                    and steps is None
                    and not child_steps
                ):
                    raise CommandValidationError("Process run update is empty")
                changes_content = (
                    description is not None
                    or assignments is not None
                    or steps is not None
                    or bool(child_steps)
                )
                if changes_content and run.status is LifecycleStatus.ARCHIVED:
                    raise CommandConflictError("Cannot update an archived process run")
                if changes_content and run.status is LifecycleStatus.ACTIVE:
                    if not in_place:
                        raise CommandConflictError(
                            "Cannot update a finalized process run"
                        )
                    allow_in_place_edit(session, run)
                if (
                    assignments is not None
                    or steps is not None
                    or child_steps
                    or status == "ACTIVE"
                ):
                    prepare_run_links(session, run, template_slots=bool(assignments))
                resource_maps = {}
                if assignments is not None or copy_assignments:
                    previous_assignments = set(run.assignments.rows())
                    resource_maps = self._apply_run_assignments(
                        session,
                        run,
                        assignments or {},
                        context,
                        copy_assignments=copy_assignments,
                    )
                    if run.status is LifecycleStatus.ACTIVE:
                        added_assignments = [
                            row
                            for row in run.assignments.rows()
                            if row not in previous_assignments
                        ]
                        for root in resources_frozen_by(
                            session, run, added_assignments
                        ):
                            if root.status is LifecycleStatus.ARCHIVED:
                                raise CommandConflictError(
                                    "Cannot assign an archived resource "
                                    "to a finalized process run"
                                )
                            root.activate()
                if steps is not None:
                    self._apply_run_steps(session, run, steps, context, resource_maps)
                    session.flush()
                self._apply_child_steps(
                    session, run, child_steps, context, resource_maps
                )
                values: dict[str, Any] = {}
                if description is not None:
                    values["description"] = description
                if status is not None:
                    try:
                        target_status = LifecycleStatus(status)
                        if target_status is LifecycleStatus.ACTIVE:
                            run.finalize(bump_revision=False)
                        else:
                            validate_transition(run.status, target_status)
                            values["status"] = target_status
                    except ValueError as error:
                        raise CommandValidationError(str(error)) from error
                compare_and_swap_revision(
                    session,
                    ProcessRun,
                    process_run_id,
                    expected_revision=expected_revision,
                    values=values,
                )
                session.flush()
                session.expire_all()
                run = session.get(ProcessRun, process_run_id)
                session.refresh(run)
                result = self._graph_result(run, ProcessRunSchema)
                if decision is not None:
                    IdempotencyRepository(session).complete(
                        decision,
                        target_id=str(run.id),
                        response=self._snapshot(result),
                    )
                self._emit_success(
                    session,
                    context,
                    "update_process_run",
                    str(run.id),
                    resource_type="process_run",
                )
                return result
        except Exception as error:
            self._emit_failure(
                context,
                "update_process_run",
                str(process_run_id),
                error,
                resource_type="process_run",
            )
            raise

    def _copy_process_run(  # noqa: C901
        self,
        context: CommandContext,
        *,
        source_process_run_id: UUID,
        destination_namespace_path: str,
        options: ProcessRunCopyOptions | None = None,
    ):
        options = options or ProcessRunCopyOptions()
        destination_path = canonicalize_namespace_path(destination_namespace_path)
        fingerprint = command_fingerprint(
            method="POST",
            route_template="/api/v1/process-runs/{source_process_run_id}/copies",
            namespace_path=destination_path,
            source_id=source_process_run_id,
            body=RootModel(
                options.model_dump(
                    mode="json",
                    exclude={"changes": {"copy_assignments"}}
                    if not options.changes.copy_assignments
                    else {},
                )
            ),
        )
        try:
            with self._session_factory.begin() as session:
                source = session.get(ProcessRun, source_process_run_id)
                if source is None:
                    raise CommandNotFoundError("Process run not found")
                destination = session.scalar(
                    select(Namespace).where(Namespace.path == destination_path)
                )
                if destination is None:
                    raise CommandNotFoundError("Destination namespace not found")
                self._authorize_scope(
                    context,
                    source.namespace.path,
                    Scope.PROCESS_RUN_READ,
                    "copy_process_run",
                )
                self._authorize_scope(
                    context,
                    destination.path,
                    Scope.PROCESS_RUN_WRITE,
                    "copy_process_run",
                )
                decision = self._claim(
                    IdempotencyRepository(session),
                    context,
                    fingerprint,
                    lambda _id: None,
                )
                if decision is not None and decision.replayed:
                    replayed = self._replay_graph(decision.response, ProcessRunSchema)
                    replay_assignments = {
                        slot.name: tuple(row.resource_id for row in rows)
                        for slot, rows in source.assignments.items()
                        if slot.name != THIS_RUN_SLOT
                    }
                    replay_assignments.update(options.changes.assignments or {})
                    self._authorize_replay_assignments(
                        session,
                        destination.path,
                        replay_assignments,
                        context,
                        options.changes.copy_assignments,
                        steps=options.changes.steps,
                        child_steps=options.changes.child_steps,
                        snapshot=replayed,
                    )
                    return replayed

                changes = options.changes
                copied = ProcessRun(
                    id=uuid4(),
                    namespace=destination,
                    name=source.name,
                    description=(
                        changes.description
                        if changes.description is not None
                        else source.description
                    ),
                    template=source.template,
                    copied_from=source,
                    status=LifecycleStatus.MUTABLE,
                    revision=1,
                )
                session.add(copied)
                session.flush()
                self._emit_run_resource(session, copied)
                assignments = {
                    slot.name: tuple(row.resource_id for row in rows)
                    for slot, rows in source.assignments.items()
                    if slot.name != THIS_RUN_SLOT
                }
                assignments.update(changes.assignments or {})
                if THIS_RUN_SLOT in changes.copy_assignments:
                    message = "Slot 'this_run' is managed by RECAP"
                    raise CommandValidationError(message, public_message=message)
                unknown_copies = (
                    set(changes.copy_assignments) - (changes.assignments or {}).keys()
                )
                if unknown_copies:
                    message = "copy_assignments must name slots present in changes.assignments"
                    raise CommandValidationError(message, public_message=message)
                resource_maps = self._apply_run_assignments(
                    session,
                    copied,
                    assignments,
                    context,
                    copy_assignments=changes.copy_assignments,
                )
                session.flush()

                copied_step_ids = {}

                def copy_refinements(source_step, target_step):
                    if source_step.parent_id is None:
                        return  # Template steps inherit the effective run assignment.
                    for slot, selections in source_step.assignments.items():
                        run_assignment = next(iter(copied.assignments_for(slot)), None)
                        resource_ids = tuple(row.resource_id for row in selections)
                        original = next(iter(source.assignments_for(slot)), None)
                        if (
                            not slot.multiple
                            and slot.name in (changes.assignments or {})
                            and slot.name not in resource_maps
                            and original is not None
                            and resource_ids == (original.resource_id,)
                            and run_assignment is not None
                        ):
                            resource_ids = (run_assignment.resource_id,)
                        roles = {
                            role: resource_ids
                            for role, bound_slot in target_step.template.resource_slots.items()
                            if bound_slot.id == slot.id
                        }
                        # Explicit changes take precedence over carried refinements.
                        # Otherwise a valid replacement would be rejected against
                        # the old plate before its supplied override is applied.
                        step_change = (changes.steps or {}).get(
                            str(source_step.id),
                            (changes.steps or {}).get(source_step.name),
                        )
                        overrides = (
                            step_change.get("resources", {})
                            if isinstance(step_change, dict)
                            else getattr(step_change, "resources", {})
                        )
                        roles.update(
                            RESOURCE_IDS_BY_NAME.validate_python(
                                {
                                    role: value
                                    for role, value in overrides.items()
                                    if role in roles
                                }
                            )
                        )
                        self._apply_step_resources(
                            session, copied, target_step, roles, context, resource_maps
                        )

                def copy_step(source_step, target_parent=None):
                    if source_step.id in copied_step_ids:
                        return copied_step_ids[source_step.id]
                    target_step = (
                        copied.steps.get(source_step.name)
                        if target_parent is None
                        else None
                    )
                    if target_step is None:
                        target_step = Step(
                            template=source_step.template,
                            name=source_step.name,
                            parent=target_parent,
                            process_run=copied,
                            state=source_step.state,
                        )
                        copied.steps[
                            target_step.name
                            if target_parent is None
                            else target_step.id
                        ] = target_step
                    elif target_parent is not None:
                        target_step.parent = target_parent
                    copied_step_ids[source_step.id] = target_step
                    for child in source_step.children:
                        copy_step(child, target_step)
                    for name, source_parameter in source_step.parameters.items():
                        target_parameter = target_step.parameters.get(name)
                        if target_parameter is None:
                            continue
                        for (
                            value_name,
                            source_value,
                        ) in source_parameter._values.items():
                            target_value = target_parameter._values.get(value_name)
                            if target_value is not None:
                                target_value.value_json = deepcopy(
                                    source_value.value_json
                                )
                                target_value.unit = source_value.unit
                                target_value.metadata_json = deepcopy(
                                    source_value.metadata_json
                                )
                    copy_refinements(source_step, target_step)
                    return target_step

                for source_step in source.steps.values():
                    if source_step.parent_id is None:
                        copy_step(source_step)
                if changes.steps is not None:
                    remapped = {
                        str(copied_step_ids[UUID(key)].id)
                        if copied.steps.get(key) is None
                        else key: value
                        for key, value in changes.steps.items()
                    }
                    self._apply_run_steps(
                        session, copied, remapped, context, resource_maps
                    )
                additions = [
                    draft.model_copy(
                        update={"parent_id": copied_step_ids[draft.parent_id].id}
                    )
                    for draft in changes.child_steps
                ]
                self._apply_child_steps(
                    session, copied, additions, context, resource_maps
                )
                session.flush()
                result = self._graph_result(copied, ProcessRunSchema)
                if decision is not None:
                    IdempotencyRepository(session).complete(
                        decision,
                        target_id=str(copied.id),
                        response=self._snapshot(result),
                    )
                self._emit_success(
                    session,
                    context,
                    "copy_process_run",
                    str(copied.id),
                    resource_type="process_run",
                )
                return result
        except Exception as error:
            self._emit_failure(
                context,
                "copy_process_run",
                str(source_process_run_id),
                error,
                resource_type="process_run",
            )
            raise

    @staticmethod
    def _emit_run_resource(session, run: ProcessRun) -> Resource:
        """Create and bind the run's own managed output inside its transaction."""
        template = ensure_process_run_resource_template(session, run.namespace)
        prepare_graph_rows(session, [template], ResourceTemplateSchema, {"types"})
        resource = Resource(
            id=uuid4(),
            name=run.name,
            namespace=run.namespace,
            template=template,
            process_run_id=run.id,
            _init_children=False,
        )
        session.add(resource)
        slot = next(
            slot for slot in run.template.resource_slots if slot.name == THIS_RUN_SLOT
        )
        with session.no_autoflush:
            run.assign(slot, resource)
        return resource

    create_resource = _model_result_adapter(_create_resource, ResourceSchema)
    update_resource = _model_result_adapter(_update_resource, ResourceSchema)
    copy_resource = _model_result_adapter(_copy_resource, ResourceSchema)
    create_namespace = _model_result_adapter(_create_namespace)
    update_namespace = _model_result_adapter(_update_namespace)
    create_process_template = _model_result_adapter(
        _create_process_template, ProcessTemplateSchema
    )
    update_process_template = _model_result_adapter(
        _update_process_template, ProcessTemplateSchema
    )
    create_resource_template = _model_result_adapter(_create_resource_template)
    update_resource_template = _model_result_adapter(_update_resource_template)
    create_process_run = _model_result_adapter(_create_process_run)
    update_process_run = _model_result_adapter(_update_process_run)
    copy_process_run = _model_result_adapter(_copy_process_run)
    set_lifecycle_status = _model_result_adapter(_set_lifecycle_status)

    @staticmethod
    def _apply_child_steps(session, run, additions, context, resource_maps=None):
        from recap.db.step import Step

        for draft in additions:
            parent = session.get(Step, draft.parent_id)
            if (
                parent is None
                or parent.process_run_id != run.id
                or parent.parent_id is not None
            ):
                raise CommandValidationError(
                    "Children require a template-generated parent step in this run"
                )
            if parent.step_template_id != draft.template_id:
                raise CommandValidationError("Child must use the parent step template")
            if any(child.name == draft.name for child in parent.children):
                raise CommandConflictError(
                    "Child step name already exists under parent"
                )
            with session.no_autoflush:
                child = Step(id=draft.id, template=parent.template, name=draft.name)
                child.assignments = {}
                session.add(child)
                child.parent = parent
                child.parent_id = parent.id
                child.process_run = run
                run.steps[child.id] = child
            CommandService._apply_run_steps(
                session, run, {child.id: {"parameters": draft.parameters}}, context
            )
            CommandService._apply_step_resources(
                session, run, child, draft.resources, context, resource_maps
            )

    @staticmethod
    def _apply_step_resources(  # noqa: C901
        session, run, step, resources, context, resource_maps=None
    ):
        """Validate role-scoped refinements and persist explicit overrides."""
        if resources and step.parent_id is None:
            raise CommandValidationError("Resource overrides require a child step")
        # Maps are built only after authorizing read on the source tree and
        # write on the destination. Do not demand an additional destination
        # read grant for references remapped onto those newly created copies.
        authorized_copies = set()
        remapped = {}
        for role, resource_ids in resources.items():
            slot = step.template.resource_slots.get(role)
            if slot is None:
                raise CommandValidationError(f"Unknown step resource role {role!r}")
            if slot.name == THIS_RUN_SLOT:
                message = "Slot 'this_run' is managed by RECAP"
                raise CommandValidationError(message, public_message=message)
            if not resource_ids:
                message = f"Slot {slot.name!r} requires at least one resource"
                raise CommandValidationError(message, public_message=message)
            if not slot.multiple and len(resource_ids) > 1:
                message = f"Slot {slot.name!r} accepts one resource"
                raise CommandValidationError(message, public_message=message)
            id_map = (resource_maps or {}).get(slot.name, {})
            authorized_copies.update(
                (role, id_map[rid]) for rid in resource_ids if rid in id_map
            )
            remapped[role] = tuple(id_map.get(rid, rid) for rid in resource_ids)
        resources = remapped
        prepared_resources = (
            {
                resource.id: resource
                for resource in load_resource_ancestors(
                    session, [rid for ids in resources.values() for rid in ids]
                )
            }
            if resources
            else {}
        )
        run_references = CommandService._assignment_resources(
            session,
            {
                "references": tuple(
                    resource.id
                    for resource in prepared_resources.values()
                    if resource.process_run_id is not None
                )
            },
        )
        for role, resource_ids in resources.items():
            slot = step.template.resource_slots[role]
            assigned_ids = {row.resource_id for row in run.assignments_for(slot)}
            selected = []
            for resource_id in resource_ids:
                resource = prepared_resources.get(resource_id)
                if (
                    resource is not None
                    and resource_id in run_references
                    and context is not None
                ):
                    CommandService._authorize_run_reference(
                        context,
                        resource,
                        run_references[resource_id][1],
                        "update_process_run",
                        run,
                    )
                if not assigned_ids or resource is None:
                    raise CommandValidationError(
                        "Child override requires an assigned run resource"
                    )
                if context is not None and (role, resource_id) not in authorized_copies:
                    CommandService._authorize_scope(
                        context,
                        resource.namespace.path,
                        Scope.RESOURCE_READ,
                        "update_process_run",
                    )
                candidate = resource
                while candidate is not None and candidate.id not in assigned_ids:
                    candidate = candidate.parent
                if candidate is None:
                    message = (
                        "Child resource must be the assigned resource or its descendant"
                    )
                    raise CommandValidationError(message, public_message=message)
                selected.append(resource)
            with session.no_autoflush:
                existing = {
                    row.resource_id: row for row in step.assignments_for(slot.id)
                }
                rows = []
                for resource in selected:
                    row = existing.get(resource.id)
                    if row is None:
                        row = ResourceAssignment(
                            process_run=run,
                            resource_slot=slot,
                            resource_slot_id=slot.id,
                            step_id=step.id,
                            resource=resource,
                        )
                        session.add(row)
                    rows.append(row)
                step.assignments[slot] = rows

    @staticmethod
    def _assignment_resources(session, assignments, *, additional_ids=()):
        """Load members and actual producer namespaces together, without N+1 reads."""
        ids = {rid for members in assignments.values() for rid in members}
        ids.update(additional_ids)
        if not ids:
            return {}
        return {
            resource.id: (resource, producer_path)
            for resource, producer_path in session.execute(
                select(Resource, Namespace.path)
                .outerjoin(ProcessRun, Resource.process_run_id == ProcessRun.id)
                .outerjoin(Namespace, ProcessRun.namespace_id == Namespace.id)
                .where(Resource.id.in_(ids))
                .options(
                    joinedload(Resource.namespace),
                    joinedload(Resource.template).joinedload(ResourceTemplate.types),
                )
            ).unique()
        }

    @staticmethod
    def _authorize_run_reference(context, resource, producer_path, operation, run=None):
        """Explicit run references require producer read, never just resource read."""
        if resource.process_run_id is None:
            return
        if run is not None and resource.process_run_id == run.id:
            message = "A process run cannot be its own input"
            raise CommandValidationError(message, public_message=message)
        if producer_path is None:
            raise CommandNotFoundError("Process run not found")
        CommandService._authorize_scope(
            context, producer_path, Scope.PROCESS_RUN_READ, operation
        )

    @staticmethod
    def _authorize_replay_assignments(
        session,
        destination_path,
        assignments,
        context,
        copy_assignments,
        *,
        steps=None,
        child_steps=(),
        snapshot=None,
    ):
        """Recheck current resource access before exposing a replay snapshot."""
        # Include child-only refinements and carried run references from the
        # original snapshot, not just assignments changed by this command.
        reference_ids = []
        for step in [*(steps or {}).values(), *child_steps]:
            resources = (
                step.get("resources", {}) if isinstance(step, dict) else step.resources
            )
            normalized = RESOURCE_IDS_BY_NAME.validate_python(resources)
            reference_ids.extend(
                rid for members in normalized.values() for rid in members
            )
        if snapshot is not None:
            own_run_ids = {
                str(root.id) for root in snapshot.roots if root.kind == "process_run"
            }
            reference_ids.extend(
                record.id
                for record in snapshot.entities
                if record.kind == "resource"
                and record.fields.get("process_run_id") is not None
                and str(record.fields["process_run_id"]) not in own_run_ids
            )
        prepared = CommandService._assignment_resources(
            session, assignments, additional_ids=reference_ids
        )
        for slot_name, resource_ids in assignments.items():
            for resource_id in resource_ids:
                resource, producer_path = prepared.get(resource_id, (None, None))
                if resource is None:
                    raise CommandNotFoundError("Resource not found")
                CommandService._authorize_scope(
                    context,
                    resource.namespace.path,
                    Scope.RESOURCE_READ,
                    "replay_process_run",
                )
                CommandService._authorize_run_reference(
                    context, resource, producer_path, "replay_process_run"
                )
                if slot_name in copy_assignments and not is_namespace_ancestor(
                    resource.namespace.path, destination_path
                ):
                    CommandService._authorize_scope(
                        context,
                        destination_path,
                        Scope.RESOURCE_WRITE,
                        "replay_process_run",
                    )
        # Ordinary copied-resource refinements retain their existing exemptions.
        for resource_id in dict.fromkeys(reference_ids):
            resource, producer_path = prepared.get(resource_id, (None, None))
            if resource is None:
                raise CommandNotFoundError("Resource not found")
            if resource.process_run_id is not None:
                CommandService._authorize_scope(
                    context,
                    resource.namespace.path,
                    Scope.RESOURCE_READ,
                    "replay_process_run",
                )
                CommandService._authorize_run_reference(
                    context, resource, producer_path, "replay_process_run"
                )

    @staticmethod
    def _apply_run_assignments(  # noqa: C901
        session, run, assignments, context, copy_assignments=()
    ):
        if THIS_RUN_SLOT in assignments or THIS_RUN_SLOT in copy_assignments:
            message = "Slot 'this_run' is managed by RECAP"
            raise CommandValidationError(message, public_message=message)
        unknown = set(copy_assignments) - assignments.keys()
        if unknown:
            message = (
                "copy_assignments must name slots present in assignments: "
                + ", ".join(sorted(unknown))
            )
            raise CommandValidationError(message, public_message=message)
        resource_maps = {}
        prepared = CommandService._assignment_resources(session, assignments)
        for slot_name, resource_ids in assignments.items():
            slot = next(
                (
                    item
                    for item in run.template.resource_slots
                    if item.name == slot_name
                ),
                None,
            )
            if slot is None:
                raise CommandValidationError(f"Resource slot {slot_name!r} not found")
            if not resource_ids:
                message = f"Slot {slot_name!r} requires at least one resource"
                raise CommandValidationError(message, public_message=message)
            if not slot.multiple and len(resource_ids) > 1:
                message = f"Slot {slot_name!r} accepts one resource"
                raise CommandValidationError(message, public_message=message)
            for resource_id in resource_ids:
                resource, producer_path = prepared.get(resource_id, (None, None))
                if resource is None:
                    raise CommandNotFoundError("Resource not found")
                CommandService._authorize_scope(
                    context,
                    resource.namespace.path,
                    Scope.RESOURCE_READ,
                    "create_process_run",
                )
                CommandService._authorize_run_reference(
                    context, resource, producer_path, "create_process_run", run
                )
                if slot_name in copy_assignments:
                    CommandService._guard_managed_resource(resource, copying=True)
                if not is_namespace_ancestor(
                    resource.namespace.path, run.namespace.path
                ):
                    if slot_name not in copy_assignments:
                        message = (
                            f"Resource in namespace {resource.namespace.path!r} is not visible "
                            f"from run namespace {run.namespace.path!r} for slot {slot_name!r}; "
                            "use a resource from that namespace or an ancestor, or opt in to copying"
                        )
                        raise CommandValidationError(message, public_message=message)
                    CommandService._authorize_scope(
                        context,
                        run.namespace.path,
                        Scope.RESOURCE_WRITE,
                        "copy_resource",
                    )
                    if resource.parent_id is not None:
                        message = "Source resource must be a resource graph root"
                        raise CommandValidationError(message, public_message=message)
                    if slot.resource_type_id not in {
                        kind.id for kind in resource.template.types
                    }:
                        message = f"Resource does not match required type for slot {slot_name!r}"
                        raise CommandValidationError(message, public_message=message)
                    resource, id_map = CommandService._clone_resource_tree(
                        session, resource, run.namespace
                    )
                    resource_maps.setdefault(slot_name, {}).update(id_map)
                with session.no_autoflush:
                    run.assign(slot, resource)
        return resource_maps

    @staticmethod
    def _apply_run_steps(session, run, steps, context=None, resource_maps=None):  # noqa: C901
        for step_name, step_data in steps.items():
            step = run.steps.get(step_name)
            if step is None:
                step = next(
                    (
                        item
                        for item in run.steps.values()
                        if str(item.id) == str(step_name)
                    ),
                    None,
                )
            if step is None:
                raise CommandValidationError(f"Step {step_name!r} not found")
            resources = (
                step_data.get("resources", {})
                if isinstance(step_data, dict)
                else getattr(step_data, "resources", {})
            )
            CommandService._apply_step_resources(
                session,
                run,
                step,
                RESOURCE_IDS_BY_NAME.validate_python(resources),
                context,
                resource_maps,
            )
            parameters = (
                step_data.parameters
                if hasattr(step_data, "parameters")
                else step_data.get("parameters", step_data)
            )
            for group_name, values in (parameters or {}).items():
                param = step.parameters.get(group_name)
                if param is None:
                    raise CommandValidationError(
                        f"Parameter group {group_name!r} not found"
                    )
                for attr_name, raw in values.items():
                    value = param._values.get(attr_name)
                    if value is None:
                        value = next(
                            (
                                item
                                for key, item in param._values.items()
                                if item.template.slug == attr_name
                            ),
                            None,
                        )
                    if value is None:
                        raise CommandValidationError(
                            f"Parameter {attr_name!r} not found"
                        )
                    if isinstance(raw, dict):
                        value.set_value(raw.get("value"))
                        for field in ("unit", "metadata_json"):
                            if field in raw:
                                setattr(value, field, deepcopy(raw[field]))
                    else:
                        value.set_value(raw)
                    session.add(value)

    @staticmethod
    def _materialize_resource_template(session, namespace, draft):
        template = ResourceTemplate(
            id=draft.id or uuid4(),
            namespace=namespace,
            name=draft.name,
            version=draft.version,
            labels=list(draft.labels),
        )
        session.add(template)
        CommandService._materialize_resource_contents(session, template, draft)
        return template

    @staticmethod
    def _materialize_resource_contents(session, template, draft):
        template.types = []
        for type_name in draft.type_names:
            resource_type = session.scalar(
                select(ResourceType).where(ResourceType.name == type_name)
            )
            if resource_type is None:
                resource_type = ResourceType(name=type_name)
                session.add(resource_type)
            template.types.append(resource_type)
        for group_draft in draft.property_groups:
            group = AttributeGroupTemplate(name=group_draft.name)
            template.attribute_group_templates.append(group)
            for attribute_draft in group_draft.attributes:
                validated = AttributeTemplateValidator.model_validate(
                    attribute_draft.model_dump()
                )
                default = validated.default
                if isinstance(default, list):
                    default = json.dumps(default, default=str)
                group.attribute_templates.append(
                    AttributeTemplate(
                        name=validated.name,
                        value_type=validated.type,
                        unit=validated.unit,
                        default_value=default,
                        metadata_json=validated.metadata,
                    )
                )
        for child_draft in draft.children:
            child = ResourceTemplate(
                id=child_draft.id or uuid4(),
                namespace=template.namespace,
                name=child_draft.name,
                version=child_draft.version,
                labels=list(child_draft.labels),
                parent=template,
            )
            session.add(child)
            template.children[child.name] = child
            CommandService._materialize_resource_contents(session, child, child_draft)

    @staticmethod
    def _clear_resource_template(session, template):
        for child in list(template.children.values()):
            CommandService._delete_resource_template_tree(session, child)
        for group in list(template.attribute_group_templates):
            for attribute in list(group.attribute_templates):
                session.delete(attribute)
            session.delete(group)
        session.flush()
        session.expire(template, ["children", "attribute_group_templates", "types"])

    @staticmethod
    def _delete_resource_template_tree(session, template):
        for child in list(template.children.values()):
            CommandService._delete_resource_template_tree(session, child)
        for group in list(template.attribute_group_templates):
            for attribute in list(group.attribute_templates):
                session.delete(attribute)
            session.delete(group)
        session.delete(template)

    @staticmethod
    def _clear_process_template(session, template: ProcessTemplate) -> None:
        for step in list(template.step_templates.values()):
            for group in list(step.attribute_group_templates):
                for attribute in list(group.attribute_templates):
                    session.delete(attribute)
            session.delete(step)
        session.flush()
        for slot in list(template.resource_slots):
            session.delete(slot)
        session.flush()
        session.expire(template, ["step_templates", "resource_slots"])

    @staticmethod
    def _materialize_process_template(
        session, template: ProcessTemplate, draft: ProcessTemplateDraft
    ) -> None:
        slots = {}
        for slot_draft in draft.resource_slots:
            resource_type = session.scalar(
                select(ResourceType).where(
                    ResourceType.name == slot_draft.resource_type
                )
            )
            if resource_type is None:
                if not slot_draft.create_resource_type:
                    raise CommandValidationError(
                        f"Resource type {slot_draft.resource_type!r} not found"
                    )
                resource_type = ResourceType(name=slot_draft.resource_type)
                session.add(resource_type)
            slot = ResourceSlot(
                name=slot_draft.name,
                resource_type=resource_type,
                direction=slot_draft.direction,
                required=slot_draft.required,
                multiple=slot_draft.multiple,
            )
            template.resource_slots.append(slot)
            slots[slot_draft.name] = slot

        run_type, _ = get_or_create(
            session, ResourceType, {"name": PROCESS_RUN_RESOURCE_TYPE}
        )
        for name, direction, multiple in (
            (INPUT_RUNS_SLOT, Direction.input, True),
            (THIS_RUN_SLOT, Direction.output, False),
        ):
            slot = ResourceSlot(
                name=name,
                resource_type=run_type,
                direction=direction,
                required=False,
                multiple=multiple,
            )
            template.resource_slots.append(slot)
            slots[name] = slot

        for step_draft in draft.steps:
            step = StepTemplate(name=step_draft.name)
            template.step_templates[step.name] = step
            for group_draft in step_draft.parameter_groups:
                group = AttributeGroupTemplate(name=group_draft.name)
                step.attribute_group_templates.append(group)
                for attribute_draft in group_draft.attributes:
                    validated = AttributeTemplateValidator.model_validate(
                        attribute_draft.model_dump()
                    )
                    default = validated.default
                    if isinstance(default, list):
                        default = json.dumps(default, default=str)
                    group.attribute_templates.append(
                        AttributeTemplate(
                            name=validated.name,
                            value_type=validated.type,
                            unit=validated.unit,
                            default_value=default,
                            metadata_json=validated.metadata,
                        )
                    )
            for role, slot_name in step_draft.role_bindings.items():
                step.bindings[role] = StepTemplateResourceSlotBinding(
                    role=role, resource_slot=slots[slot_name]
                )

    @staticmethod
    def _claim(repository, context, fingerprint, authorize_replay):
        if context.idempotency_key is None:
            return None
        return repository.claim(
            context.actor.actor_id,
            context.idempotency_key,
            fingerprint,
            authorize_replay,
        )

    @staticmethod
    def _authorize(
        context: CommandContext,
        namespace_path: str,
        *,
        mutation: str,
        audit_denial: bool = True,
    ) -> None:
        permissions = context.policy.permissions_for(context.actor, namespace_path)
        if Scope.NAMESPACE_WRITE in permissions.effective_scopes:
            return
        if audit_denial:
            context.audit_sink.emit(
                CommandService._audit_record(
                    context,
                    mutation,
                    None,
                    AuditOutcome.DENIED,
                    DenialCode.INSUFFICIENT_SCOPE,
                )
            )
        raise AuthorizationDenied()

    @staticmethod
    def _authorize_scope(
        context: CommandContext,
        namespace_path: str,
        scope: Scope,
        mutation: str,
        *,
        audit_denial: bool = True,
    ) -> None:
        permissions = context.policy.permissions_for(context.actor, namespace_path)
        if scope in permissions.effective_scopes:
            return
        if audit_denial:
            context.audit_sink.emit(
                CommandService._audit_record(
                    context,
                    mutation,
                    None,
                    AuditOutcome.DENIED,
                    DenialCode.INSUFFICIENT_SCOPE,
                    resource_type="resource",
                )
            )
        raise AuthorizationDenied()

    @staticmethod
    def _emit_success(
        session, context, mutation, resource_id, *, resource_type="namespace"
    ) -> None:
        record = CommandService._audit_record(
            context,
            mutation,
            resource_id,
            AuditOutcome.SUCCESS,
            None,
            resource_type=resource_type,
        )
        DurableAuditSink(MutationAuditRepository(session)).emit(record)
        context.audit_sink.emit(record)

    def _emit_failure(
        self,
        context,
        mutation,
        resource_id,
        error,
        *,
        resource_type="namespace",
    ) -> None:
        if isinstance(error, AuthorizationDenied):
            return
        record = self._audit_record(
            context,
            mutation,
            resource_id,
            AuditOutcome.ERROR,
            self._error_code(error),
            resource_type=resource_type,
        )
        context.audit_sink.emit(record)
        record_failure_after_rollback(self._session_factory, record)

    @staticmethod
    def _error_code(error: Exception) -> ErrorCode:
        if isinstance(error, CommandNotFoundError):
            return ErrorCode.NOT_FOUND
        if isinstance(error, CommandConflictError):
            return ErrorCode.CONFLICT
        if isinstance(error, CommandValidationError):
            return ErrorCode.VALIDATION_ERROR
        if isinstance(error, CommandError):
            return ErrorCode.REQUEST_ERROR
        return ErrorCode.INTERNAL_ERROR

    @staticmethod
    def _audit_record(
        context,
        mutation,
        resource_id,
        outcome,
        reason_code,
        *,
        resource_type="namespace",
    ):
        return AuditRecord(
            request_id=UUID(context.request_id),
            actor_id=context.actor.actor_id,
            mutation=mutation,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            reason_code=reason_code,
        )
