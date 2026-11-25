from __future__ import annotations

import pytest
from sqlalchemy import JSON, Select
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import visitors

from recap.adapter.schema_registry import SCHEMA_REGISTRY
from recap.adapter.transport import QueryRequest
from recap.authorization.query import AuthorizedQuery
from recap.commands.context import build_local_command_context
from recap.db.attribute import AttributeGroupTemplate, AttributeTemplate
from recap.db.process import ProcessRun, ProcessTemplate
from recap.db.resource import Resource, ResourceTemplate, ResourceType
from recap.db.step import StepTemplate
from recap.dsl.query import Field, QuerySpec
from recap.exceptions import UnloadedFieldError, UnloadedFieldWarning
from recap.run_resource import PROCESS_RUN_RESOURCE_TEMPLATE_ID
from recap.schemas.namespace import NamespaceSchema
from recap.schemas.process import (
    ProcessRunSchema,
    ProcessTemplateSchema,
)
from recap.schemas.resource import (
    ResourceSchema,
    ResourceTemplateSchema,
)
from recap.tests.helpers.query_graphs import (  # noqa: F401
    active_namespace,
    make_query,
    seed_process_run,
)
from recap.utils.database import get_or_create


@pytest.mark.parametrize(
    "schema, related, filters",
    [
        (ProcessRunSchema, "namespace.path", {}),
        (ResourceSchema, "namespace.path", {}),
        (ProcessTemplateSchema, "namespace.path", {}),
        (ResourceTemplateSchema, "namespace.path", {}),
        (NamespaceSchema, "parent.path", {}),
        (
            ProcessRunSchema,
            "namespace.path",
            {
                "parameter_filters": [
                    {"name": "exposure", "value": 1, "value_type": "int"}
                ]
            },
        ),
        (
            ResourceSchema,
            "namespace.path",
            {
                "property_filters": [
                    {"name": "reading", "value": 1, "value_type": "int"}
                ]
            },
        ),
        (
            ResourceTemplateSchema,
            "types.name",
            {"filters": {"types__names_in": ["alpha", "zulu"]}},
        ),
    ],
)
def test_related_order_selection_is_postgresql_compatible(
    db_session, schema, related, filters
):
    query = make_query(db_session)
    context = build_local_command_context()
    spec = QuerySpec(orderings=[Field(related).asc()], **filters)
    authorization = AuthorizedQuery.for_spec(
        context.policy,
        context.actor,
        namespace_path=query.context.path,
        include_mutable=False,
    )
    stmt = query.backend._build_select(schema, spec, query.context.path, authorization)
    dialect = postgresql.dialect()
    sql = str(stmt.compile(dialect=dialect))
    assert "ORDER BY" in sql
    # Check every SELECT stage against PostgreSQL's DISTINCT restrictions, not
    # only the final projection: JSON has no equality operator, and ordered
    # expressions must be projected when DISTINCT is used.
    for stage in visitors.iterate(stmt):
        if not isinstance(stage, Select) or not stage._distinct:
            continue
        for column in stage.selected_columns:
            assert not isinstance(column.type.dialect_impl(dialect), JSON), sql
        for ordered in stage._order_by_clauses:
            expression = getattr(ordered, "element", ordered)
            assert any(
                column.shares_lineage(expression) for column in stage.selected_columns
            ), sql
    model = SCHEMA_REGISTRY.by_model(schema).orm_model
    json_columns = [
        column for column in model.__table__.columns if isinstance(column.type, JSON)
    ]
    if schema in (ProcessTemplateSchema, ResourceTemplateSchema, NamespaceSchema):
        assert json_columns
        assert all(
            column.type.compile(dialect=dialect) == "JSON" for column in json_columns
        )


@pytest.mark.parametrize(
    "descending, expected", [(False, ["C", "A", "B"]), (True, ["A", "B", "C"])]
)
def test_related_many_order_pages_use_first_matching_row(
    command_client, descending, expected
):
    with command_client.build_process_template("Ordering", "1") as template:
        template.finalize()
    producers = {}
    for name in ("Alpha", "Zulu"):
        with command_client.build_process_run(name, "", "Ordering", "1") as builder:
            builder.finalize()
        producers[name] = builder.process_run
    for name, members in [("A", ["Alpha", "Zulu"]), ("B", ["Zulu"]), ("C", ["Alpha"])]:
        with command_client.build_process_run(name, "", "Ordering", "1") as builder:
            for member in members:
                builder.add_process_run(producers[member])
            builder.finalize()
    related = Field("assignments.resource.name")
    root = Field("name")
    query = (
        command_client.query_maker()
        .process_runs()
        .where(
            Field("assignments.resource.process_run_id").in_(
                [run.id for run in producers.values()]
            )
        )
        .where(Field("id").not_in([run.id for run in producers.values()]))
        .order_by(
            related.desc() if descending else related.asc(),
            root.asc() if descending else root.desc(),
        )
    )
    assert [run.name for run in query.all()] == expected
    assert query.count() == 3
    for offset, name in enumerate(expected):
        page = query.limit(1).offset(offset)
        assert [run.name for run in page.all()] == [name]
        assert page.count() == 3
    assert query.filter(name="A").count() == 1
    assert [run.name for run in query.filter(name="A").all()] == ["A"]


