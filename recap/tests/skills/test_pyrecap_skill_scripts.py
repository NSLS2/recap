"""Scripts shipped with the pyrecap agent skill, run against a real database.

Agents run these scripts unattended, so a public API change that breaks them
must fail here instead of in someone's session.
"""

import hashlib
import importlib
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from shutil import copy2

import pytest

import recap
from recap import RecapClient
from recap.tests.helpers.skill_database import populate

SCRIPTS = Path(recap.__file__).resolve().parents[1] / "skills" / "pyrecap" / "scripts"

pytestmark = pytest.mark.skipif(
    not SCRIPTS.is_dir(), reason="skill scripts are not shipped in the wheel"
)


@pytest.fixture(scope="module")
def lab(blank_database_path, tmp_path_factory):
    path = tmp_path_factory.mktemp("pyrecap-skill") / "lab.db"
    copy2(blank_database_path, path)
    with RecapClient.from_sqlite(path) as client:
        ids = populate(client)
    return path, ids


@pytest.fixture
def lab_path(lab):
    return lab[0]


@pytest.fixture
def script(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))

    def load(name):
        return importlib.import_module(name)

    return load


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_open_readonly_refuses_a_missing_file_without_creating_it(script, tmp_path):
    missing = tmp_path / "typo.db"

    with pytest.raises(FileNotFoundError), script("recap_read").open_readonly(missing):
        pass

    assert not missing.exists()


def test_open_readonly_keeps_writes_away_from_the_database_file(script, lab_path):
    before = _sha256(lab_path)

    with script("recap_read").open_readonly(lab_path) as client:
        client.create_namespace("written-by-mistake")

    assert _sha256(lab_path) == before
    with script("recap_read").open_readonly(lab_path) as client:
        assert "written-by-mistake" not in client.list_namespaces()


def test_open_readonly_removes_its_scratch_copy(
    script, lab_path, tmp_path, monkeypatch
):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    with script("recap_read").open_readonly(lab_path):
        assert any(scratch.iterdir())

    assert not any(scratch.iterdir())


