"""End-to-end public API workflow for local and REST deployments."""

import pytest

from recap.client import RecapClient
from recap.lifecycle import LifecycleStatus
from recap.utils.general import Direction


@pytest.fixture(params=["local", "remote"], ids=["local", "rest"])
def end_to_end_client(request, tmp_path, rest_loopback_client):
    if request.param == "local":
        with RecapClient.from_sqlite(tmp_path / "end-to-end.db") as client:
            yield client
        return

    yield rest_loopback_client


@pytest.mark.integration
def test_complete_recap_workflow(end_to_end_client):
    """Create, execute, and query a complete provenance workflow."""
    client = end_to_end_client
    client.create_namespace("facility")
    client.create_namespace("facility/beamline")
    scoped = client.namespace("facility/beamline")

    namespace = scoped.update_namespace(
        metadata={"beamline": "AMX", "proposal": "E2E-001"}
    )
    assert namespace.metadata == {"beamline": "AMX", "proposal": "E2E-001"}

    with scoped.build_resource_template(
        name="E2E plate", type_names=["container", "plate"]
    ) as resource_template:
        resource_template.add_properties(
            {"metrics": [{"name": "rating", "type": "int", "default": 1}]}
        )
        resource_template.finalize()

    plate = scoped.create_resource("plate-001", "E2E plate")
    with scoped.build_resource(resource_id=plate.id) as resource_builder:
        resource = resource_builder.get_model()
        resource.properties.metrics.rating = 12
        resource_builder.set_model(resource)
        resource_builder.finalize()

    with scoped.build_process_template("E2E workflow", "1.0") as process_template:
        process_template.add_resource_slot("plate", "container", Direction.input)
        (
            process_template.add_step("Collect")
            .add_parameters(
                {"exposure": [{"name": "dwell", "type": "int", "default": 1}]}
            )
            .bind_slot("source", "plate")
            .close_step()
        )
        process_template.finalize()

    with scoped.build_process_run(
        "run-001", "End-to-end collection", "E2E workflow", "1.0"
    ) as process_run:
        process_run.assign_resource("plate", plate)
        parameters = process_run.get_params("Collect")
        parameters.exposure.dwell = 15
        process_run.set_params(parameters)
        process_run.finalize()

    query = scoped.query_maker()
    loaded_plate = query.resources(load="eager").filter(name="plate-001").first()
    loaded_run = query.process_runs(load="eager").filter(name="run-001").first()

    assert loaded_plate is not None
    assert loaded_plate.status is LifecycleStatus.ACTIVE
    assert loaded_plate.properties.metrics.rating.value == 12
    assert loaded_run is not None
    assert loaded_run.status is LifecycleStatus.ACTIVE
    assert loaded_run.steps["Collect"].parameters.exposure.dwell.value == 15
    assert loaded_run.assigned_resources["plate"].resource is loaded_plate
    assert query.resources().filter(name="plate-001").count() == 1
    assert query.process_runs().filter(name="run-001").count() == 1