@pytest.mark.parametrize(
    "kind", ["process_template", "resource_template", "resource_template_types_filter"]
)
@pytest.mark.parametrize(
    "descending, expected", [(False, ["C", "A", "B"]), (True, ["A", "B", "C"])]
)
def test_json_template_related_many_order_pages(
    command_client, kind, descending, expected
):
    for name, members in [("A", ["alpha", "zulu"]), ("B", ["zulu"]), ("C", ["alpha"])]:
        if kind == "process_template":
            with command_client.build_process_template(name, "1") as builder:
                for member in members:
                    builder.add_resource_slot(
                        member,
                        "evidence",
                        "input",
                        create_resource_type=True,
                        required=False,
                    )
                builder.finalize()
        else:
            with command_client.build_resource_template(
                name=name, type_names=members
            ) as builder:
                builder.finalize()
    if kind == "process_template":
        query = command_client.query_maker().process_templates()
        related = Field("resource_slots.name")
    else:
        query = command_client.query_maker().resource_templates()
        related = Field("types.name")
    if kind == "resource_template_types_filter":
        query = query.filter(types__names_in=["alpha", "zulu"])
    else:
        query = query.where(related.in_(["alpha", "zulu"]))
    query = query.order_by(
        related.desc() if descending else related.asc(),
        Field("name").asc() if descending else Field("name").desc(),
    )
    assert [template.name for template in query.all()] == expected
    assert all(template.labels == [] for template in query.all())
    assert query.count() == 3
    for offset, name in enumerate(expected):
        assert [template.name for template in query.limit(1).offset(offset).all()] == [
            name
        ]
        assert query.limit(1).offset(offset).count() == 3


@pytest.mark.parametrize(
    "descending, expected", [(False, ["", "p", "p/q"]), (True, ["p", "p/q", ""])]
)
def test_json_namespace_related_many_order_pages(db_session, descending, expected):
    from recap.db.namespace import Namespace
    from recap.dsl.query import QueryDSL
    from recap.lifecycle import LifecycleStatus
    from recap.schemas.namespace import NamespaceContext

    original = make_query(db_session)
    base = original.context.path
    root = db_session.get(Namespace, original.context.id)
    nodes = {"": root}
    for suffix in ("p", "p/q", "p/z", "p/q/child"):
        parent_suffix = suffix.rpartition("/")[0]
        nodes[suffix] = Namespace(
            path=f"{base}/{suffix}",
            parent=nodes[parent_suffix],
            status=LifecycleStatus.ACTIVE,
            metadata_json={"suffix": suffix},
        )
        db_session.add(nodes[suffix])
    db_session.commit()
    related = Field("children.path")
    context = NamespaceContext(id=nodes["p/q"].id, path=nodes["p/q"].path)
    query = (
        QueryDSL(original.backend, context=context)
        .namespaces()
        .where(related.starts_with(f"{base}/p"))
        .order_by(related.desc() if descending else related.asc())
    )
    paths = {node.path: suffix for suffix, node in nodes.items()}
    assert [paths[namespace.path] for namespace in query.all()] == expected
    assert query.count() == 3
    for offset, path in enumerate(expected):
        assert [
            paths[namespace.path] for namespace in query.limit(1).offset(offset).all()
        ] == [path]
        assert query.limit(1).offset(offset).count() == 3


