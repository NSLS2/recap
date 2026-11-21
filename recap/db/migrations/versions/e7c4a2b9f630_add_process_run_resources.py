"""Backfill system process-run resources and built-in template slots."""

from contextlib import contextmanager
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

from recap.run_resource import (
    BUILTIN_SLOT_NAMES,
    INPUT_RUNS_SLOT,
    PROCESS_RUN_RESOURCE_TEMPLATE_ID,
    PROCESS_RUN_RESOURCE_TEMPLATE_NAME,
    PROCESS_RUN_RESOURCE_TYPE,
    THIS_RUN_SLOT,
)
from recap.utils.general import make_slug

revision = "e7c4a2b9f630"
down_revision = "d6b8a3c1f920"
branch_labels = None
depends_on = None


def _id(connection, value):
    return value.hex if connection.dialect.name == "sqlite" else value


def _tables(connection, *names):
    metadata = sa.MetaData()
    return [sa.Table(name, metadata, autoload_with=connection) for name in names]


@contextmanager
def _resource_batch(connection):
    """Defer SQLite FK checks during rebuild, validating the restored table.

    Keeping enforcement enabled avoids dropping referencing rows or cascading
    deletes. SQLite's deferred DROP TABLE violations must be cleared only after
    checking the final schema/data for actual dangling references.
    """
    sqlite = connection.dialect.name == "sqlite"
    if sqlite and not connection.connection.driver_connection.in_transaction:
        # sqlite3 legacy transaction mode does not begin on SELECT/DDL. Without
        # a physical transaction, CREATE TABLE resets defer_foreign_keys.
        connection.exec_driver_sql("BEGIN")
    deferred = (
        connection.exec_driver_sql("PRAGMA defer_foreign_keys").scalar()
        if sqlite
        else None
    )
    if sqlite:
        connection.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
    with op.batch_alter_table("resource") as batch:
        yield batch
    if sqlite:
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise ValueError("Resource table rebuild left invalid foreign keys")
        if not deferred:
            connection.exec_driver_sql("PRAGMA defer_foreign_keys=OFF")


