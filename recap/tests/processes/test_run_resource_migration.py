"""Run-resource migrations operate on disposable, preceding-revision databases."""

from importlib import import_module
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from recap.utils.migrations import apply_migrations, downgrade_migrations

PREVIOUS = "d6b8a3c1f920"
SYSTEM_ID = "00000000000000000000000000000002"
ROOT_ID = "00000000000000000000000000000001"


@pytest.fixture
def old_database(tmp_path):
    url = f"sqlite:///{tmp_path / 'run-resources.db'}"
    apply_migrations(url, revision=PREVIOUS)
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        # Start with unrelated parentless roots; no ORM hooks or current metadata.
        conn.execute(sa.text("DELETE FROM namespace"))
        ns = uuid4().hex
        other_ns = uuid4().hex
        for ident, path in [(ns, "zeta"), (other_ns, "alpha")]:
            conn.execute(
                sa.text("""
                INSERT INTO namespace (id, path, metadata_json, status, revision)
                VALUES (:id, :path, '{}', 'ACTIVE', 1)
            """),
                {"id": ident, "path": path},
            )
        template = uuid4().hex
        empty_template = uuid4().hex
        for ident, name in [(template, "scan"), (empty_template, "unused")]:
            conn.execute(
                sa.text("""
                INSERT INTO process_template
                    (id, name, version, namespace_id, status, revision)
                VALUES (:id, :name, '1.0', :ns, 'ACTIVE', 1)
            """),
                {"id": ident, "name": name, "ns": ns},
            )
        type_id = uuid4().hex
        conn.execute(
            sa.text("INSERT INTO resource_type (id, name) VALUES (:id, 'process_run')"),
            {"id": type_id},
        )
        ordinary_template = uuid4().hex
        conn.execute(
            sa.text("""
            INSERT INTO resource_template
                (id, name, version, namespace_id, status, revision)
            VALUES (:id, 'ordinary', '1.0', :ns, 'ACTIVE', 3)
        """),
            {"id": ordinary_template, "ns": ns},
        )
        resource = uuid4().hex
        child = uuid4().hex
        for ident, name, parent, copied in [
            (resource, "ordinary", None, None),
            (child, "child", resource, resource),
        ]:
            conn.execute(
                sa.text("""
                INSERT INTO resource (id, name, slug, resource_template_id,
                    namespace_id, status, revision, parent_id, copied_from_id)
                VALUES (:id, :name, :name, :template, :ns, 'ACTIVE', 4, :parent, :copied)
            """),
                {
                    "id": ident,
                    "name": name,
                    "template": ordinary_template,
                    "ns": ns,
                    "parent": parent,
                    "copied": copied,
                },
            )
        slot = uuid4().hex
        conn.execute(
            sa.text("""
            INSERT INTO resource_slot (id, name, process_template_id, resource_type_id, direction)
            VALUES (:id, 'ordinary', :template, :type, 'input')
        """),
            {"id": slot, "template": template, "type": type_id},
        )
        runs = []
        for status in ["MUTABLE", "ACTIVE", "ARCHIVED"]:
            ident = uuid4().hex
            runs.append(ident)
            conn.execute(
                sa.text("""
                INSERT INTO process_run (id, name, description, process_template_id,
                    namespace_id, status, revision)
                VALUES (:id, :name, '', :template, :ns, :status, 2)
            """),
                {
                    "id": ident,
                    "name": f"Scan {status}",
                    "template": template,
                    "ns": ns,
                    "status": status,
                },
            )
        assignment = uuid4().hex
        conn.execute(
            sa.text("""
            INSERT INTO resource_assignment (id, process_run_id, resource_slot_id, resource_id)
            VALUES (:id, :run, :slot, :resource)
        """),
            {"id": assignment, "run": runs[0], "slot": slot, "resource": resource},
        )
        group = uuid4().hex
        conn.execute(
            sa.text(
                "INSERT INTO attribute_group_template (id, name, resource_template_id) VALUES (:id, 'properties', :template)"
            ),
            {"id": group, "template": ordinary_template},
        )
        conn.execute(
            sa.text(
                "INSERT INTO property (id, resource_id, attribute_group_template_id) VALUES (:id, :resource, :group)"
            ),
            {"id": uuid4().hex, "resource": resource, "group": group},
        )
    yield (
        url,
        engine,
        dict(
            ns=ns,
            other_ns=other_ns,
            template=template,
            empty_template=empty_template,
            type_id=type_id,
            resource=resource,
            child=child,
            slot=slot,
            runs=runs,
            assignment=assignment,
            ordinary_template=ordinary_template,
        ),
    )
    engine.dispose()


