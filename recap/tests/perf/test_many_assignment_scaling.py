"""Deterministic resource-membership work, independent of wall-clock timing."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from recap.db.assignment_collection import AssignmentGroup
from recap.db.namespace import Namespace
from recap.db.process import (
    ProcessRun,
    ProcessTemplate,
    ResourceSlot,
    resources_frozen_by,
)
from recap.db.resource import Resource, ResourceTemplate, ResourceType
from recap.db.step import StepTemplate
from recap.utils.general import Direction

pytestmark = pytest.mark.performance


@pytest.mark.parametrize("bound_steps", [0, 1, 3])
def test_assign_many_resources_does_not_rescan_existing_selections(
    engine, apply_migrations, monkeypatch, bound_steps
):
    reads = 0

    class CountedRows(list):
        def __getitem__(self, index):
            nonlocal reads
            reads += 1
            return super().__getitem__(index)

        def __iter__(self):
            nonlocal reads
            for row in super().__iter__():
                reads += 1
                yield row

    original = AssignmentGroup.__init__

    def counted(group, owner, slot):
        original(group, owner, slot)
        group._rows = CountedRows()

    monkeypatch.setattr(AssignmentGroup, "__init__", counted)
    work = []
    with Session(engine) as session:
        for count in (100, 200):
            namespace = Namespace(path=f"scaling-{uuid4()}", metadata_json={})
            rt = ResourceType(name=f"type-{uuid4()}")
            template = ProcessTemplate(namespace=namespace, name="pool", version="1")
            slot = ResourceSlot(
                name="samples",
                process_template=template,
                resource_type=rt,
                direction=Direction.input,
                multiple=True,
            )
            resource_template = ResourceTemplate(
                namespace=namespace, name="sample", types=[rt]
            )
            for index in range(bound_steps):
                step = StepTemplate(name=f"step-{index}", process_template=template)
                step.resource_slots["inputs"] = slot
            run = ProcessRun(
                namespace=namespace, name="run", description="", template=template
            )
            resources = [
                Resource(
                    namespace=namespace, name=f"r-{index}", template=resource_template
                )
                for index in range(count)
            ]
            session.add_all([run, *resources])
            session.flush()
            reads = 0
            with session.no_autoflush:
                rows = [run.assign(slot, resource) for resource in resources]
                assert run.assign(slot, resources[0]) is rows[0]
            work.append(reads)
            assert reads <= 20 * count * (1 + bound_steps)
            assert [row.resource for row in run.assignments[slot]] == resources
            for step in run.steps.values():
                assert [row.resource for row in step.assignments[slot]] == resources
            session.rollback()
    assert work[1] <= 2.5 * max(work[0], 1)


def test_frozen_root_deduplication_is_ordered_and_linear(
    engine, apply_migrations, monkeypatch
):
    comparisons = 0

    def counted(left, right):
        nonlocal comparisons
        comparisons += 1
        return left is right

    monkeypatch.setattr(Resource, "__eq__", counted)
    monkeypatch.setattr(Resource, "__hash__", object.__hash__)
    work = []
    with Session(engine) as session:
        for count in (100, 200):
            namespace = Namespace(path=f"roots-{uuid4()}", metadata_json={})
            template = ResourceTemplate(namespace=namespace, name="root-template")
            roots = [
                Resource(namespace=namespace, name=f"root-{i}", template=template)
                for i in range(count)
            ]
            children = [
                Resource(
                    namespace=namespace, name="child", template=template, parent=root
                )
                for root in roots
            ]
            run = SimpleNamespace(id=None)
            slot = SimpleNamespace(direction=Direction.output)
            rows = [
                SimpleNamespace(
                    resource=resource, resource_slot=slot, step_id=None, step=None
                )
                for resource in [*children, *roots, *children[::-1]]
            ]
            comparisons = 0
            result = resources_frozen_by(session, run, rows)
            work.append(comparisons)
            assert [id(resource) for resource in result] == [id(root) for root in roots]
            assert comparisons <= 20 * count
    assert work[1] <= 2.5 * max(work[0], 1)