@pytest.fixture
def assignment_query_graph(command_client):
    with command_client.build_process_template("Analyze", "1") as template:
        template.add_resource_slot(
            "custom", "process_run", "input", required=False, multiple=True
        )
        template.finalize()
    with command_client.build_process_run("Producer", "", "Analyze", "1") as builder:
        builder.finalize()
    producer = builder.process_run
    consumers = []
    for name in ("A", "B", "C"):
        with command_client.build_process_run(name, "", "Analyze", "1") as builder:
            for slot in ("input_runs", "custom"):
                builder.assign_resource(
                    slot, producer.assigned_resources["this_run"].resource
                )
            builder.finalize()
        consumers.append(builder.process_run)
    return command_client, producer, consumers


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    "path", ["assignments__resource__process_run_id", "assignments__resource_id"]
)
def test_relationship_uuid_filters_count_distinct_roots(
    assignment_query_graph, as_json, path
):
    client, producer, consumers = assignment_query_graph
    value = (
        producer.id
        if path.endswith("process_run_id")
        else producer.assigned_resources["this_run"].resource.id
    )
    query = (
        client.query_maker()
        .process_runs()
        .filter(**{path: str(value) if as_json else value})
        .where(Field("id") != producer.id)
        .order_by(Field("name"))
    )
    assert [r.id for r in query.all()] == [r.id for r in consumers]
    assert query.count() == 3
    page = query.limit(1).offset(1)
    assert [r.id for r in page.all()] == [consumers[1].id]
    assert page.count() == 3  # Count remains independent of pagination.
    assert query.filter(name="B").count() == 1
    assert [r.id for r in query.filter(name="B").all()] == [consumers[1].id]
    assert query.filter(name="missing").count() == 0


@pytest.mark.parametrize(
    "path", ["assignments__resource_id", "assignments__resource__process_run_id"]
)
def test_relationship_uuid_filter_rejects_invalid_values(command_client, path):
    from recap.exceptions import RecapValidationError

    query = command_client.query_maker().process_runs().filter(**{path: "not-a-uuid"})
    for method in (query.all, query.count):
        with pytest.raises((ValueError, RecapValidationError)):
            method()


def test_run_resources_are_hidden_by_default(command_client):
    scoped = command_client
    with scoped.build_process_template("Analyze", "1.0"):
        pass
    with scoped.build_process_run("Run", "", "Analyze", "1.0") as builder:
        builder.finalize()
    run = builder.process_run
    own = run.assigned_resources["this_run"].resource
    resources = scoped.query_maker().resources()
    assert resources.count() == 0
    assert resources.all() == []
    assert resources.filter(id=own.id).first() is None
    assert resources.where(Field("id") == own.id).count() == 0
    shown = (
        resources.include_run_resources()
        .filter(id=own.id)
        .where(Field("name") == "Run")
        .order_by(Field("name"))
        .include_template()
        .limit(2)
        .offset(0)
        .include_archived()
    )
    assert shown.count() == 1
    assert shown.first().process_run_id == run.id
    assert [r.id for r in shown.all()] == [own.id]
    assert resources.count() == 0  # The original query is immutable.
    graph = scoped.query_maker().process_runs().include_resources().first()
    assert graph.assigned_resources["this_run"].resource.id == own.id
    templates = scoped.query_maker().resource_templates().include_archived()
    assert templates.filter(id=PROCESS_RUN_RESOURCE_TEMPLATE_ID).all() == []
    assert templates.where(Field("id") == PROCESS_RUN_RESOURCE_TEMPLATE_ID).count() == 0
    assert "__process_run__" not in [t.name for t in templates.all()]


def test_run_resource_query_flag_is_omitted_unless_enabled():
    default = QueryRequest.from_query(ResourceSchema, QuerySpec(), namespace_path="")
    assert "include_run_resources" not in default.spec
    enabled = QueryRequest.from_query(
        ResourceSchema, QuerySpec(include_run_resources=True), namespace_path=""
    )
    assert enabled.spec["include_run_resources"] is True


def test_run_resource_query_flag_survives_resource_helpers(read_client):
    base = read_client.query_maker().resources().include_run_resources()
    clones = [
        base.filter(name="plate-1"),
        base.where(Field("name") == "plate-1"),
        base.order_by(Field("name")),
        base.include("properties"),
        base.limit(1),
        base.offset(1),
        base.include_archived(),
        base.include_template(),
        base.filter_property("height", eq=1),
        base.under_parent(PROCESS_RUN_RESOURCE_TEMPLATE_ID),
        base.descendants(PROCESS_RUN_RESOURCE_TEMPLATE_ID),
    ]
    assert all(q._spec.include_run_resources is True for q in clones)


