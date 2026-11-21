from uuid import UUID, uuid4

import pytest
from sqlalchemy import MetaData, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from recap.db.process import ResourceSlot
from recap.schemas.resource import ResourceSlotSchema
from recap.utils.migrations import apply_migrations, downgrade_migrations

OLD_REVISION = "a12f9d4b7e30"
SLOT_REVISION = "d6b8a3c1f920"


@pytest.fixture
def slot_database(tmp_path):
    url = f"sqlite:///{tmp_path / 'slots.db'}"
    apply_migrations(url, revision=OLD_REVISION)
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
            "parent",
            "child",
        )
    }
    with engine.begin() as connection:
        namespace_id = connection.scalar(
            text("SELECT id FROM namespace WHERE path = ''")
        )
        owned = {"namespace_id": namespace_id, "status": "MUTABLE", "revision": 1}
        connection.execute(
            tables["process_template"].insert(),
            {
                "id": ids["template"],
                "name": "Pool",
                "version": "1.0",
                **owned,
            },
        )
        connection.execute(
            tables["resource_type"].insert(), {"id": ids["type"], "name": "sample"}
        )
        connection.execute(
            tables["resource_slot"].insert(),
            {
                "id": ids["slot"],
                "name": "samples",
                "process_template_id": ids["template"],
                "resource_type_id": ids["type"],
                "direction": "input",
            },
        )
        connection.execute(
            tables["process_run"].insert(),
            {
                "id": ids["run"],
                "name": "run",
                "description": "",
                "process_template_id": ids["template"],
                **owned,
            },
        )
        connection.execute(
            tables["resource_template"].insert(),
            {
                "id": ids["resource_template"],
                "name": "Sample",
                "version": "1.0",
                **owned,
            },
        )
        for index in range(2):
            ids[f"resource{index}"] = uuid4().hex
            connection.execute(
                tables["resource"].insert(),
                {
                    "id": ids[f"resource{index}"],
                    "name": f"sample{index}",
                    "resource_template_id": ids["resource_template"],
                    **owned,
                },
            )
        step_template_id = uuid4().hex
        connection.execute(
            tables["step_template"].insert(),
            {
                "id": step_template_id,
                "name": "Collect",
                "process_template_id": ids["template"],
            },
        )
        for name, parent_id in (("parent", None), ("child", ids["parent"])):
            connection.execute(
                tables["step"].insert(),
                {
                    "id": ids[name],
                    "name": name,
                    "parent_id": parent_id,
                    "state": "PENDING",
                    "process_run_id": ids["run"],
                    "step_template_id": step_template_id,
                },
            )
        for step_id in (None, ids["parent"], ids["child"]):
            _insert_assignment(connection, ids, step_id, ids["resource0"])
    try:
        yield url, engine, ids
    finally:
        engine.dispose()


def _insert_assignment(connection, ids, step_id, resource_id):
    connection.execute(
        text("""
        INSERT INTO resource_assignment (id, process_run_id, resource_slot_id, step_id, resource_id)
        VALUES (:id, :run_id, :slot_id, :step_id, :resource_id)
    """),
        {
            "id": uuid4().hex,
            "run_id": ids["run"],
            "slot_id": ids["slot"],
            "step_id": step_id,
            "resource_id": resource_id,
        },
    )


def _snapshot(engine):
    with engine.connect() as connection:
        return {
            table: connection.execute(text(f"SELECT * FROM {table} ORDER BY id")).all()
            for table in ("resource_slot", "resource_assignment", "step")
        }


def _constraints(engine):
    return {
        item["name"]: item["column_names"]
        for item in inspect(engine).get_unique_constraints("resource_assignment")
    }


def _schema_snapshot(engine):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")
        ).all()


