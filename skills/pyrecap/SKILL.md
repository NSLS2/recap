---
name: pyrecap
description: >
  Read and query RECAP (pyrecap) experiment-provenance databases. Use when asked
  what a RECAP database or server holds, to find resources or process runs by
  property or parameter values, to see which runs used a sample, file or other
  resource, or to trace a result back to where it came from or forward to what
  was derived from it, even if the user only says "the recap db" or "the
  provenance database". Reading only: not for creating or changing records or
  templates.
license: BSD-3-Clause
compatibility: Requires Python >=3.10 and a pyrecap release later than 0.0.1b1.
---

# Reading a RECAP database

RECAP stores **resources** (samples, plates, files, results) and **process
runs** (one execution of a process, with resources in named input and output
slots and parameter values on its steps), organised in a tree of
**namespaces**. Every database defines its own templates, so learn what this one
holds from the database itself, never from another project's schema.

This skill only reads. Do not call builders, `create_*`, `copy_*`,
`load_templates` or `update_namespace`.

## Start every task this way

Use a Python where `import recap` works (the user's project environment, or
`pip install pyrecap`). `SKILL` below is this skill's directory. If its
`scripts/` folder is missing because only this file was fetched, download
`recap_read.py`, `describe.py` and `lineage.py` from
<https://nsls2.github.io/recap/.well-known/agent-skills/pyrecap/scripts/>.

1. Describe the database before writing any code of your own:

   ```bash
   python SKILL/scripts/describe.py DATABASE_OR_URL
   ```

   It prints totals, the namespace tree with each namespace's metadata, every
   resource and process template with its declared property and parameter
   types, and record counts with archived and unfinished ones called out. Read
   the namespace metadata first: it is where a database carries its own notes
   on what the records mean. `--namespace PATH` limits it to a subtree. `--json`
   holds the same facts plus defaults, for a script to parse; it is long, so do
   not print it to read.
2. For "where did this come from" or "what used this", run the tracer on the
   id of a resource or run (see [references/tracing.md](references/tracing.md)):

   ```bash
   python SKILL/scripts/lineage.py DATABASE_OR_URL ID [--direction down] [--params] [--props]
   ```

   `--params` adds each run's recorded step parameters and `--props` each
   resource's property values, which usually answers the question without more
   code.

3. For what the two scripts do not print, write a short script on
   `recap_read` (see [references/querying.md](references/querying.md)). The
   scripts are tested against the client, so do not re-read the same records
   with your own code to check them:

   ```python
   import sys
   sys.path.insert(0, "SKILL/scripts")
   from recap import Field
   from recap_read import open_readonly, own, walk_namespaces

   with open_readonly("experiment.db") as client:      # or "https://server"
       for path, scoped in walk_namespaces(client):
           query = scoped.query_maker(on_unloaded="raise")
           films = (
               query.resources()
               .where(own(scoped))
               .where(Field("template.name") == "Film")
               .filter_property("thickness", group="shape", gt=100, value_type="float")
               .include("properties")
               .all()
           )
           for film in films:
               thickness = film.properties.shape.thickness
               print(path, film.name, thickness.value, thickness.unit)
   ```

## Rules that keep answers correct

Each of these fails silently, with an empty or partial result and no error.

| Rule | Why |
| --- | --- |
| Open with `open_readonly`, never `RecapClient.from_sqlite` on the user's file | `from_sqlite` migrates the file it opens and creates one if the path is wrong. `open_readonly` reads a snapshot. A server URL needs the key in `RECAP_API_KEY`. |
| Query every namespace | A query sees one namespace. Resources and templates of its ancestors are visible too; process runs are not; nothing below it is. The root usually looks empty. Loop with `walk_namespaces`. |
| Add `.where(own(scoped))` when totalling | Otherwise a resource is counted again in every namespace below its own. |
| Use `query_maker(on_unloaded="raise")` | Related data is not loaded unless asked for. By default an unloaded `properties`, `children` or `steps` reads as empty. Ask with `.include(...)` or `load="eager"`. |
| Pass `value_type=` to `filter_property` and `filter_parameter` | The filter only matches attributes of exactly that type, and guesses the type from your Python value. `gt=100` on a `float` property, or a string on an `enum`, matches nothing. Use the type `describe.py` printed. A misspelt name or group also matches nothing. |
| Pass ids as `uuid.UUID` | A string id fails on a SQLite database. |
| Read values with `.value` | `resource.properties.<group>.<name>` is a wrapper holding `.value` and `.unit`; it prints like the value but does not compare equal to it. |
| Say what is hidden | Queries return active records. `include_archived()` adds retired ones. Unfinished (`MUTABLE`) records need `including_drafts(query)` from `recap_read`. |

## Reporting

- Give units with values, and names with ids when the user may follow up.
- Say which namespaces were searched, and mention archived or unfinished
  records that bear on the answer.
- Report what is recorded. Property names and enum values mean what the
  database's own notes say; where there are none, quote the name and do not
  guess its meaning.
- A run records what was captured about a process, and its steps often stay
  `PENDING`. Do not present a recorded run as proof that the work succeeded.

## If this skill is wrong

RECAP is beta and its API changes. If a script here fails against the installed
version, or a rule above no longer holds, tell the user what failed and suggest
an issue or pull request at <https://github.com/NSLS2/recap>; the scripts are
tested in that repository under `recap/tests/skills/`.