def test_run_resource_opt_in_keeps_existing_namespace_and_lifecycle_filters(
    command_client,
):
    command_client.create_namespace("parent")
    command_client.create_namespace("parent/child")
    command_client.create_namespace("sibling")
    parent = command_client.namespace("parent")
    child = command_client.namespace("parent/child")
    sibling = command_client.namespace("sibling")
    with parent.build_process_template("Analyze", "1.0") as template:
        template.finalize()
    with parent.build_process_run("Mutable", "", "Analyze", "1.0") as builder:
        pass
    mutable = builder.process_run.assigned_resources["this_run"].resource
    with parent.build_process_run("Active", "", "Analyze", "1.0") as builder:
        builder.finalize()
    active = builder.process_run.assigned_resources["this_run"].resource
    q = child.query_maker().resources().include_run_resources()
    assert [r.id for r in q.all()] == [active.id]
    assert q.filter(id=mutable.id).count() == 0
    assert sibling.query_maker().resources().include_run_resources().count() == 0
    shown_mutable = parent.connection_state.backend.query(
        ResourceSchema,
        QuerySpec(include_mutable=True, include_run_resources=True),
        namespace_path=parent.namespace_path,
    )
    assert {r.id for r in shown_mutable} == {mutable.id, active.id}


def test_run_resource_flag_reaches_rest_query_and_count_bodies(rest_loopback_client):
    import json

    scoped = rest_loopback_client
    with scoped.build_process_template("Analyze", "1.0"):
        pass
    with scoped.build_process_run("Run", "", "Analyze", "1.0") as builder:
        builder.finalize()
    http_client = scoped.connection_state.backend.reader._transport._client
    bodies = []

    def record(request):
        if "/query" in request.url.path:
            bodies.append(json.loads(request.content))

    http_client.event_hooks["request"].append(record)
    try:
        q = scoped.query_maker().resources()
        assert q.all() == []
        assert q.count() == 0
        assert len(q.include_run_resources().all()) == 1
        assert q.include_run_resources().count() == 1
    finally:
        http_client.event_hooks["request"].remove(record)
    assert len(bodies) == 4
    assert all("include_run_resources" not in body["spec"] for body in bodies[:2])
    assert all(body["spec"]["include_run_resources"] is True for body in bodies[2:])


def test_process_run_pagination_and_filtering(db_session):
    runs = [seed_process_run(db_session, name=f"batch-{idx}")[1] for idx in range(3)]
    names = sorted(run.name for run in runs)

    query = (
        make_query(db_session)
        .process_runs()
        .where(Field("name").starts_with("Run-batch"))
        .order_by(Field("name"))
    )

    # head = query.limit(2).as_models()
    # assert [run.name for run in head] == names[:2]

    third = query.offset(2).first()
    assert third.name == names[2]

    filtered = query.where(Field("name") == names[1]).all()
    assert [run.name for run in filtered] == [names[1]]


def test_process_run_include_resources(db_session):
    _, run = seed_process_run(db_session, name="resources", with_resource=True)

    loaded_run = (
        make_query(db_session)
        .process_runs()
        .filter(id=run.id)
        .include_resources()
        .first()
    )

    assert loaded_run is not None
    assignment = next(iter(loaded_run.assigned_resources.values()))
    assert assignment.resource.name.startswith("Resource-resources")


def test_unloaded_process_run_field_warns_by_default(db_session):
    _, run = seed_process_run(db_session, name="warn-resources", with_resource=True)
    loaded_run = make_query(db_session).process_runs().filter(id=run.id).first()

    assert loaded_run is not None
    with pytest.warns(UnloadedFieldWarning, match="include\\('resources'\\)"):
        assert loaded_run.assigned_resources == {}


def test_unloaded_process_run_field_raises_when_configured(db_session):
    _, run = seed_process_run(db_session, name="raise-resources", with_resource=True)
    loaded_run = (
        make_query(db_session)
        .process_runs(on_unloaded="raise")
        .filter(id=run.id)
        .first()
    )

    assert loaded_run is not None
    with pytest.raises(UnloadedFieldError, match="include\\('resources'\\)"):
        _ = loaded_run.assigned_resources


def test_unloaded_resource_field_warns_by_default(db_session):
    _, run = seed_process_run(db_session, name="warn-properties", with_resource=True)
    resource = next(run.assignments.rows()).resource
    loaded_resource = make_query(db_session).resources().filter(id=resource.id).first()

    assert loaded_resource is not None
    with pytest.warns(UnloadedFieldWarning, match="include\\('properties'\\)"):
        assert loaded_resource.properties == {}


