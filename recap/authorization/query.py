from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import false
from sqlalchemy.sql import and_, or_

from recap.authentication.models import RequestActor
from recap.authorization.scopes import Scope
from recap.db.namespace import Namespace
from recap.db.process import ProcessRun, ProcessTemplate
from recap.db.resource import Resource, ResourceTemplate
from recap.lifecycle import LifecycleStatus

if TYPE_CHECKING:
    from recap.client.permissions import EffectivePermissions


class NamespacePolicy(Protocol):
    def permissions_for(
        self, actor: RequestActor, namespace_path: str
    ) -> EffectivePermissions: ...


_MODEL_SCOPES = {
    Namespace: (Scope.NAMESPACE_READ, Scope.NAMESPACE_WRITE),
    ProcessRun: (Scope.PROCESS_RUN_READ, Scope.PROCESS_RUN_WRITE),
    ProcessTemplate: (
        Scope.PROCESS_TEMPLATE_READ,
        Scope.PROCESS_TEMPLATE_WRITE,
    ),
    ResourceTemplate: (
        Scope.RESOURCE_TEMPLATE_READ,
        Scope.RESOURCE_TEMPLATE_WRITE,
    ),
    Resource: (Scope.RESOURCE_READ, Scope.RESOURCE_WRITE),
}


@dataclass(frozen=True, slots=True)
class AuthorizedQuery:
    namespace_path: str
    permissions: EffectivePermissions

    @classmethod
    def from_policy(
        cls,
        policy: NamespacePolicy,
        actor: RequestActor,
        *,
        namespace_path: str,
    ) -> AuthorizedQuery:
        return cls(
            namespace_path=namespace_path,
            permissions=policy.permissions_for(actor, namespace_path),
        )

    @classmethod
    def for_spec(
        cls,
        policy: NamespacePolicy,
        actor: RequestActor,
        *,
        namespace_path: str,
        include_mutable: bool,
    ) -> AuthorizedQuery:
        """Build visibility authorization for the requested lifecycle states."""
        authorization = cls.from_policy(policy, actor, namespace_path=namespace_path)
        return authorization if include_mutable else authorization.for_read()

    def apply(self, model, stmt, *, context_id, ancestor_ids, include_archived=False):
        """Add actor visibility before caller-controlled query operations."""
        read_scope, write_scope = _MODEL_SCOPES[model]
        scopes = self.permissions.effective_scopes
        namespace_column = model.id if model is Namespace else model.namespace_id
        active_ids = [context_id] if model is ProcessRun else ancestor_ids
        predicates = []
        if read_scope in scopes:
            statuses = [LifecycleStatus.ACTIVE]
            if include_archived:
                statuses.append(LifecycleStatus.ARCHIVED)
            predicates.append(
                and_(
                    namespace_column.in_(active_ids),
                    model.status.in_(statuses),
                )
            )
        if write_scope in scopes:
            predicates.append(
                and_(
                    namespace_column == context_id,
                    model.status == LifecycleStatus.MUTABLE,
                )
            )
        return stmt.where(or_(*predicates) if predicates else false())

    def for_read(self) -> AuthorizedQuery:
        """Return authorization limited to read scopes for read endpoints."""
        read_scopes = {read for read, _ in _MODEL_SCOPES.values()}
        return AuthorizedQuery(
            namespace_path=self.namespace_path,
            permissions=self.permissions.model_copy(
                update={
                    "effective_scopes": self.permissions.effective_scopes & read_scopes
                }
            ),
        )


__all__ = ["AuthorizedQuery", "NamespacePolicy"]
