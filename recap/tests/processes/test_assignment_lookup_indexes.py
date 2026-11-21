"""Additive assignment lookup indexes preserve predecessor data and query behavior."""

from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import MetaData, create_engine, event, inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.schema import CreateIndex

from recap.client import RecapClient
from recap.db.base import Base
from recap.db.process import ResourceAssignment
from recap.db.step import Step
from recap.utils.migrations import apply_migrations, downgrade_migrations

PREVIOUS = "e7c4a2b9f630"
REVISION = "f2a9c7d4b180"
INDEXES = {
    "ix_resource_assignment_resource_id": ["resource_id"],
    "ix_resource_assignment_step_id": ["step_id"],
}


@pytest.fixture
def lookup_database(tmp_path):
    url = f"sqlite:///{tmp_path / 'lookup-indexes.db'}"
    apply_migrations(url, revision=PREVIOUS)
    engine = create_engine(url)
    metadata = MetaData()
    metadata.reflect(engine)
    tables = metadata.tables
    ids = {
        name: uuid4().hex
        for name in (
            "template",
            "type",
            "slot",
            "run",
            "resource_template",
            "resource",
            "step_template",
            "step",
        )
    }
    with engine.begin() as conn:
        namespace = conn.scalar(text("SELECT id FROM namespace WHERE path = ''"))
        owned = {"namespace_id": namespace, "status": "MUTABLE", "revision": 1}
        conn.execute(
            tables["process_template"].insert(),
            {"id": ids["template"], "name": "pool", "version": "1", **owned},
        )
        conn.execute(
            tables["resource_type"].insert(), {"id": ids["type"], "name": "sample"}
        )
        conn.execute(
            tables["resource_slot"].insert(),
            {
                "id": ids["slot"],
                "name": "samples",
                "process_template_id": ids["template"],
                "resource_type_id": ids["type"],
                "direction": "input",
                "multiple": True,
            },
        )
        conn.execute(
            tables["process_run"].insert(),
            {
                "id": ids["run"],
                "name": "run",
                "description": "",
                "process_template_id": ids["template"],
                **owned,
            },
        )
        conn.execute(
            tables["resource_template"].insert(),
            {"id": ids["resource_template"], "name": "sample", "version": "1", **owned},
        )
        conn.execute(
            tables["resource"].insert(),
            {
                "id": ids["resource"],
                "name": "sample",
                "resource_template_id": ids["resource_template"],
                **owned,
            },
        )
        conn.execute(
            tables["step_template"].insert(),
            {
                "id": ids["step_template"],
                "name": "collect",
                "process_template_id": ids["template"],
            },
        )
        conn.execute(
            tables["step"].insert(),
            {
                "id": ids["step"],
                "name": "collect",
                "state": "PENDING",
                "process_run_id": ids["run"],
                "step_template_id": ids["step_template"],
            },
        )
        conn.execute(
            tables["resource_assignment"].insert(),
            [
                {
                    "id": uuid4().hex,
                    "process_run_id": ids["run"],
                    "resource_slot_id": ids["slot"],
                    "resource_id": ids["resource"],
                    "step_id": step,
                }
                for step in (None, None, ids["step"])
            ],
        )
    try:
        yield url, engine
    finally:
        engine.dispose()


def _snapshot(engine):
    inspector = inspect(engine)
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM resource_assignment ORDER BY id")).all()
        version = conn.scalar(text("SELECT version_num FROM alembic_version"))
    return {
        "rows": rows,
        "columns": [
            {**col, "type": str(col["type"])}
            for col in inspector.get_columns("resource_assignment")
        ],
        "foreign_keys": inspector.get_foreign_keys("resource_assignment"),
        "unique": inspector.get_unique_constraints("resource_assignment"),
        "indexes": inspector.get_indexes("resource_assignment"),
        "version": version,
    }


def test_assignment_lookup_indexes_upgrade_preserves_rows(lookup_database):
    url, engine = lookup_database
    before = _snapshot(engine)
    apply_migrations(url, revision=REVISION)
    after = _snapshot(engine)
    for key in ("rows", "columns", "foreign_keys", "unique"):
        assert after[key] == before[key]
    assert after["version"] == REVISION
    added = {item["name"]: item for item in after["indexes"] if item["name"] in INDEXES}
    assert set(added) == set(INDEXES)
    for name, columns in INDEXES.items():
        assert added[name]["column_names"] == columns
        assert not added[name]["unique"]
    assert [item for item in after["indexes"] if item["name"] not in INDEXES] == before[
        "indexes"
    ]
    assert {
        index.name: [col.name for col in index.columns]
        for index in ResourceAssignment.__table__.indexes
    } == INDEXES