def test_process_run_include_resources_populates_step_resources(db_session):
    _, run = seed_process_run(
        db_session,
        name="step-resources",
        with_resource=True,
        bind_step_slot=True,
        with_resource_child=True,
    )

    loaded_run = (
        make_query(db_session)
        .process_runs()
        .filter(id=run.id)
        .include_resources()
        .first()
    )

    assert loaded_run is not None
    step = loaded_run.steps["Step-step-resources"]
    assert "input_resource" in step.resources
    assert step.resources["input_resource"].name.startswith("Resource-step-resources")


def test_include_accepts_list_of_paths(db_session):
    query = (
        make_query(db_session)
        .process_runs()
        .include(["steps", "steps.parameters", "resources"])
    )
    assert query._spec.preloads == ["steps", "steps.parameters", "resources"]


def test_include_steps_with_parameters_adds_nested_preload(db_session):
    query = make_query(db_session).process_runs().include_steps(include_parameters=True)
    assert "steps" in query._spec.preloads
    assert "steps.parameters" in query._spec.preloads
    assert query._spec.load_mode == "none"


@pytest.mark.parametrize(
    ("factory", "schema"),
    [
        ("process_runs", ProcessRunSchema),
        ("process_templates", ProcessTemplateSchema),
        ("resources", ResourceSchema),
        ("resource_templates", ResourceTemplateSchema),
    ],
)
def test_query_defaults_use_canonical_models(factory, schema, read_client):
    query = getattr(read_client.query_maker(), factory)()

    assert query.model is schema
    assert query._spec.load_mode == "none"


@pytest.mark.parametrize(
    ("factory", "schema"),
    [
        ("process_runs", ProcessRunSchema),
        ("process_templates", ProcessTemplateSchema),
        ("resources", ResourceSchema),
        ("resource_templates", ResourceTemplateSchema),
    ],
)
def test_query_accepts_eager_load(factory, schema, read_client):
    query = getattr(read_client.query_maker(), factory)(load="eager")

    assert query._load == "eager"
    assert query.model is schema
    assert query._spec.load_mode == "eager"


def test_query_entity_and_load_parity(read_client):
    query = read_client.query_maker()

    resources = query.resources().filter(name="plate-1").all()
    templates = query.resource_templates().filter(name="Parity plate").all()
    runs = query.process_runs().filter(name="run-high").all()
    process_templates = query.process_templates().filter(name="Parity workflow").all()

    assert [type(item) for item in resources] == [ResourceSchema]
    assert [type(item) for item in templates] == [ResourceTemplateSchema]
    assert [type(item) for item in runs] == [ProcessRunSchema]
    assert [type(item) for item in process_templates] == [ProcessTemplateSchema]
    assert [item.name for item in resources] == ["plate-1"]
    assert [item.name for item in templates] == ["Parity plate"]
    assert [item.name for item in runs] == ["run-high"]
    assert [item.name for item in process_templates] == ["Parity workflow"]

    assert query.resources().filter(name="plate-1").count() == 1
    assert query.resources().filter(name="missing").first() is None


def test_query_relations_and_identity_are_local_remote_parity(read_client):
    query = read_client.query_maker()
    partial = query.resources().filter(name="plate-1").first()
    assert partial is not None
    assert partial.is_loaded("properties") is False

    direct_template = query.resource_templates().filter(name="Parity plate").first()
    loaded = query.resources().filter(name="plate-1").include_template().first()
    eager = query.resources(load="eager").filter(name="plate-1").first()
    run = query.process_runs().filter(name="run-high").include_resources().first()
    repeated = query.resources().filter(name="plate-1").first()

    assert loaded is partial
    assert loaded.template is direct_template
    assert run is not None
    assert run.assigned_resources["plate"].resource is loaded
    assert repeated is loaded

    assert eager is loaded
    assert eager.is_loaded("properties") is True


@pytest.mark.parametrize(
    "factory",
    ["process_runs", "process_templates", "resources", "resource_templates"],
)
@pytest.mark.parametrize("load", ["invalid", None, True, 1])
def test_query_rejects_invalid_load(factory, load, db_session):
    with pytest.raises(ValueError, match="load must be one of"):
        getattr(make_query(db_session), factory)(load=load)


@pytest.mark.parametrize(
    "factory",
    ["process_runs", "process_templates", "resources", "resource_templates"],
)
def test_query_include_rejects_eager_load(factory, db_session):
    with pytest.raises(ValueError, match="load='eager'"):
        getattr(make_query(db_session), factory)(load="eager").include("relation")