def _snapshot(conn, table):
    return [
        dict(row)
        for row in conn.execute(
            sa.text(f"SELECT * FROM {table} ORDER BY id")
        ).mappings()
    ]


def _columns(inspector):
    return [
        {**col, "type": str(col["type"])}
        for col in inspector.get_columns("resource")
        if col["name"] != "process_run_id"
    ]


def _run_with_foreign_keys(engine, direction):
    migration = import_module(
        "recap.db.migrations.versions.e7c4a2b9f630_add_process_run_resources"
    )
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.commit()
        with conn.begin(), Operations.context(MigrationContext.configure(conn)):
            getattr(migration, direction)()
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []


@pytest.mark.parametrize("foreign_keys", [False, True])
@pytest.mark.parametrize("root_present", [False, True])
def test_runs_and_templates_are_backfilled(old_database, foreign_keys, root_present):
    from recap.db.resource import Resource

    url, engine, ids = old_database
    with engine.begin() as conn:
        if root_present:
            conn.execute(
                sa.text("""
                INSERT INTO resource_template (id, name, version, namespace_id, status, revision)
                VALUES (:id, '__root__', '1.0', :ns, 'MUTABLE', 1)
            """),
                {"id": ROOT_ID, "ns": ids["ns"]},
            )
        before = _snapshot(conn, "resource")
        properties = _snapshot(conn, "property")
    inspector = sa.inspect(engine)
    columns = _columns(inspector)
    fks = inspector.get_foreign_keys("resource")
    indexes = inspector.get_indexes("resource")
    uniques = inspector.get_unique_constraints("resource")
    if foreign_keys:
        _run_with_foreign_keys(engine, "upgrade")
    else:
        apply_migrations(url)
    with engine.connect() as conn:
        system = (
            conn.execute(
                sa.text("SELECT * FROM resource_template WHERE id=:id"),
                {"id": SYSTEM_ID},
            )
            .mappings()
            .one()
        )
        assert system["namespace_id"] == ids["ns" if root_present else "other_ns"]
        assert system["parent_id"] == (ROOT_ID if root_present else None)
        assert system["slug"] == "__process_run__"
        assert (
            system["name"],
            system["status"],
            system["version"],
            system["revision"],
        ) == ("__process_run__", "ACTIVE", "1.0", 1)
        assert (
            conn.scalar(
                sa.text("SELECT count(*) FROM resource_type WHERE name='process_run'")
            )
            == 1
        )
        assert (
            conn.scalar(
                sa.text(
                    "SELECT resource_type_id FROM resource_template_type_association WHERE resource_template_id=:id"
                ),
                {"id": SYSTEM_ID},
            )
            == ids["type_id"]
        )
        for template in [ids["template"], ids["empty_template"]]:
            slots = conn.execute(
                sa.text(
                    "SELECT name, direction, required, multiple, resource_type_id FROM resource_slot WHERE process_template_id=:id AND name IN ('input_runs', 'this_run') ORDER BY name"
                ),
                {"id": template},
            ).all()
            assert slots == [
                ("input_runs", "input", 0, 1, ids["type_id"]),
                ("this_run", "output", 0, 0, ids["type_id"]),
            ]
        for run, status in zip(
            ids["runs"], ["MUTABLE", "ACTIVE", "ARCHIVED"], strict=True
        ):
            resource = (
                conn.execute(
                    sa.text("SELECT * FROM resource WHERE process_run_id=:id"),
                    {"id": run},
                )
                .mappings()
                .one()
            )
            assert (
                resource["name"],
                resource["slug"],
                resource["namespace_id"],
                resource["status"],
                resource["revision"],
                resource["resource_template_id"],
            ) == (
                f"Scan {status}",
                f"scan_{status.lower()}",
                ids["ns"],
                "MUTABLE" if status == "MUTABLE" else "ACTIVE",
                1,
                SYSTEM_ID,
            )
            assert conn.execute(
                sa.text("""
                SELECT a.resource_id, a.step_id FROM resource_assignment a JOIN resource_slot s ON s.id=a.resource_slot_id
                WHERE a.process_run_id=:id AND s.name='this_run'
            """),
                {"id": run},
            ).all() == [(resource["id"], None)]
        preserved = [
            row for row in _snapshot(conn, "resource") if row["process_run_id"] is None
        ]
        assert [
            {k: v for k, v in row.items() if k != "process_run_id"} for row in preserved
        ] == before
        assert (
            conn.scalar(
                sa.text("SELECT count(*) FROM resource_assignment WHERE id=:id"),
                {"id": ids["assignment"]},
            )
            == 1
        )
        assert _snapshot(conn, "property") == properties
    reflected = sa.inspect(engine)
    assert _columns(reflected) == columns
    assert reflected.get_indexes("resource") == indexes
    assert all(fk in reflected.get_foreign_keys("resource") for fk in fks)
    assert all(uq in reflected.get_unique_constraints("resource") for uq in uniques)
    link = next(
        col
        for col in reflected.get_columns("resource")
        if col["name"] == "process_run_id"
    )
    assert link["nullable"]
    assert str(link["type"]) == Resource.__table__.c.process_run_id.type.compile(
        dialect=engine.dialect
    )
    assert any(
        fk["constrained_columns"] == ["process_run_id"]
        and fk["referred_table"] == "process_run"
        for fk in reflected.get_foreign_keys("resource")
    )
    assert any(
        uq["column_names"] == ["process_run_id"]
        for uq in reflected.get_unique_constraints("resource")
    )
    orm_unique = next(
        constraint
        for constraint in Resource.__table__.constraints
        if isinstance(constraint, sa.UniqueConstraint)
        and list(constraint.columns.keys()) == ["process_run_id"]
    )
    assert orm_unique.name == "uq_resource_process_run_id"
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(
                sa.text("UPDATE resource SET process_run_id=:run WHERE id=:id"),
                {"run": ids["runs"][0], "id": ids["resource"]},
            )
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(
                sa.text("UPDATE resource SET process_run_id=:run WHERE id=:id"),
                {"run": uuid4().hex, "id": ids["resource"]},
            )


