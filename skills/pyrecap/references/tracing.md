# Tracing provenance

How records link, what `lineage.py` follows, and how to read what it prints.

## How records link

| Link | Stored as | Meaning |
| --- | --- | --- |
| Run to resource | a slot assignment, with direction `input` or `output` | the run consumed or produced the resource |
| Run to run | the built-in `input_runs` slot | the run took another run as evidence or input |
| Resource to parent | `parent` and `children` | a well in a plate, a file in a group |
| Copy to source | `copied_from_id` | the record was copied, usually to edit a frozen one |
| Child step to part | `resource_overrides` on a runtime child step | within the run, this step acted on this part only |

"Where did X come from" is: the runs with X in an output slot, then their
inputs, repeated. "What used X" is the reverse. A run is stored in exactly one
namespace and may use resources of that namespace or its ancestors, so the runs
that touch X are in X's namespace or below it.

## Run the tracer

```bash
python SKILL/scripts/lineage.py DATABASE_OR_URL ID                    # upstream
python SKILL/scripts/lineage.py DATABASE_OR_URL ID --direction down   # downstream
```

`ID` is the UUID of a resource or a process run. Find it with a query
(`film.id`), or from an earlier trace. Options:

- `--params` adds every recorded step parameter of each run.
- `--props` adds every recorded property value of each resource.
- `--depth N` limits how many runs deep to go (default 12).
- `--json` prints the tree as data.

Values print without units; the units are the ones `describe.py` lists for the
template. Unset and empty values are left out.

From Python, `lineage.trace(client, id, "up", parameters=True, properties=True)`
returns the same tree as nested dictionaries.

## Read the output

```text
resource FitResult "fit film-03 result" [3cb2...] in lab/oxides/campaign-1
  produced by run Analysis "fit film-03" [c0ef...] (slot result) in lab/oxides/campaign-1
    input spectra: resource Spectrum "film-03-spectrum-1" [db34...] in lab/oxides/campaign-1
      produced by run Measurement "measure film-03 #1" [63dc...] (slot spectrum) in ...
        input film: resource Film "film-03" [e99e...] in lab/oxides/campaign-1
          produced by run Deposition "deposit film-03" [7e78...] (slot film) in ...
            input precursors: resource Precursor "NH3" [6f0f...] in lab
              also an input to run Deposition "deposit film-04" [5b00...] (slot precursors) in ...
    input run: run Measurement "measure film-03 #1" [63dc...] (slot input_runs) in ... (shown above)
```

| Line | Meaning |
| --- | --- |
| `produced by run ...` | a run with this resource in an output slot |
| `input SLOT: resource ...` | what that run consumed; the trace continues from it |
| `input run: run ...` | a run taken as an input through `input_runs` |
| `used by run ...` | downstream: a run with this resource in an input slot |
| `output SLOT: resource ...` | downstream: what that run produced |
| `taken as an input run by run ...` | downstream: a run that lists this run in `input_runs` |
| `copied from ...` / `copied to ...` | the copy link, followed in both directions |
| `(part of NAME)` | the resource is a child of NAME |
| `(slot S, as part of NAME)` | the run was given the whole NAME, which contains the resource |
| `step STEP/CHILD: role="name" [id]; group.name=value` | a child step that picked a part, with the parameter values it recorded beyond its parent step's |
| `also an input to run ...` | see "In-place changes" below |
| `ARCHIVED`, `MUTABLE (unfinished)` | the record's status, shown when it is not active |
| `(shown above)` | already expanded earlier in this output |
| `(not followed: depth limit)` | raise `--depth` to continue |

A resource with no `produced by` line is a starting point: nothing in this
database records how it was made.

## Parts and child steps

A run may be given a whole plate while one child step records that it acted on
one well. The tracer follows the well, not the plate:

- Upstream, an input narrowed by a child step is traced as the chosen part.
- A run that was given a parent of the resource is included, unless its child
  steps chose different parts of that parent.
- When more than five child steps apply, the input is traced as the whole
  resource; five steps are listed and the rest are counted.

Starting from a container does not visit runs that were given one of its
children directly. Start from the child for those.

## In-place changes

Some processes change a resource without producing a new one: a transfer has two
inputs, a source and a destination, and no output. Following outputs alone
misses them, so for every resource that nothing produced, the tracer lists up to
five other runs that took it as an input, as `also an input to run ...`, with
the child step that names it. These runs are listed, not followed.

- The step line shows the other resources that step touched, with ids. To keep
  going, run the tracer again from one of those ids.
- The database does not say which input was the source and which the
  destination. Role names such as `source` are free text chosen by whoever wrote
  the template: report them as recorded.
- Downstream, a run with no output slot ends the branch in the same way; its
  step line names what else it touched.

## What a trace does and does not show

- It reports recorded links. A link that was never captured is absent, and the
  trace cannot tell that from a link that does not exist. Say "no record of"
  and not "none".
- Archived and unfinished runs are included, so that a retired or abandoned
  analysis of the same input is not mistaken for missing work.
- Applications sometimes link records through their own property values (a
  shared key on two resources) instead of through slots. The tracer does not
  know about those. If the namespace metadata describes such a key, follow it
  with `filter_property`.
- It does not order runs in time. `create_date` is when a record was captured,
  which may be long after the work was done.

## By hand

When the tracer's shape does not fit the question, the same steps as queries
(see [querying.md](querying.md)), repeated in every namespace at or below the
resource's own:

```python
producers, consumers = [], []
for path, scoped in walk_namespaces(client.namespace(resource_namespace_path)):
    query = scoped.query_maker(on_unloaded="raise")
    runs = query.process_runs(load="eager").include_archived().filter(
        assignments__resource_id=resource.id
    )
    for run in runs.all():
        for slot, assigned in run.assigned_resources.items():
            for item in assigned if isinstance(assigned, list) else [assigned]:
                if item.resource.id == resource.id and slot != "this_run":
                    target = producers if item.slot.direction.name == "output" else consumers
                    target.append((run, slot))
```

Repeat the query with the id of each parent to catch runs that were given the
container.