@pytest.fixture
def wal_database(lab_path, tmp_path):
    """A copy of the lab in write-ahead-log mode, as some applications leave it."""
    folder = tmp_path / "wal"
    folder.mkdir()
    path = folder / "lab.db"
    copy2(lab_path, path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    return path


def test_open_readonly_adds_no_files_beside_a_write_ahead_log_database(
    script, wal_database
):
    with script("recap_read").open_readonly(wal_database) as client:
        assert "lab" in client.list_namespaces()

    assert [entry.name for entry in wal_database.parent.iterdir()] == ["lab.db"]


def test_open_readonly_sees_changes_still_in_the_write_ahead_log(script, wal_database):
    with closing(sqlite3.connect(wal_database)) as holder:
        holder.execute("SELECT 1").fetchall()  # keeps the log from being merged
        with RecapClient.from_sqlite(wal_database) as writer:
            writer.create_namespace("still-in-the-log")
        assert Path(f"{wal_database}-wal").stat().st_size > 0

        with script("recap_read").open_readonly(wal_database) as client:
            assert "still-in-the-log" in client.list_namespaces()


def test_walk_namespaces_visits_every_namespace_from_the_root(script, lab_path):
    recap_read = script("recap_read")

    with recap_read.open_readonly(lab_path) as client:
        visited = [
            (path, scoped.namespace_path)
            for path, scoped in recap_read.walk_namespaces(client)
        ]

    paths = ["", "lab", "lab/oxides", "lab/oxides/campaign-1", "lab/oxides/campaign-2"]
    assert visited == [(path, path) for path in paths]


def test_own_counts_each_resource_in_exactly_one_namespace(script, lab_path):
    recap_read = script("recap_read")

    with recap_read.open_readonly(lab_path) as client:
        visible, stored = 0, 0
        for _path, scoped in recap_read.walk_namespaces(client):
            resources = scoped.query_maker().resources()
            visible += resources.count()
            stored += resources.where(recap_read.own(scoped)).count()

    # 5 precursors, 2 wafers of 4 dies, 6 films, 9 spectra and 5 finalized results.
    assert stored == 5 + 2 * 5 + 6 + 9 + 5
    assert visible > stored


def test_including_drafts_returns_unfinished_records_hidden_from_queries(
    script, lab_path
):
    recap_read = script("recap_read")

    with recap_read.open_readonly(lab_path) as client:
        runs = client.namespace("lab/oxides/campaign-2").query_maker().process_runs()
        finished = {run.name for run in runs.all()}
        everything = {
            run.name: run.status.name for run in recap_read.including_drafts(runs)
        }

    assert set(everything) - finished == {"fit film-06 (draft)"}
    assert everything["fit film-06 (draft)"] == "MUTABLE"


@pytest.fixture
def summary(script, lab_path):
    with script("recap_read").open_readonly(lab_path) as client:
        return script("describe").describe(client)


def _named(entries, name):
    return next(entry for entry in entries if entry["name"] == name)


def test_describe_reports_each_namespace_with_its_metadata_and_own_records(summary):
    namespaces = {entry["path"]: entry for entry in summary["namespaces"]}

    assert list(namespaces) == [
        "",
        "lab",
        "lab/oxides",
        "lab/oxides/campaign-1",
        "lab/oxides/campaign-2",
    ]
    assert namespaces["lab"]["metadata"]["owner"] == "synthetic-lab"
    assert namespaces["lab"]["resources"] == {"active": 4, "archived": 0, "draft": 0}
    assert namespaces["lab/oxides/campaign-1"]["runs"] == {
        "active": 13,
        "archived": 1,
        "draft": 0,
    }
    assert namespaces["lab/oxides/campaign-2"]["runs"] == {
        "active": 6,
        "archived": 0,
        "draft": 1,
    }


def test_describe_reports_declared_property_types_units_and_choices(summary):
    film = _named(summary["resource_templates"], "Film")
    precursor = _named(summary["resource_templates"], "Precursor")

    assert film["namespace"] == "lab"
    assert film["types"] == ["film"]
    assert film["properties"]["shape"] == [
        {"name": "thickness", "type": "float", "unit": "nm"},
        {"name": "roughness", "type": "float", "unit": "nm"},
    ]
    assert precursor["properties"]["chemistry"][2] == {
        "name": "supplier",
        "type": "enum",
        "choices": ["acme", "globex", "initech"],
    }


def test_describe_collapses_identical_child_templates(summary):
    wafer = _named(summary["resource_templates"], "Wafer")

    assert wafer["children"] == [
        {
            "names": ["A01", "A02", "B01", "B02"],
            "types": ["die"],
            "properties": {
                "state": [{"name": "cleaved", "type": "bool", "default": False}]
            },
        }
    ]


def test_describe_reports_slots_ordered_steps_parameters_and_roles(summary):
    deposition = _named(summary["process_templates"], "Deposition")

    assert deposition["labels"] == ["synthesis"]
    assert _named(deposition["slots"], "precursors") == {
        "name": "precursors",
        "direction": "input",
        "type": "precursor",
        "required": True,
        "multiple": True,
    }
    assert [step["name"] for step in deposition["steps"]] == ["Deposit", "Anneal"]
    anneal = deposition["steps"][1]
    assert anneal["roles"] == {"sample": "film"}
    assert anneal["parameters"]["conditions"] == [
        {"name": "temperature", "type": "float", "unit": "K"},
        {"name": "atmosphere", "type": "str", "default": "N2"},
    ]


def test_describe_leaves_out_the_managed_own_run_slot(summary):
    slots = _named(summary["process_templates"], "Analysis")["slots"]

    assert "this_run" not in [slot["name"] for slot in slots]
    assert "input_runs" in [slot["name"] for slot in slots]


def test_describe_counts_records_per_template_in_every_namespace(summary):
    film = _named(summary["resource_templates"], "Film")
    precursor = _named(summary["resource_templates"], "Precursor")
    analysis = _named(summary["process_templates"], "Analysis")

    assert film["records"] == {
        "active": 6,
        "archived": 0,
        "draft": 0,
        "by_namespace": {"lab/oxides/campaign-1": 4, "lab/oxides/campaign-2": 2},
    }
    assert precursor["records"]["by_namespace"] == {
        "lab": 4,
        "lab/oxides/campaign-1": 1,
    }
    assert analysis["records"] == {
        "active": 4,
        "archived": 1,
        "draft": 1,
        "by_namespace": {"lab/oxides/campaign-1": 4, "lab/oxides/campaign-2": 2},
    }


def test_describe_of_a_subtree_keeps_templates_defined_above_it(script, lab_path):
    with script("recap_read").open_readonly(lab_path) as client:
        summary = script("describe").describe(client, "lab/oxides/campaign-2")

    film = _named(summary["resource_templates"], "Film")
    assert [entry["path"] for entry in summary["namespaces"]] == [
        "lab/oxides/campaign-2"
    ]
    assert film["namespace"] == "lab"
    assert film["records"]["by_namespace"] == {"lab/oxides/campaign-2": 2}


def test_render_writes_one_line_per_group_with_types_units_and_choices(script, summary):
    text = script("describe").render(summary)

    assert "    shape: thickness float [nm], roughness float [nm]" in text
    assert "supplier enum {acme, globex, initech}" in text
    assert "      conditions: temperature float [K], atmosphere str" in text


def test_render_caps_a_long_namespace_list_and_says_how_to_narrow_it(script):
    counts = {"active": 1, "archived": 0, "draft": 0}
    summary = {
        "namespaces": [
            {"path": f"p{index}", "metadata": {}, "resources": counts, "runs": counts}
            for index in range(100)
        ],
        "resource_templates": [],
        "process_templates": [],
    }

    text = script("describe").render(summary, max_namespaces=10)

    assert text.splitlines()[0] == (
        "TOTAL 100 namespaces, 100 resources, 100 runs; none archived or unfinished"
    )
    assert "p9: 1 resource, 1 run" in text
    assert "p10:" not in text
    assert "90 more namespaces not shown; narrow with --namespace" in text


def test_render_shows_namespace_notes_and_hidden_records(script, summary):
    text = script("describe").render(summary)

    assert "about: Thin-film lab records." in text
    assert (
        "lab/oxides/campaign-1: 20 resources, 14 runs (13 active, 1 archived)" in text
    )
    assert (
        "lab/oxides/campaign-2: 12 resources (11 active, 1 draft), "
        "7 runs (6 active, 1 draft)"
    ) in text


def test_render_shows_slots_with_direction_and_cardinality(script, summary):
    text = script("describe").render(summary)

    assert "input  precursors: precursor, many" in text
    assert "output film: film" in text
    assert "input  input_runs: process_run, many, optional" in text
    assert "step Anneal (roles: sample=film)" in text


def test_main_prints_the_summary_as_text(script, lab_path, capsys):
    assert script("describe").main([str(lab_path)]) == 0

    assert "Film 1.0" in capsys.readouterr().out


def test_main_prints_the_summary_as_json_on_request(script, lab_path, capsys):
    import json

    assert script("describe").main([str(lab_path), "--json"]) == 0

    summary = json.loads(capsys.readouterr().out)
    assert set(summary) == {"namespaces", "resource_templates", "process_templates"}


def test_main_reports_a_missing_database_without_a_traceback(script, tmp_path, capsys):
    missing = tmp_path / "typo.db"

    assert script("describe").main([str(missing)]) == 2

    assert "No RECAP database file" in capsys.readouterr().err
    assert not missing.exists()


def test_describe_lists_only_templates_a_record_can_be_created_from(summary):
    names = [template["name"] for template in summary["resource_templates"]]

    assert names == ["Film", "FitResult", "Precursor", "Spectrum", "Wafer"]


def _walk(node):
    """Yield every node of a lineage tree, repeats included."""
    yield node
    for key in ("produced_by", "used_by", "copies", "input_runs", "used_by_runs"):
        for child in node.get(key, []):
            yield from _walk(child)
    for key in ("inputs", "outputs"):
        for children in node.get(key, {}).values():
            for child in children:
                yield from _walk(child)
    if node.get("copied_from"):
        yield from _walk(node["copied_from"])


def _names(tree, kind):
    return {node["name"] for node in _walk(tree) if node["kind"] == kind}


@pytest.fixture
def trace(script, lab):
    path, ids = lab

    def run(key, direction, **options):
        with script("recap_read").open_readonly(path) as client:
            return script("lineage").trace(client, ids[key], direction, **options)

    return run


FILM_03_RUNS = {
    "fit film-03",
    "measure film-03 #1",
    "measure film-03 #2",
    "measure film-03 #3",
    "deposit film-03",
}


def test_upstream_trace_reaches_every_producing_run_and_starting_material(trace):
    tree = trace("result:fit film-03 result", "up")

    origins = {
        node["name"]
        for node in _walk(tree)
        if node["kind"] == "resource"
        and not node.get("repeat")
        and not node["produced_by"]
    }
    assert _names(tree, "run") == FILM_03_RUNS
    assert origins == {"TiCl4", "H2O", "NH3", "wafer-A"}


def test_upstream_trace_expands_a_shared_ancestor_once(trace):
    tree = trace("result:fit film-03 result", "up")

    expanded = [
        node
        for node in _walk(tree)
        if node["name"] == "deposit film-03" and not node.get("repeat")
    ]
    assert len(expanded) == 1


def test_upstream_trace_can_start_from_a_run(trace):
    tree = trace("run:fit film-03", "up")

    assert tree["kind"] == "run"
    assert _names(tree, "run") == FILM_03_RUNS


def test_downstream_trace_reaches_consumers_and_their_outputs(trace):
    tree = trace("film:film-03", "down")

    assert _names(tree, "run") == FILM_03_RUNS - {"deposit film-03"}
    assert "fit film-03 result" in _names(tree, "resource")


def test_trace_follows_copies_in_both_directions(trace):
    up = trace("precursor:NH3 (re-assayed)", "up")
    down = trace("precursor:NH3", "down")

    assert up["copied_from"]["name"] == "NH3"
    assert [copy["name"] for copy in down["copies"]] == ["NH3 (re-assayed)"]


def test_trace_reports_archived_and_unfinished_runs_with_their_status(trace):
    superseded = trace("spectrum:film-04-spectrum-1", "down")
    draft = trace("spectrum:film-06-spectrum-1", "down")

    assert {run["name"]: run["status"] for run in superseded["used_by"]} == {
        "fit film-04": "ACTIVE",
        "fit film-04 (superseded)": "ARCHIVED",
    }
    assert {run["name"]: run["status"] for run in draft["used_by"]} == {
        "fit film-06 (draft)": "MUTABLE"
    }


def test_upstream_trace_narrows_an_input_to_the_part_a_child_step_selected(trace):
    tree = trace("film:film-01", "up")

    deposition = tree["produced_by"][0]
    die = deposition["inputs"]["wafer"][0]
    assert deposition["steps"] == [
        {
            "step": "Deposit/die A01",
            "roles": {"target": [{"name": "A01", "id": die["id"]}]},
            "parameters": {"conditions.temperature": 425.0},
        }
    ]
    assert [
        (node["name"], node["part_of"]) for node in deposition["inputs"]["wafer"]
    ] == [("A01", "wafer-A")]


def test_a_child_step_selecting_the_whole_slot_is_not_a_narrowing(trace):
    tree = trace("film:film-02", "up")

    deposition = tree["produced_by"][0]
    assert [list(step["roles"]) for step in deposition["steps"]] == [["target"]]
    assert {node["name"] for node in deposition["inputs"]["precursors"]} == {
        "TiCl4",
        "H2O",
    }


def test_a_child_step_reports_only_parameters_that_differ_from_its_parent(trace):
    tree = trace("film:film-02", "up")

    step = tree["produced_by"][0]["steps"][0]
    assert step["parameters"] == {"conditions.temperature": 425.0}


def test_downstream_trace_of_a_part_skips_runs_that_selected_another_part(trace):
    tree = trace("die:wafer-A/A01", "down")

    assert {run["name"]: run["via"]["part_of"] for run in tree["used_by"]} == {
        "deposit film-01": "wafer-A",
        "deposit film-03": "wafer-A",
        "deposit film-04": "wafer-A",
    }


def test_upstream_trace_lists_other_runs_that_took_the_same_input(trace):
    tree = trace("film:film-03", "up")

    wafer = tree["produced_by"][0]["inputs"]["wafer"][0]
    assert {run["name"] for run in wafer["other_uses"]} == {
        "deposit film-01",
        "deposit film-02",
        "deposit film-04",
    }


def test_trace_stops_at_the_requested_depth_and_says_so(trace):
    tree = trace("result:fit film-03 result", "up", max_depth=1)

    spectrum = tree["produced_by"][0]["inputs"]["spectra"][0]
    expanded = {
        node["name"]
        for node in _walk(tree)
        if node["kind"] == "run" and not node.get("truncated")
    }
    assert spectrum["truncated"] is True
    assert expanded == {"fit film-03"}


def test_trace_adds_recorded_step_parameters_on_request(trace):
    tree = trace("film:film-03", "up", parameters=True)

    assert tree["produced_by"][0]["parameters"] == {
        "Deposit.conditions.temperature": 450.0,
        "Deposit.conditions.duration": 600.0,
        "Deposit.conditions.pressure": 12.5,
        "Anneal.conditions.temperature": 600.0,
        "Anneal.conditions.atmosphere": "N2",
    }


def test_lineage_main_prints_an_indented_tree(script, lab, capsys):
    path, ids = lab

    code = script("lineage").main(
        [str(path), ids["film:film-03"], "--direction", "down"]
    )

    lines = capsys.readouterr().out.splitlines()
    assert code == 0
    assert lines[0].startswith('resource Film "film-03"')
    assert any(
        line.startswith('  used by run Measurement "measure film-03 #1"')
        for line in lines
    )


def test_lineage_main_reports_an_unknown_id_without_a_traceback(script, lab, capsys):
    path, _ids = lab
    unknown = "00000000-0000-0000-0000-000000000000"

    assert script("lineage").main([str(path), unknown]) == 2

    assert f"no resource or run with id {unknown}" in capsys.readouterr().err


def test_rendered_trace_expands_a_node_where_it_first_appears(script, lab):
    path, ids = lab
    lineage = script("lineage")

    with script("recap_read").open_readonly(path) as client:
        text = lineage.render(lineage.trace(client, ids["result:fit film-03 result"]))

    first_mention = {}
    for line in text.splitlines():
        for key in ("run:measure film-03 #1", "film:film-03"):
            if f"[{ids[key]}]" in line.split(": step")[0]:
                first_mention.setdefault(key, line)
    assert all("(shown above)" not in line for line in first_mention.values())


def test_scripts_read_a_server_the_same_way_as_a_file(script, rest_loopback_client):
    ids = populate(rest_loopback_client)

    summary = script("describe").describe(rest_loopback_client)
    tree = script("lineage").trace(rest_loopback_client, ids["film:film-03"], "down")

    analysis = _named(summary["process_templates"], "Analysis")
    assert analysis["records"]["draft"] == 1
    assert _named(summary["resource_templates"], "Film")["records"]["active"] == 6
    assert _names(tree, "run") == FILM_03_RUNS - {"deposit film-03"}


def test_trace_adds_recorded_resource_properties_on_request(trace):
    tree = trace("film:film-03", "up", properties=True)

    assert tree["properties"] == {
        "shape.thickness": 120.0,
        "shape.roughness": 2.1,
        "notes.colour": "violet",
    }


def test_lineage_main_prints_properties_and_parameters_when_asked(script, lab, capsys):
    path, ids = lab

    code = script("lineage").main(
        [str(path), ids["film:film-03"], "--props", "--params"]
    )

    text = capsys.readouterr().out
    assert code == 0
    assert "shape.thickness=120.0, shape.roughness=2.1" in text
    assert "parameters: Deposit.conditions.temperature=450.0" in text


def test_render_starts_with_totals_that_name_hidden_records(script, summary):
    first = script("describe").render(summary).splitlines()[0]

    assert first == (
        "TOTAL 5 namespaces, 36 resources (35 active, 1 draft), "
        "21 runs (19 active, 1 archived, 1 draft)"
    )