def test_existing_slots_migrate_as_single(slot_database):
    url, engine, ids = slot_database
    before = _snapshot(engine)
    apply_migrations(url, revision=SLOT_REVISION)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT multiple FROM resource_slot")) == 0
    assert _constraints(engine) == {
        "uq_run_slot_step_resource": [
            "process_run_id",
            "resource_slot_id",
            "step_id",
            "resource_id",
        ]
    }
    after = _snapshot(engine)
    assert after["resource_assignment"] == before["resource_assignment"]
    assert after["step"] == before["step"]
    assert tuple(after["resource_slot"][0][:-1]) == tuple(before["resource_slot"][0])
    with Session(engine) as session:
        slot = session.get(ResourceSlot, UUID(ids["slot"]))
        assert slot.multiple is False
        assert ResourceSlotSchema.model_validate(slot).multiple is False
    downgrade_migrations(url, OLD_REVISION)
    assert "multiple" not in {
        column["name"] for column in inspect(engine).get_columns("resource_slot")
    }
    assert _constraints(engine) == {
        "uq_run_slot_step": ["process_run_id", "resource_slot_id", "step_id"]
    }
    assert _snapshot(engine) == before
    apply_migrations(url, revision=SLOT_REVISION)
    assert _snapshot(engine) == after


@pytest.mark.parametrize("scope", ["run", "parent", "child"])
@pytest.mark.parametrize("multiple", [False, True])
def test_downgrade_refuses_multiple_assignments_without_changes(
    slot_database, scope, multiple
):
    url, engine, ids = slot_database
    apply_migrations(url, revision=SLOT_REVISION)
    step_id = None if scope == "run" else ids[scope]
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE resource_slot SET multiple = :multiple"),
            {"multiple": multiple},
        )
        _insert_assignment(connection, ids, step_id, ids["resource1"])
    before = _snapshot(engine)
    schema = _schema_snapshot(engine)
    constraints = _constraints(engine)
    with pytest.raises(ValueError, match="Cannot downgrade.*multiple.*assignments"):
        downgrade_migrations(url, OLD_REVISION)
    assert _snapshot(engine) == before
    assert _schema_snapshot(engine) == schema
    assert _constraints(engine) == constraints
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            != OLD_REVISION
        )


def test_new_assignment_constraint_allows_distinct_resources_per_step(slot_database):
    url, engine, ids = slot_database
    apply_migrations(url)
    with engine.begin() as connection:
        _insert_assignment(connection, ids, ids["child"], ids["resource1"])
    with pytest.raises(IntegrityError), engine.begin() as connection:
        _insert_assignment(connection, ids, ids["child"], ids["resource1"])


@pytest.mark.parametrize(
    "multiple", [None, False, True], ids=["default", "single", "many"]
)
def test_slot_orm_and_schema_hydrate_multiple(slot_database, multiple):
    url, engine, ids = slot_database
    apply_migrations(url)
    values = {} if multiple is None else {"multiple": multiple}
    with Session(engine) as session:
        slot = ResourceSlot(
            name="new-slot",
            process_template_id=UUID(ids["template"]),
            resource_type_id=UUID(ids["type"]),
            direction="input",
            **values,
        )
        session.add(slot)
        session.commit()
        slot_id = slot.id
    with Session(engine) as session:
        slot = session.get(ResourceSlot, slot_id)
        expected = multiple is True
        assert slot.multiple is expected
        schema = ResourceSlotSchema.model_validate(slot)
        assert schema.multiple is expected
        assert (
            ResourceSlotSchema.model_validate_json(schema.model_dump_json()).multiple
            is expected
        )


def test_upgrade_preserves_legacy_null_step_duplicates(slot_database):
    url, engine, ids = slot_database
    # SQLite's old unique constraint did not reject NULL step IDs. Upgrade must
    # preserve those rows, not silently repair historical data or add an index.
    with engine.begin() as connection:
        _insert_assignment(connection, ids, None, ids["resource0"])
    before = _snapshot(engine)["resource_assignment"]
    apply_migrations(url, revision=SLOT_REVISION)
    assert _snapshot(engine)["resource_assignment"] == before
    with pytest.raises(ValueError, match="Cannot downgrade.*multiple.*assignments"):
        downgrade_migrations(url, OLD_REVISION)
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