def test_assignment_lookup_indexes_downgrade_removes_only_indexes(lookup_database):
    url, engine = lookup_database
    before = _snapshot(engine)
    apply_migrations(url, revision=REVISION)
    downgrade_migrations(url, PREVIOUS)
    assert _snapshot(engine) == before
    migration = import_module(
        "recap.db.migrations.versions.f2a9c7d4b180_index_resource_assignment_lookups"
    )
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.commit()
        with conn.begin(), Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            assert set(INDEXES) <= {
                item["name"]
                for item in inspect(conn).get_indexes("resource_assignment")
            }
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            migration.downgrade()
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    assert _snapshot(engine) == before
    apply_migrations(url, revision=REVISION)
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_assignment_lookup_metadata_create_all_and_postgresql_ddl():
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        actual = {
            item["name"]: item
            for item in inspect(engine).get_indexes("resource_assignment")
        }
        assert set(actual) == set(INDEXES)
        for index in ResourceAssignment.__table__.indexes:
            assert actual[index.name]["column_names"] == INDEXES[index.name]
            assert not actual[index.name]["unique"]
            ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
            assert f"CREATE INDEX {index.name} ON resource_assignment" in ddl
    finally:
        engine.dispose()


def test_assignment_lookup_queries_use_indexes(tmp_path):
    with RecapClient.from_sqlite(tmp_path / "lookup-plans.db") as client:
        with client.build_resource_template(name="Sample", type_names=["sample"]):
            pass
        with client.build_process_template("Pool", "1") as template:
            template.add_resource_slot("samples", "sample", "input", multiple=True)
            template.add_step("collect").bind_slot("inputs", "samples")
        with client.build_process_run("producer", "", "Pool", "1") as builder:
            builder.finalize()
        producer = builder.process_run
        sample = client.create_resource("sample", "Sample")
        with client.build_process_run("consumer", "", "Pool", "1") as builder:
            builder.assign_resource("samples", sample)
            builder.add_process_run(producer)
        consumer = builder.process_run
        engine = client.connection_state.engine
        # Valid unrelated rows, including NULL-step duplicates, avoid ORM hooks.
        with engine.begin() as conn:
            source = (
                conn.execute(
                    text(
                        "SELECT * FROM resource_assignment WHERE resource_id != :id LIMIT 1"
                    ),
                    {"id": sample.id.hex},
                )
                .mappings()
                .one()
            )
            resource_ids = [uuid4().hex for _ in range(10_000)]
            step_ids = [uuid4().hex if index % 2 else None for index in range(10_000)]
            conn.execute(
                text(
                    "INSERT INTO resource (id, name, resource_template_id, namespace_id, status, revision) SELECT :id, :name, resource_template_id, namespace_id, status, revision FROM resource WHERE id = :source"
                ),
                [
                    {"id": ident, "name": f"filler-{index}", "source": sample.id.hex}
                    for index, ident in enumerate(resource_ids)
                ],
            )
            conn.execute(
                text(
                    "INSERT INTO step (id, name, state, process_run_id, step_template_id) SELECT :id, :name, 'PENDING', process_run_id, step_template_id FROM step WHERE process_run_id = :run LIMIT 1"
                ),
                [
                    {
                        "id": ident,
                        "name": f"filler-{index}",
                        "run": source["process_run_id"],
                    }
                    for index, ident in enumerate(step_ids)
                    if ident is not None
                ],
            )
            conn.execute(
                text(
                    "INSERT INTO resource_assignment (id, process_run_id, resource_slot_id, resource_id, step_id) VALUES (:id, :run, :slot, :resource, :step)"
                ),
                [
                    {
                        "id": uuid4().hex,
                        "run": source["process_run_id"],
                        "slot": source["resource_slot_id"],
                        "resource": ident,
                        "step": step_ids[index],
                    }
                    for index, ident in enumerate(resource_ids)
                ],
            )
            conn.exec_driver_sql("ANALYZE")
        captured = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                captured.append((statement, parameters))

        event.listen(engine, "before_cursor_execute", capture)
        try:
            with client.build_process_run(process_run_id=consumer.id) as builder:
                builder.finalize()
            with Session(engine) as session:
                steps = session.scalars(
                    select(Step)
                    .where(Step.process_run_id == consumer.id)
                    .options(selectinload(Step.assignments))
                ).all()
                assert (
                    sum(
                        len(group)
                        for step in steps
                        for group in step.assignments.values()
                    )
                    == 1
                )
            query = client.query_maker().process_runs().with_input_run(producer)
            assert [run.id for run in query.all()] == [consumer.id]
            assert query.count() == 1
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        producer_sql = [
            (sql, params)
            for sql, params in captured
            if "resource_assignment.resource_id IN" in sql
            and "resource_slot.direction" in sql
        ]
        step_sql = [
            (sql, params)
            for sql, params in captured
            if "WHERE resource_assignment.step_id IN" in sql
        ]
        query_sql = [
            (sql, params) for sql, params in captured if "field_path_assignments" in sql
        ]
        assert producer_sql and step_sql and query_sql
        with engine.connect() as conn:
            for statements, name in (
                (producer_sql, "ix_resource_assignment_resource_id"),
                (step_sql, "ix_resource_assignment_step_id"),
                (query_sql, "ix_resource_assignment_resource_id"),
            ):
                for sql, params in statements:
                    plan = [
                        row[3]
                        for row in conn.exec_driver_sql(
                            "EXPLAIN QUERY PLAN " + sql, params
                        )
                    ]
                    assert any("SEARCH" in line and name in line for line in plan), plan
        assert builder.process_run.status.value == "ACTIVE"