def test_run_assignment_auto_populates_bound_step_assignments(db_session):
    _, run = seed_process_run(
        db_session,
        name="auto-step-assignment",
        with_resource=True,
        bind_step_slot=True,
    )

    loaded_run = (
        make_query(db_session)
        .process_runs()
        .filter(id=run.id)
        .include_steps(include_parameters=False)
        .include_resources()
        .first()
    )

    assert loaded_run is not None
    step = loaded_run.steps["Step-auto-step-assignment"]
    assert step.resources["input_resource"].name.startswith(
        "Resource-auto-step-assignment"
    )


def test_process_template_includes(db_session):
    _, run = seed_process_run(db_session, name="pt-include", with_resource=True)

    tmpl = (
        make_query(db_session)
        .process_templates()
        .filter(id=run.template.id)
        .include_step_templates()
        .include_resource_slots()
        .first()
    )

    assert tmpl is not None
    assert "Step-pt-include" in tmpl.step_templates
    assert any(rs.name.startswith("slot-pt-include") for rs in tmpl.resource_slots)
    assert tmpl.is_loaded("step_templates") is True
    assert tmpl.is_loaded("resource_slots") is True


def test_process_template_query_marks_unrequested_relations_unloaded(db_session):
    _, run = seed_process_run(db_session, name="pt-flags", with_resource=True)

    tmpl = make_query(db_session).process_templates().filter(id=run.template.id).first()

    assert tmpl is not None
    assert tmpl.is_loaded("step_templates") is False
    assert tmpl.is_loaded("resource_slots") is False


def test_resource_template_includes(db_session):
    resource_type = ResourceType(name="rt-inc")
    parent = ResourceTemplate(name="rt-parent", version="1.0")
    parent.types.append(resource_type)

    child = ResourceTemplate(name="rt-child", version="1.0", parent=parent)
    ag = AttributeGroupTemplate(name="Props-inc", resource_template=parent)
    ag.attribute_templates.append(
        AttributeTemplate(name="length", value_type="int", default_value="5")
    )

    db_session.add_all([resource_type, parent, child, ag])
    db_session.commit()

    tmpl = (
        make_query(db_session)
        .resource_templates()
        .filter(id=parent.id)
        .include_children()
        .include_attribute_groups()
        .include_types()
        .first()
    )

    assert tmpl is not None
    assert "rt-child" in tmpl.children
    assert any(
        at.name == "length"
        for at in tmpl.attribute_group_templates[0].attribute_templates
    )
    assert any(t.name == "rt-inc" for t in tmpl.types)
    assert tmpl.is_loaded("children") is True
    assert tmpl.is_loaded("attribute_group_templates") is True
    assert tmpl.is_loaded("types") is True
    assert tmpl.is_loaded("parent") is False


def test_eager_template_query_marks_all_relations_loaded(db_session):
    _, run = seed_process_run(db_session, name="pt-eager", with_resource=True)
    process_template = (
        make_query(db_session)
        .process_templates(load="eager")
        .filter(id=run.template.id)
        .first()
    )
    assert process_template is not None
    assert process_template.is_loaded("step_templates") is True
    assert process_template.is_loaded("resource_slots") is True


def test_resource_property_filtering_and_parent_scope(db_session):
    container_type, _ = get_or_create(
        db_session, ResourceType, where={"name": "container"}
    )
    parent_tmpl = ResourceTemplate(name="Parent", version="1.0")
    parent_tmpl.types.append(container_type)
    child_tmpl = ResourceTemplate(name="Child", version="1.0", parent=parent_tmpl)

    metrics = AttributeGroupTemplate(name="metrics", resource_template=child_tmpl)
    metrics.attribute_templates.append(
        AttributeTemplate(name="height", value_type="int", default_value="0")
    )
    metrics.attribute_templates.append(
        AttributeTemplate(name="label", value_type="str", default_value="")
    )

    db_session.add_all([container_type, parent_tmpl, child_tmpl, metrics])
    db_session.commit()

    parent_res = Resource(name="parent-res", template=parent_tmpl)
    child_short = Resource(name="child-short", template=child_tmpl, parent=parent_res)
    child_tall = Resource(name="child-tall", template=child_tmpl, parent=parent_res)

    child_short.properties["metrics"].values["height"] = 5
    child_tall.properties["metrics"].values["height"] = 15
    child_tall.properties["metrics"].values["label"] = "tall"

    db_session.add_all([parent_res, child_short, child_tall])
    db_session.commit()

    q = make_query(db_session).resources()

    tall = q.filter_property("height", gt=10, group="metrics").all()
    assert {r.name for r in tall} == {"child-tall"}

    scoped = q.filter_property("height", gt=10).under_parent(parent_res).all()
    assert {r.name for r in scoped} == {"child-tall"}
    assert all(r.name != "parent-res" for r in scoped)