@pytest.mark.parametrize("reserved", ["input_runs", "this_run"])
def test_reserved_slot_name_stops_the_upgrade(old_database, reserved):
    url, engine, ids = old_database
    with engine.begin() as conn:
        conn.execute(
            sa.text("UPDATE resource_slot SET name=:name WHERE id=:id"),
            {"name": reserved, "id": ids["slot"]},
        )
        before = {
            table: _snapshot(conn, table)
            for table in [
                "resource",
                "resource_template",
                "resource_slot",
                "resource_type",
                "process_run",
            ]
        }
    with pytest.raises(ValueError, match=reserved):
        apply_migrations(url)
    assert "process_run_id" not in {
        c["name"] for c in sa.inspect(engine).get_columns("resource")
    }
    with engine.connect() as conn:
        assert {table: _snapshot(conn, table) for table in before} == before
        assert (
            conn.scalar(sa.text("SELECT version_num FROM alembic_version")) == PREVIOUS
        )


@pytest.mark.parametrize("foreign_keys", [False, True])
def test_downgrade_removes_run_resources_only(old_database, foreign_keys):
    url, engine, _ids = old_database
    tables = [
        "resource",
        "resource_template",
        "resource_slot",
        "resource_type",
        "resource_assignment",
        "property",
        "attribute_group_template",
    ]
    with engine.connect() as conn:
        before = {table: _snapshot(conn, table) for table in tables}
    if foreign_keys:
        _run_with_foreign_keys(engine, "upgrade")
        _run_with_foreign_keys(engine, "downgrade")
    else:
        apply_migrations(url)
        downgrade_migrations(url, PREVIOUS)
    with engine.connect() as conn:
        assert {table: _snapshot(conn, table) for table in tables} == before
    assert "process_run_id" not in {
        c["name"] for c in sa.inspect(engine).get_columns("resource")
    }