@pytest.mark.integration
def test_decision_session_is_expressible_with_templates(end_to_end_client):
    """Persist decisions and selected run evidence without special session concepts."""
    client = end_to_end_client
    client.create_namespace("decision-session")
    scoped = client.namespace("decision-session")

    for name, type_name in (
        ("Agent", "agent"),
        ("Decision", "decision"),
        ("Sample", "sample"),
        ("File", "file"),
    ):
        with scoped.build_resource_template(
            name=name, type_names=[type_name]
        ) as template:
            template.finalize()

    with scoped.build_process_template("Measure", "1.0") as template:
        template.add_resource_slot("sample", "sample", Direction.input)
        template.add_resource_slot("result", "file", Direction.output)
        template.add_resource_slot(
            "decision", "decision", Direction.input, required=False
        )
        template.finalize()

    with scoped.build_process_template("Agent Session", "1.0") as template:
        template.add_resource_slot("agent", "agent", Direction.input)
        template.add_resource_slot(
            "decisions", "decision", Direction.output, multiple=True
        )
        (
            template.add_step("Reason")
            .add_parameters(
                {"reason": [{"name": "text", "type": "str", "default": ""}]}
            )
            .bind_slot("evidence", "input_runs")
            .bind_slot("decision", "decisions")
            .close_step()
        )
        template.finalize()

    agent = scoped.create_resource("agent", "Agent")
    d1 = scoped.create_resource("d1", "Decision")
    d2 = scoped.create_resource("d2", "Decision")
    measurements = []
    for name in ("m1", "m2"):
        sample = scoped.create_resource(f"{name} sample", "Sample")
        result = scoped.create_resource(f"{name} result", "File")
        with scoped.build_process_run(name, "", "Measure", "1.0") as builder:
            builder.assign_resource("sample", sample)
            builder.assign_resource("result", result)
            builder.finalize()
        measurements.append(builder.process_run)
    m1, m2 = measurements

    with scoped.build_process_run("session", "", "Agent Session", "1.0") as builder:
        builder.assign_resource("agent", agent)
        builder.add_process_run(m1)
        builder.add_process_run(m2)
        builder.assign_resource("decisions", d1)
        builder.assign_resource("decisions", d2)
        builder.save()
        child = builder.process_run.steps["Reason"].generate_child(name="reason 1")
        child.resources["evidence"] = [builder.run_resource(m1)]
        child.resources["decision"] = [d1]
        child.parameters.reason.text = "m1 looked noisy"
        builder.add_child_step(child)
        # Persist the unfinished producer before a separate consumer finalizes.
        builder.save()
        session_id = builder.process_run.id
        with scoped.build_process_run(process_run_id=session_id) as reopened:
            saved_session = reopened.process_run
            assert saved_session.status is LifecycleStatus.MUTABLE
            assert saved_session.assigned_resources["agent"].resource.id == agent.id
            assert {
                a.resource.id for a in saved_session.assigned_resources["decisions"]
            } == {d1.id, d2.id}
            assert set(saved_session.input_run_ids) == {m1.id, m2.id}
            saved_reason = saved_session.steps["Reason"]["reason 1"]
            assert [r.process_run_id for r in saved_reason.resources["evidence"]] == [
                m1.id
            ]
            assert [r.id for r in saved_reason.resources["decision"]] == [d1.id]
            assert saved_reason.parameters.reason.text.value == "m1 looked noisy"

        sample = scoped.create_resource("m3 sample", "Sample")
        result = scoped.create_resource("m3 result", "File")
        with scoped.build_process_run("m3", "", "Measure", "1.0") as consumer:
            consumer.assign_resource("sample", sample)
            consumer.assign_resource("result", result)
            consumer.assign_resource("decision", d1)
            consumer.finalize()
        m3_id = consumer.process_run.id
        loaded_m3 = (
            scoped.query_maker().process_runs(load="eager").filter(id=m3_id).first()
        )
        assert loaded_m3 is not None
        assert loaded_m3.status is LifecycleStatus.ACTIVE
        assert loaded_m3.assigned_resources["decision"].resource.id == d1.id
        assert scoped.get_resource("d1", "Decision").status is LifecycleStatus.MUTABLE
        builder.finalize()

    session = (
        scoped.query_maker().process_runs(load="eager").filter(id=session_id).first()
    )
    m3 = scoped.query_maker().process_runs(load="eager").filter(id=m3_id).first()
    assert session is not None
    assert m3 is not None
    assert session.status is LifecycleStatus.ACTIVE
    assert m3.assigned_resources["decision"].resource.id == d1.id
    assert session.assigned_resources["agent"].resource.id == agent.id
    assert {a.resource.id for a in session.assigned_resources["decisions"]} == {
        d1.id,
        d2.id,
    }
    assert set(session.input_run_ids) == {m1.id, m2.id}
    assert {
        a.resource.process_run_id for a in session.assigned_resources["input_runs"]
    } == {m1.id, m2.id}
    assert scoped.get_resource("d1", "Decision").status is LifecycleStatus.ACTIVE
    assert scoped.get_resource("d2", "Decision").status is LifecycleStatus.ACTIVE
    users_of_d1 = (
        scoped.query_maker().process_runs().filter(assignments__resource_id=d1.id).all()
    )
    assert {run.id for run in users_of_d1} == {session.id, m3.id}
    reason = session.steps["Reason"]["reason 1"]
    assert [r.process_run_id for r in reason.resources["evidence"]] == [m1.id]
    assert [r.id for r in reason.resources["decision"]] == [d1.id]
    assert reason.parameters.reason.text.value == "m1 looked noisy"
    assert session.steps["Reason"].parameters.reason.text.value == ""
    assert [
        run.id for run in scoped.query_maker().process_runs().with_input_run(m1).all()
    ] == [session.id]
    assert [
        run.id for run in scoped.query_maker().process_runs().with_input_run(m2).all()
    ] == [session.id]