def test_process_run_parameter_filtering(db_session):
    with db_session.no_autoflush:
        tmpl = ProcessTemplate(name="PT-param", version="1.0")
        step_tmpl = StepTemplate(name="Collect", process_template=tmpl)
        params_grp = AttributeGroupTemplate(name="Exposure", step_template=step_tmpl)
        params_grp.attribute_templates.append(
            AttributeTemplate(name="dwell", value_type="int", default_value="5")
        )

        db_session.add_all([tmpl, step_tmpl, params_grp])
        db_session.commit()

        run_low = ProcessRun(
            name="run-low",
            description="low dwell",
            template=tmpl,
        )
        run_high = ProcessRun(
            name="run-high",
            description="high dwell",
            template=tmpl,
        )

        run_low.steps["Collect"].parameters["Exposure"].values["dwell"] = 4
        run_high.steps["Collect"].parameters["Exposure"].values["dwell"] = 12

        db_session.add_all([run_low, run_high])
        db_session.commit()

    q = make_query(db_session).process_runs()

    hits = q.filter_parameter("dwell", gt=10, group="Exposure", step="Collect").all()
    assert {r.name for r in hits} == {"run-high"}

    # Group and step are optional when unambiguous
    hits2 = q.filter_parameter("dwell", gt=10).all()
    assert {r.name for r in hits2} == {"run-high"}


def test_process_run_parameter_filtering_strings(db_session):
    """filter_parameter(eq=...) must work for string-typed parameters.

    Regression: string values are stored JSON-encoded in the value_json column
    (e.g., '"active"'), so the comparison must encode the RHS the same way.
    """
    with db_session.no_autoflush:
        tmpl = ProcessTemplate(name="PT-str", version="1.0")
        step_tmpl = StepTemplate(name="Collect", process_template=tmpl)
        params_grp = AttributeGroupTemplate(name="Status", step_template=step_tmpl)
        params_grp.attribute_templates.append(
            AttributeTemplate(name="state", value_type="str", default_value="pending")
        )

        db_session.add_all([tmpl, step_tmpl, params_grp])
        db_session.commit()

        run_active = ProcessRun(
            name="run-active",
            description="active run",
            template=tmpl,
        )
        run_done = ProcessRun(
            name="run-done",
            description="done run",
            template=tmpl,
        )

        run_active.steps["Collect"].parameters["Status"].values["state"] = "active"
        run_done.steps["Collect"].parameters["Status"].values["state"] = "done"

        db_session.add_all([run_active, run_done])
        db_session.commit()

    q = make_query(db_session).process_runs()

    # eq with string value
    hits = q.filter_parameter("state", eq="active", group="Status").all()
    assert {r.name for r in hits} == {"run-active"}

    # in_ with string values
    hits_in = q.filter_parameter("state", in_=["active", "done"], group="Status").all()
    assert {r.name for r in hits_in} == {"run-active", "run-done"}

    # eq with a value that matches no rows
    hits_none = q.filter_parameter("state", eq="missing", group="Status").all()
    assert hits_none == []


def test_resource_property_filtering_strings(db_session):
    """filter_property(eq=...) must work for string-typed properties."""
    container_type, _ = get_or_create(
        db_session, ResourceType, where={"name": "container-str"}
    )
    parent_tmpl = ResourceTemplate(name="Parent-str", version="1.0")
    parent_tmpl.types.append(container_type)
    child_tmpl = ResourceTemplate(name="Child-str", version="1.0", parent=parent_tmpl)

    info = AttributeGroupTemplate(name="info", resource_template=child_tmpl)
    info.attribute_templates.append(
        AttributeTemplate(name="status", value_type="str", default_value="unknown")
    )

    db_session.add_all([container_type, parent_tmpl, child_tmpl, info])
    db_session.commit()

    parent_res = Resource(name="parent-str", template=parent_tmpl)
    child_a = Resource(name="child-a", template=child_tmpl, parent=parent_res)
    child_b = Resource(name="child-b", template=child_tmpl, parent=parent_res)

    child_a.properties["info"].values["status"] = "available"
    child_b.properties["info"].values["status"] = "reserved"

    db_session.add_all([parent_res, child_a, child_b])
    db_session.commit()

    q = make_query(db_session).resources()

    hits = q.filter_property("status", eq="available", group="info").all()
    assert {r.name for r in hits} == {"child-a"}

    hits_in = q.filter_property(
        "status", in_=["available", "reserved"], group="info"
    ).all()
    assert {r.name for r in hits_in} == {"child-a", "child-b"}