def test_backfill_crosses_batch_boundary(old_database):
    url, engine, ids = old_database
    with engine.begin() as conn:
        conn.execute(
            sa.text("""
            INSERT INTO process_run (id, name, description, process_template_id, namespace_id, status, revision)
            VALUES (:id, :name, '', :template, :ns, 'ACTIVE', 1)
        """),
            [
                {
                    "id": uuid4().hex,
                    "name": f"bulk-{i}",
                    "template": ids["template"],
                    "ns": ids["other_ns"],
                }
                for i in range(1001)
            ],
        )
    batches = {"resource": [], "resource_assignment": []}

    def record_batch(conn, cursor, statement, parameters, context, executemany):
        for table in batches:
            if statement.startswith(f"INSERT INTO {table} ("):
                batches[table].append(len(parameters) if executemany else 1)

    sa.event.listen(engine, "before_cursor_execute", record_batch)
    try:
        _run_with_foreign_keys(engine, "upgrade")
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_batch)
    assert batches == {"resource": [1000, 4], "resource_assignment": [1000, 4]}
    with engine.connect() as conn:
        assert (
            conn.scalar(
                sa.text(
                    "SELECT count(*) FROM resource WHERE process_run_id IS NOT NULL"
                )
            )
            == 1004
        )
        assert (
            conn.scalar(
                sa.text(
                    "SELECT count(*) FROM resource_assignment a JOIN resource_slot s ON s.id=a.resource_slot_id WHERE s.name='this_run'"
                )
            )
            == 1004
        )
        assert (
            conn.scalar(
                sa.text(
                    "SELECT count(*) FROM resource WHERE process_run_id IS NOT NULL AND namespace_id=:ns"
                ),
                {"ns": ids["other_ns"]},
            )
            == 1001
        )