def upgrade():
    connection = op.get_bind()
    (slot,) = _tables(connection, "resource_slot")
    conflicts = connection.scalars(
        sa.select(slot.c.name).where(slot.c.name.in_(BUILTIN_SLOT_NAMES)).distinct()
    ).all()
    if conflicts:
        raise ValueError(
            f"Reserved resource slot names: {', '.join(sorted(conflicts))}"
        )

    with _resource_batch(connection) as batch:
        batch.add_column(sa.Column("process_run_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            "fk_resource_process_run_id", "process_run", ["process_run_id"], ["id"]
        )
        batch.create_unique_constraint("uq_resource_process_run_id", ["process_run_id"])

    (
        resource_type,
        template,
        association,
        namespace,
        process,
        run,
        resource,
        assignment,
    ) = _tables(
        connection,
        "resource_type",
        "resource_template",
        "resource_template_type_association",
        "namespace",
        "process_template",
        "process_run",
        "resource",
        "resource_assignment",
    )
    type_id = connection.scalar(
        sa.select(resource_type.c.id).where(
            resource_type.c.name == PROCESS_RUN_RESOURCE_TYPE
        )
    )
    if type_id is None:
        type_id = _id(connection, uuid4())
        connection.execute(
            resource_type.insert(), {"id": type_id, "name": PROCESS_RUN_RESOURCE_TYPE}
        )
    root = connection.execute(
        sa.select(template.c.id, template.c.namespace_id).where(
            template.c.name == "__root__"
        )
    ).first()
    owner = (
        root.namespace_id
        if root and root.namespace_id
        else connection.scalar(
            sa.select(namespace.c.id)
            .where(namespace.c.parent_id.is_(None))
            .order_by(namespace.c.path)
            .limit(1)
        )
    )
    system_id = _id(connection, PROCESS_RUN_RESOURCE_TEMPLATE_ID)
    if owner is not None:
        connection.execute(
            template.insert(),
            {
                "id": system_id,
                "name": PROCESS_RUN_RESOURCE_TEMPLATE_NAME,
                "slug": make_slug(PROCESS_RUN_RESOURCE_TEMPLATE_NAME),
                "namespace_id": owner,
                "parent_id": root.id if root else None,
                "version": "1.0",
                "labels": [],
                "status": "ACTIVE",
                "revision": 1,
            },
        )
        connection.execute(
            association.insert(),
            {"resource_template_id": system_id, "resource_type_id": type_id},
        )

    _backfill_slots(connection, process, slot, type_id)
    _backfill_runs(connection, run, slot, resource, assignment, system_id)


def _backfill_slots(connection, process, slot, type_id):
    """Keyset pagination bounds template reads and slot insert payloads."""
    last = None
    while True:
        query = sa.select(process.c.id).order_by(process.c.id).limit(1000)
        if last is not None:
            query = query.where(process.c.id > last)
        template_ids = connection.scalars(query).all()
        if not template_ids:
            break
        rows = []
        for template_id in template_ids:
            for name, direction, multiple in [
                (INPUT_RUNS_SLOT, "input", True),
                (THIS_RUN_SLOT, "output", False),
            ]:
                rows.append(
                    {
                        "id": _id(connection, uuid4()),
                        "name": name,
                        "process_template_id": template_id,
                        "resource_type_id": type_id,
                        "direction": direction,
                        "required": False,
                        "multiple": multiple,
                    }
                )
        connection.execute(slot.insert(), rows)
        last = template_ids[-1]


def _backfill_runs(connection, run, slot, resource, assignment, system_id):
    """Read and insert no more than 1000 run resources per batch."""
    last = None
    while True:
        query = (
            sa.select(run, slot.c.id.label("this_run_slot_id"))
            .join(
                slot,
                sa.and_(
                    slot.c.process_template_id == run.c.process_template_id,
                    slot.c.name == THIS_RUN_SLOT,
                ),
            )
            .order_by(run.c.id)
            .limit(1000)
        )
        if last is not None:
            query = query.where(run.c.id > last)
        runs = connection.execute(query).mappings().all()
        if not runs:
            break
        resources, assignments = [], []
        for row in runs:
            resource_id = _id(connection, uuid4())
            resources.append(
                {
                    "id": resource_id,
                    "name": row["name"],
                    "slug": make_slug(row["name"]),
                    "namespace_id": row["namespace_id"],
                    "resource_template_id": system_id,
                    "revision": 1,
                    "status": "MUTABLE" if row["status"] == "MUTABLE" else "ACTIVE",
                    "process_run_id": row["id"],
                }
            )
            assignments.append(
                {
                    "id": _id(connection, uuid4()),
                    "process_run_id": row["id"],
                    "resource_slot_id": row["this_run_slot_id"],
                    "step_id": None,
                    "resource_id": resource_id,
                }
            )
        connection.execute(resource.insert(), resources)
        connection.execute(assignment.insert(), assignments)
        last = runs[-1]["id"]


def downgrade():
    connection = op.get_bind()
    # Reflect the deployed schema, not today's ORM, including all referencing FKs.
    metadata = sa.MetaData()
    metadata.reflect(bind=connection)
    resource = metadata.tables["resource"]
    slot = metadata.tables["resource_slot"]
    template = metadata.tables["resource_template"]
    resource_type = metadata.tables["resource_type"]
    assignment = metadata.tables["resource_assignment"]
    association = metadata.tables["resource_template_type_association"]
    system_id = _id(connection, PROCESS_RUN_RESOURCE_TEMPLATE_ID)
    resources = sa.select(resource.c.id).where(
        resource.c.resource_template_id == system_id,
        resource.c.process_run_id.is_not(None),
    )
    slots = sa.select(slot.c.id).where(
        slot.c.name.in_(BUILTIN_SLOT_NAMES),
        slot.c.resource_type_id.in_(
            sa.select(resource_type.c.id).where(
                resource_type.c.name == PROCESS_RUN_RESOURCE_TYPE
            )
        ),
    )
    owned_assignments = (
        sa.select(assignment.c.id)
        .join(resource, assignment.c.resource_id == resource.c.id)
        .where(
            resource.c.id.in_(resources),
            assignment.c.resource_slot_id.in_(slots),
            assignment.c.process_run_id == resource.c.process_run_id,
            assignment.c.step_id.is_(None),
        )
    )
    deletions = {
        "resource": resource.c.id.in_(resources),
        "resource_slot": slot.c.id.in_(slots),
        "resource_template": template.c.id == system_id,
        "resource_assignment": assignment.c.id.in_(owned_assignments),
        "resource_template_type_association": association.c.resource_template_id
        == system_id,
    }
    targets = {
        "resource": resources,
        "resource_slot": slots,
        "resource_template": sa.select(template.c.id).where(template.c.id == system_id),
    }
    for table in metadata.tables.values():
        for fk in table.foreign_keys:
            target = targets.get(fk.column.table.name)
            if target is None:
                continue
            query = (
                sa.select(sa.literal(1)).select_from(table).where(fk.parent.in_(target))
            )
            if table.name in deletions:
                query = query.where(sa.not_(deletions[table.name]))
            if connection.execute(query.limit(1)).first():
                raise ValueError(
                    f"Cannot downgrade process-run resources: outside references from {table.name}.{fk.parent.name}"
                )
    for name in [
        "resource_assignment",
        "resource",
        "resource_slot",
        "resource_template_type_association",
        "resource_template",
    ]:
        connection.execute(metadata.tables[name].delete().where(deletions[name]))
    # Resource types may predate this revision or be used elsewhere; retain them.
    with _resource_batch(connection) as batch:
        batch.drop_constraint("uq_resource_process_run_id", type_="unique")
        batch.drop_constraint("fk_resource_process_run_id", type_="foreignkey")
        batch.drop_column("process_run_id")