def test_parameter_filtering_numeric_unchanged(db_session):
    """Ensure the coercion refactor doesn't break numeric/bool filtering."""
    with db_session.no_autoflush:
        tmpl = ProcessTemplate(name="PT-num", version="1.0")
        step_tmpl = StepTemplate(name="Measure", process_template=tmpl)
        params_grp = AttributeGroupTemplate(name="Readings", step_template=step_tmpl)
        params_grp.attribute_templates.append(
            AttributeTemplate(name="count", value_type="int", default_value="0")
        )
        params_grp.attribute_templates.append(
            AttributeTemplate(name="enabled", value_type="bool", default_value="true")
        )

        db_session.add_all([tmpl, step_tmpl, params_grp])
        db_session.commit()

        run_a = ProcessRun(
            name="run-num-a",
            description="a",
            template=tmpl,
        )
        run_b = ProcessRun(
            name="run-num-b",
            description="b",
            template=tmpl,
        )

        run_a.steps["Measure"].parameters["Readings"].values["count"] = 10
        run_a.steps["Measure"].parameters["Readings"].values["enabled"] = True
        run_b.steps["Measure"].parameters["Readings"].values["count"] = 50
        run_b.steps["Measure"].parameters["Readings"].values["enabled"] = False

        db_session.add_all([run_a, run_b])
        db_session.commit()

    q = make_query(db_session).process_runs()

    hits_eq = q.filter_parameter("count", eq=50, group="Readings").all()
    assert {r.name for r in hits_eq} == {"run-num-b"}

    hits_gt = q.filter_parameter("count", gt=20, group="Readings").all()
    assert {r.name for r in hits_gt} == {"run-num-b"}

    hits_bool = q.filter_parameter("enabled", eq=True, group="Readings").all()
    assert {r.name for r in hits_bool} == {"run-num-a"}


def _seed_resource_hierarchy(db_session):
    """Build a 3-level resource tree spanning two templates.

    root (tmpl_a)
      ├─ mid-1 (tmpl_b)  └─ leaf-1 (tmpl_b)
      └─ mid-2 (tmpl_a)
    """
    tmpl_a = ResourceTemplate(name="Box", version="1.0")
    tmpl_b = ResourceTemplate(name="Vial", version="1.0")
    db_session.add_all([tmpl_a, tmpl_b])
    db_session.commit()

    root = Resource(name="root", template=tmpl_a)
    mid_1 = Resource(name="mid-1", template=tmpl_b, parent=root)
    mid_2 = Resource(name="mid-2", template=tmpl_a, parent=root)
    leaf_1 = Resource(name="leaf-1", template=tmpl_b, parent=mid_1)
    db_session.add_all([root, mid_1, mid_2, leaf_1])
    db_session.commit()

    return root, tmpl_a, tmpl_b


def test_descendants_matches_manual_chain(db_session):
    """descendants(parent) returns the same rows as the README-recommended
    under_parent().include([...]) chain it wraps."""
    root, _, _ = _seed_resource_hierarchy(db_session)

    manual = (
        make_query(db_session)
        .resources()
        .under_parent(root)
        .include(["template", "properties"])
        .all()
    )
    helper = make_query(db_session).resources().descendants(root).all()

    assert {r.id for r in helper} == {r.id for r in manual}
    # All descendants, every level -- not just direct children.
    assert {r.name for r in helper} == {"mid-1", "mid-2", "leaf-1"}


def test_descendants_of_template_filters_by_template(db_session):
    """descendants(parent, of_template=...) restricts to one resource template."""
    root, _, tmpl_b = _seed_resource_hierarchy(db_session)

    rows = (
        make_query(db_session)
        .resources()
        .descendants(root, of_template=tmpl_b.id)
        .all()
    )

    assert {r.name for r in rows} == {"mid-1", "leaf-1"}


def test_descendants_hydrates_template_and_properties(db_session):
    """The wrapped include([...]) eagerly loads template + properties so the
    returned schemas are usable without further round-trips."""
    root, _, _ = _seed_resource_hierarchy(db_session)

    rows = make_query(db_session).resources().descendants(root).all()

    for r in rows:
        assert r.template is not None
        # properties is a loaded (possibly empty) mapping, not an unloaded marker
        assert r.properties is not None