def test_empty_database_without_namespace_is_valid(tmp_path):
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    apply_migrations(url, PREVIOUS)
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM namespace"))
        apply_migrations(url)
        with engine.connect() as conn:
            assert conn.scalar(sa.text("SELECT count(*) FROM resource_template")) == 0
        downgrade_migrations(url, PREVIOUS)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "reference", ["assignment", "child", "template", "binding", "nullable_resource"]
)
def test_downgrade_refuses_outside_references(old_database, reference):
    url, engine, ids = old_database
    apply_migrations(url)
    with engine.begin() as conn:
        managed = conn.scalar(
            sa.text("SELECT id FROM resource WHERE process_run_id=:id"),
            {"id": ids["runs"][0]},
        )
        builtin = conn.scalar(
            sa.text(
                "SELECT id FROM resource_slot WHERE process_template_id=:id AND name='this_run'"
            ),
            {"id": ids["template"]},
        )
        if reference == "assignment":
            conn.execute(
                sa.text(
                    "INSERT INTO resource_assignment (id, process_run_id, resource_slot_id, resource_id) VALUES (:id, :run, :slot, :resource)"
                ),
                {
                    "id": uuid4().hex,
                    "run": ids["runs"][1],
                    "slot": ids["slot"],
                    "resource": managed,
                },
            )
        elif reference == "child":
            conn.execute(
                sa.text("UPDATE resource SET copied_from_id=:managed WHERE id=:id"),
                {"managed": managed, "id": ids["resource"]},
            )
        elif reference == "template":
            conn.execute(
                sa.text("UPDATE resource_template SET parent_id=:system WHERE id=:id"),
                {"system": SYSTEM_ID, "id": ids["ordinary_template"]},
            )
        elif reference == "binding":
            step = uuid4().hex
            conn.execute(
                sa.text(
                    "INSERT INTO step_template (id, name, process_template_id) VALUES (:id, 'step', :template)"
                ),
                {"id": step, "template": ids["template"]},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO step_template_resource_slot_binding (id, step_template_id, resource_slot_id, role) VALUES (:id, :step, :slot, 'result')"
                ),
                {"id": uuid4().hex, "step": step, "slot": builtin},
            )
        else:
            run = uuid4().hex
            conn.execute(
                sa.text(
                    "INSERT INTO process_run (id, name, description, process_template_id, namespace_id, status, revision) VALUES (:id, 'outside', '', :template, :ns, 'MUTABLE', 1)"
                ),
                {"id": run, "template": ids["template"], "ns": ids["ns"]},
            )
            conn.execute(
                sa.text(
                    "UPDATE resource SET resource_template_id=NULL, process_run_id=:run, copied_from_id=:managed WHERE id=:id"
                ),
                {"run": run, "managed": managed, "id": ids["resource"]},
            )
        before = {
            table: _snapshot(conn, table)
            for table in [
                "resource",
                "resource_template",
                "resource_slot",
                "resource_assignment",
            ]
        }
    with pytest.raises(ValueError, match="outside references"):
        downgrade_migrations(url, PREVIOUS)
    with engine.connect() as conn:
        assert {table: _snapshot(conn, table) for table in before} == before


@pytest.mark.parametrize("expand", [False, True])
def test_run_link_is_materialized_as_scalar_metadata(old_database, expand):
    from uuid import UUID

    from sqlalchemy.orm import sessionmaker

    from recap.adapter.local import LocalBackend

    url, engine, ids = old_database
    apply_migrations(url)
    backend = LocalBackend(sessionmaker(bind=engine))
    schema = backend.get_resource(
        UUID(ids["ns"]), "Scan MUTABLE", "__process_run__", expand=expand
    )
    assert schema.process_run_id == UUID(ids["runs"][0])
    assert schema.model_dump(mode="json")["process_run_id"] == str(UUID(ids["runs"][0]))


def test_downgrade_preserves_unrelated_reserved_names(old_database):
    url, engine, ids = old_database
    apply_migrations(url)
    with engine.begin() as conn:
        template, type_id, slot = uuid4().hex, uuid4().hex, uuid4().hex
        conn.execute(
            sa.text(
                "INSERT INTO process_template (id, name, version, namespace_id, status, revision) VALUES (:id, 'later', '1.0', :ns, 'ACTIVE', 1)"
            ),
            {"id": template, "ns": ids["ns"]},
        )
        conn.execute(
            sa.text("INSERT INTO resource_type (id, name) VALUES (:id, 'other')"),
            {"id": type_id},
        )
        conn.execute(
            sa.text(
                "INSERT INTO resource_slot (id, name, process_template_id, resource_type_id, direction) VALUES (:id, 'input_runs', :template, :type, 'input')"
            ),
            {"id": slot, "template": template, "type": type_id},
        )
        conn.execute(
            sa.text("UPDATE resource_template SET name='__process_run__' WHERE id=:id"),
            {"id": ids["ordinary_template"]},
        )
    downgrade_migrations(url, PREVIOUS)
    with engine.connect() as conn:
        assert (
            conn.scalar(
                sa.text("SELECT name FROM resource_slot WHERE id=:id"), {"id": slot}
            )
            == "input_runs"
        )
        assert (
            conn.scalar(
                sa.text("SELECT name FROM resource_template WHERE id=:id"),
                {"id": ids["ordinary_template"]},
            )
            == "__process_run__"
        )
