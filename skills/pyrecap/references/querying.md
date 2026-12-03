# Querying a RECAP database

Recipes for reading records with the `recap` client. Every snippet assumes the
setup below and a `scoped` client for one namespace. Names such as `Film`,
`shape` and `thickness` are examples; take the real ones from `describe.py`.

```python
import sys
from uuid import UUID

sys.path.insert(0, "SKILL/scripts")          # this skill's scripts directory
from recap import Field
from recap_read import including_drafts, open_readonly, own, walk_namespaces

with open_readonly("experiment.db") as client:
    scoped = client.namespace("lab/oxides/campaign-1")
    query = scoped.query_maker(on_unloaded="raise")
```

## Contents

- [Namespaces](#namespaces)
- [Choosing records](#choosing-records)
- [Filtering on property and parameter values](#filtering-on-property-and-parameter-values)
- [Loading related data](#loading-related-data)
- [Reading a resource](#reading-a-resource)
- [Reading a process run](#reading-a-process-run)
- [Archived and unfinished records](#archived-and-unfinished-records)
- [Templates](#templates)
- [Large databases](#large-databases)

## Namespaces

```python
client.list_namespaces()                 # names of the direct children
scoped = client.namespace("lab/oxides")  # path is relative to the client it is called on
scoped.namespace_path                    # "lab/oxides"
scoped.namespace_context.metadata        # this namespace's own metadata

for path, scoped in walk_namespaces(client):   # this namespace and all below it
    ...
```

- `client.namespace("lab").namespace("lab/oxides")` looks for `lab/lab/oxides`.
  Build paths from the root client, or pass a relative path.
- A query sees its own namespace, plus the resources and templates of its
  ancestors. It never sees process runs of other namespaces, or anything below
  itself.
- `query.namespaces()` leaves out namespaces that were never finalized. Use
  `list_namespaces()` and `walk_namespaces()` to find them all.

## Choosing records

Queries are immutable: each call returns a new query. Finish with `.all()`,
`.first()` or `.count()`.

```python
query.resources()                       # also .process_runs(), .resource_templates(), .process_templates()
    .where(Field("template.name") == "Film")
    .where(Field("name").starts_with("film-0"))    # where() calls combine with AND
    .order_by(Field("create_date").desc())
    .limit(20).offset(0)
```

There is no OR. Use `Field(...).in_([...])`, or run two queries and merge by id.

| Field path | On | Notes |
| --- | --- | --- |
| `id`, `name`, `status`, `create_date`, `modified_date` | resources, runs, templates | `status` is `"ACTIVE"` or `"ARCHIVED"`; dates are `datetime` |
| `template.name`, `template.version` | resources, runs | the template a record was made from |
| `template.types.name` | resources | a type tag such as `"file"` or `"plate"` |
| `namespace_id`, `namespace.path` | resources, runs | `own(scoped)` is the first of these |
| `copied_from_id` | resources, runs | the record this one was copied from |
| `parent_id` | resources | `Field("parent_id") == None` keeps top-level resources |
| `description` | runs | free text |

These paths are for filters and ordering. On a loaded record read the fields
shown under "Reading a resource" and "Reading a process run": there is no
`resource.parent_id`, for example, only `resource.parent` on an eagerly loaded
resource.

Operators: `==`, `!=`, `<`, `<=`, `>`, `>=`, `.in_(list)`, `.not_in(list)`,
`.contains(text)`, `.starts_with(text)`, `.ends_with(text)`. An unknown field
raises `ValueError` and lists the valid relationships.

```python
query.resources().where(Field("id") == UUID("..."))                # one record by id
query.process_runs().filter(assignments__resource_id=resource.id)  # runs with this resource in a slot
query.process_runs().with_input_run(run.id)                        # runs that took this run as an input
query.resources().descendants(plate)                               # everything inside a resource
query.resources().under_parent(plate)                              # the same, without preloading
```

`filter(assignments__resource_id=...)` matches the run-level slot only. A run
given a whole plate does not match a query for one of its wells; use
`lineage.py`, which checks parents and child-step selections.

## Filtering on property and parameter values

```python
query.resources().filter_property(
    "thickness", group="shape", gt=100, value_type="float"
)
query.process_runs().filter_parameter(
    "exposure", group="optics", step="Acquire", gte=2, value_type="float"
)
```

- One comparator per call: `eq`, `gt`, `gte`, `lt`, `lte`, `between=(low, high)`
  or `in_=[...]`. Chain calls to combine conditions.
- **Always pass `value_type`**, copied from `describe.py`: `int`, `float`,
  `str`, `bool`, `datetime`, `enum` or `array`. Without it the type is guessed
  from the Python value, and only attributes of exactly that type are compared:
  `gt=100` never matches a `float`, `eq=1024.0` never matches an `int`, and a
  plain string never matches an `enum`.
- A wrong `name`, `group` or `step` matches nothing and raises nothing. If a
  filter returns no records, check it by loading a few records and reading the
  value in Python before reporting "none".
- `group` and `step` are optional, but several templates may reuse a property
  name. Add `.where(Field("template.name") == ...)` to pin the template.
- Units are not converted. Compare in the unit the template declares.

## Loading related data

A query returns records without their related data. With
`on_unloaded="raise"`, touching something that was not loaded raises
`UnloadedFieldError`; with the default it reads as empty.

| Want | Ask for |
| --- | --- |
| A resource's template | `.include("template")` or `.include_template()` |
| Its property values | `.include("properties")` |
| Its children | `.include("children")` |
| Its parent | `query.resources(load="eager")`; `include("parent")` is not supported |
| A run's template | `.include("template")` |
| Its steps and parameter values | `.include_steps(include_parameters=True)` |
| Its slot assignments and their resources | `.include_resources()` |
| Everything, including child steps | `query.process_runs(load="eager")` |

`load="eager"` on a container loads its whole subtree. On a large plate or a
long list, filter first and load the few records you need.

## Reading a resource

```python
film = query.resources().include(["template", "properties"]).filter(name="film-03").first()

film.id, film.name, film.status.name, film.create_date
film.template.name, film.template.version
film.copied_from_id                      # set when this record is a copy
film.namespace_id                        # compare with scoped.namespace_context.id
film.properties.shape.thickness.value    # 120.0
film.properties.shape.thickness.unit     # "nm"

for group, prop in film.properties.items():        # every value, without knowing the names
    for name in prop.values.keys():
        attribute = prop.values[name]
        print(group, name, attribute.value, attribute.unit)

film.properties["shape"]["thickness"].value        # brackets accept the declared names
film.properties["shape"].get("missing")            # None instead of an error
```

Dotted access needs the slug: a group declared as `Sample Temperature` is
`properties.sample_temperature`. An unset value is `None`, which is different
from zero.

## Reading a process run

```python
run = query.process_runs(load="eager").filter(name="deposit film-03").first()

run.template.name, run.status.name, run.description
for slot, assigned in run.assigned_resources.items():
    for item in assigned if isinstance(assigned, list) else [assigned]:
        print(slot, item.slot.direction.name, item.resource.name, item.resource.id)

for step_name, step in run.steps.items():          # in the template's order
    for group, parameters in step.parameters.items():
        for name in parameters.values.keys():
            value = parameters.values[name]
            print(step_name, group, name, value.value, value.unit)
    for child_name, child in step.children.items():   # runtime child steps
        print(child_name, child.resource_overrides)    # {role: id} chosen by this child
        print(child.resources)                         # {role: resource or list}

run.input_run_ids        # runs this run took as inputs
```

- A slot declared `many` gives a list of assignments; any other slot gives one.
  Handle both, as above.
- `this_run` is a managed output slot holding the run's own "run resource". It
  is not data; skip it. Run resources are hidden from resource queries unless
  you add `.include_run_resources()`.
- Child steps hold per-item detail (one transfer of a batch, one well of a
  plate). A child's `resource_overrides` may repeat the whole slot; that selects
  nothing narrower.
- `step.state` is often `PENDING` on finalized runs. It is not a success flag.

## Archived and unfinished records

```python
query.process_runs().count()                       # active only
query.process_runs().include_archived().count()    # active and archived
drafts = [r for r in including_drafts(query.process_runs()) if r.status.name == "MUTABLE"]
```

`MUTABLE` records were never finalized. `including_drafts` reaches them through
the query's backend because the query API has no switch for them; use it to
report that unfinished work exists, and say that it is unfinished.

## Templates

```python
query.resource_templates().include_attribute_groups().include_types().include_children().all()
query.process_templates().include_step_templates().include_resource_slots().all()
```

`describe.py --json` already holds all of this, including defaults.

## Large databases

- Push filters into the query instead of loading everything and filtering in
  Python.
- Count with `.count()`; page with `.order_by(...).limit(n).offset(k)`.
- Restrict the walk to a subtree: `walk_namespaces(client.namespace("amx/311999"))`.
- Print a few records first, then widen. Do not dump whole trees into the
  conversation.
