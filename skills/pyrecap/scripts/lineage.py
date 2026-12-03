"""Trace provenance upstream or downstream from one resource or process run.

    python lineage.py DATABASE_OR_URL ID [--direction up|down] [--depth N]
                      [--params] [--props] [--json]

Upstream follows producing runs to their inputs; downstream follows consuming
runs to their outputs. Runs live in one namespace each, so every namespace
that could hold a matching run is searched. Archived and unfinished runs are
included and marked.
"""

import argparse
import json
import sys
from uuid import UUID

from recap_read import including_drafts, open_readonly, own, walk_namespaces

from recap import Field, RecapError

OWN_RUN_SLOT = "this_run"
MAX_STEPS = 5
MAX_OTHER_USES = 5


def _as_list(value):
    return value if isinstance(value, list) else [value]


def _recorded(groups, prefix=""):
    """``{group.name: value}`` for the property or parameter values that are set."""
    values = {}
    for group, attributes in groups.items():
        # Iterating the values model itself yields pairs, not names.
        for name in attributes.values.keys():  # noqa: SIM118
            value = attributes.values[name].value
            if value is not None and value != "":
                values[f"{prefix}{group}.{name}"] = value
    return values


def _step_parameters(step, prefix=""):
    return _recorded(step.parameters, prefix)


def _added_parameters(child, parent):
    """What a child step recorded beyond the values it shares with its parent."""
    inherited = _step_parameters(parent)
    return {
        name: value
        for name, value in _step_parameters(child).items()
        if inherited.get(name) != value
    }


class Lineage:
    def __init__(self, client, max_depth=12, parameters=False, properties=False):
        self.namespaces = list(walk_namespaces(client))
        self.paths = {
            scoped.namespace_context.id: path for path, scoped in self.namespaces
        }
        self.max_depth = max_depth
        self.parameters = parameters
        self.properties = properties
        self._resources = {}
        self._assigned = {}
        self._expanded = set()

    # Lookups ------------------------------------------------------------

    def _at_or_below(self, path):
        prefix = f"{path}/" if path else ""
        return [
            scoped
            for candidate, scoped in self.namespaces
            if candidate == path or candidate.startswith(prefix)
        ]

    def _find(self, scopes, build):
        for scoped in scopes:
            query = scoped.query_maker(on_unloaded="raise")
            found = including_drafts(build(query).where(own(scoped)))
            if found:
                return found[0]
        return None

    def resource(self, resource_id, namespace_id=None):
        if resource_id not in self._resources:
            scopes = [scoped for _path, scoped in self.namespaces]
            if namespace_id in self.paths:
                scopes = self._at_or_below(self.paths[namespace_id])[:1]
            self._resources[resource_id] = self._find(
                scopes,
                lambda query: (
                    query.resources(load="eager")
                    .include_run_resources()
                    .where(Field("id") == resource_id)
                ),
            )
        return self._resources[resource_id]

    def run(self, run_id):
        return self._find(
            [scoped for _path, scoped in self.namespaces],
            lambda query: (
                query.process_runs(load="eager").where(Field("id") == run_id)
            ),
        )

    def _ancestors(self, resource):
        chain = []
        while resource.parent is not None:
            resource = self.resource(resource.parent.id, resource.parent.namespace_id)
            chain.append(resource)
        return chain

    def _runs_assigned(self, resource):
        """Runs with this resource in a slot; they sit at or below its namespace."""
        if resource.id not in self._assigned:
            runs = []
            for scoped in self._at_or_below(self.paths[resource.namespace_id]):
                query = scoped.query_maker(on_unloaded="raise")
                runs += including_drafts(
                    query.process_runs(load="eager").filter(
                        assignments__resource_id=resource.id
                    )
                )
            self._assigned[resource.id] = runs
        return self._assigned[resource.id]

    def _selections(self, run):
        """Child steps that narrow a role to part of what the run was given.

        Returns ``[(label, parameters, {role: (slot name, [resources])})]``. A
        selection equal to the slot's whole assignment narrows nothing and is
        left out; a child step can carry one without having been given it.
        """
        whole = {
            slot_name: {a.resource.id for a in _as_list(assignments)}
            for slot_name, assignments in run.assigned_resources.items()
        }
        narrowed = []
        for step_name, step in run.steps.items():
            for child_name, child in step.children.items():
                roles = {}
                for role in child.resource_overrides:
                    slot_name = step.template.resource_slots[role].name
                    selection = _as_list(child.resources[role])
                    if {selected.id for selected in selection} != whole.get(slot_name):
                        roles[role] = (slot_name, selection)
                if roles:
                    added = _added_parameters(child, step)
                    narrowed.append((f"{step_name}/{child_name}", added, roles))
        return narrowed

    def _picked(self, selections, slot_name):
        """Resources that the given child steps chose for one slot, by id."""
        return {
            selected.id: selected
            for _label, _child, roles in selections
            for slot, selection in roles.values()
            if slot == slot_name
            for selected in selection
        }

    def _uses(self, resource, direction):
        """``(run, slot name, part_of)`` for runs using the resource or a whole
        ancestor of it; a run that narrowed the ancestor to another part is left out."""
        ancestors = self._ancestors(resource)
        lineage = {resource.id} | {ancestor.id for ancestor in ancestors}
        uses = []
        for holder in [resource, *ancestors]:
            part_of = None if holder.id == resource.id else holder.name
            for run in self._runs_assigned(holder):
                for slot_name, assignment in self._assignments(run, direction):
                    if assignment.resource.id != holder.id:
                        continue
                    picked = set(self._picked(self._selections(run), slot_name))
                    if part_of is None or not picked or picked & lineage:
                        uses.append((run, slot_name, part_of))
        return uses

    @staticmethod
    def _assignments(run, direction):
        """``(slot name, assignment)`` for a run's slots of one direction."""
        for slot_name, assignments in run.assigned_resources.items():
            for assignment in _as_list(assignments):
                if (
                    assignment.slot.direction.name == direction
                    and slot_name != OWN_RUN_SLOT
                ):
                    yield slot_name, assignment

    # Nodes --------------------------------------------------------------

    def _resource_node(self, resource):
        node = {
            "kind": "resource",
            "id": str(resource.id),
            "name": resource.name,
            "template": resource.template.name,
            "status": resource.status.name,
            "namespace": self.paths.get(resource.namespace_id),
            "part_of": resource.parent.name if resource.parent else None,
        }
        if self.properties:
            node["properties"] = _recorded(resource.properties)
        return node

    def _run_node(self, run, focus, slot_name=None, part_of=None):
        node = {
            "kind": "run",
            "id": str(run.id),
            "name": run.name,
            "template": run.template.name,
            "status": run.status.name,
            "namespace": self.paths.get(run.namespace_id),
            "via": {"slot": slot_name, "part_of": part_of},
        }
        relevant = self._relevant_steps(run, focus)
        node["steps"] = [
            {
                "step": label,
                "roles": {
                    role: [
                        {"name": selected.name, "id": str(selected.id)}
                        for selected in selection
                    ]
                    for role, (_slot, selection) in roles.items()
                },
                "parameters": parameters,
            }
            for label, parameters, roles in relevant[:MAX_STEPS]
        ]
        if len(relevant) > MAX_STEPS:
            node["more_steps"] = len(relevant) - MAX_STEPS
        if self.parameters:
            node["parameters"] = {}
            for name, step in run.steps.items():
                node["parameters"].update(_step_parameters(step, f"{name}."))
        return node

    def _relevant_steps(self, run, focus):
        """Child steps naming a focus resource, or all of them when none does."""
        every = self._selections(run)
        naming = [
            entry
            for entry in every
            if any(
                selected.id in focus
                for _slot, selection in entry[2].values()
                for selected in selection
            )
        ]
        return naming or every

    def _stop(self, node, key, depth):
        """Mark a node as already shown or too deep; return whether to stop."""
        if key in self._expanded:
            node["repeat"] = True
            return True
        if depth >= self.max_depth:
            node["truncated"] = True
            return True
        self._expanded.add(key)
        return False

    def _narrowed(self, run, slot_name, assigned, focus):
        """The parts of an assigned resource that the run's child steps picked."""
        relevant = self._relevant_steps(run, focus)
        if len(relevant) > MAX_STEPS:
            return [assigned]
        return list(self._picked(relevant, slot_name).values()) or [assigned]

    # Upstream -----------------------------------------------------------

    def up(self, resource, depth=0, came_from=None):
        node = self._resource_node(resource)
        if self._stop(node, ("up", resource.id), depth):
            return node
        node["produced_by"] = [
            self.run_up(run, {resource.id}, depth, slot, part_of)
            for run, slot, part_of in self._uses(resource, "output")
        ]
        node["copied_from"] = None
        if resource.copied_from_id is not None:
            source = self.resource(resource.copied_from_id)
            node["copied_from"] = self.up(source, depth) if source else None
        if not node["produced_by"]:
            others = [
                self._run_node(run, {resource.id}, slot, part_of)
                for run, slot, part_of in self._uses(resource, "input")
                if run.id != came_from
            ]
            node["other_uses"] = others[:MAX_OTHER_USES]
            if len(others) > MAX_OTHER_USES:
                node["more_other_uses"] = len(others) - MAX_OTHER_USES
        return node

    def run_up(self, run, focus=frozenset(), depth=0, slot=None, part_of=None):
        node = self._run_node(run, focus, slot, part_of)
        if self._stop(node, ("up", run.id), depth):
            return node
        node["inputs"], node["input_runs"] = {}, []
        producers = []
        for slot_name, assignment in self._assignments(run, "input"):
            assigned = assignment.resource
            if assigned.process_run_id is not None:
                producers.append((slot_name, assigned.process_run_id))
                continue
            for part in self._narrowed(run, slot_name, assigned, focus):
                full = self.resource(part.id, part.namespace_id)
                node["inputs"].setdefault(slot_name, []).append(
                    self.up(full, depth + 1, came_from=run.id)
                )
        # After the resources, so a run reached both ways is expanded under the
        # resource it produced and only referred to here.
        for slot_name, run_id in producers:
            producer = self.run(run_id)
            if producer is not None:
                node["input_runs"].append(
                    self.run_up(producer, depth=depth + 1, slot=slot_name)
                )
        return node

    # Downstream ---------------------------------------------------------

    def down(self, resource, depth=0):
        node = self._resource_node(resource)
        if self._stop(node, ("down", resource.id), depth):
            return node
        node["used_by"] = [
            self.run_down(run, {resource.id}, depth, slot, part_of)
            for run, slot, part_of in self._uses(resource, "input")
        ]
        node["copies"] = []
        for _path, scoped in self.namespaces:
            query = scoped.query_maker(on_unloaded="raise")
            copies = including_drafts(
                query.resources()
                .where(Field("copied_from_id") == resource.id)
                .where(own(scoped))
            )
            for copy in copies:
                full = self.resource(copy.id, copy.namespace_id)
                node["copies"].append(self.down(full, depth))
        return node

    def run_down(self, run, focus=frozenset(), depth=0, slot=None, part_of=None):
        node = self._run_node(run, focus, slot, part_of)
        if self._stop(node, ("down", run.id), depth):
            return node
        node["outputs"], node["used_by_runs"] = {}, []
        for slot_name, assignment in self._assignments(run, "output"):
            for part in self._narrowed(run, slot_name, assignment.resource, focus):
                full = self.resource(part.id, part.namespace_id)
                node["outputs"].setdefault(slot_name, []).append(
                    self.down(full, depth + 1)
                )
        for scoped in self._at_or_below(self.paths[run.namespace_id]):
            query = scoped.query_maker(on_unloaded="raise")
            consumers = including_drafts(
                query.process_runs(load="eager").with_input_run(run.id)
            )
            node["used_by_runs"] += [
                self.run_down(consumer, depth=depth + 1, slot="input_runs")
                for consumer in consumers
            ]
        return node


def trace(
    client, start_id, direction="up", max_depth=12, parameters=False, properties=False
):
    """Return the lineage tree of a resource or run id as nested dictionaries."""
    lineage = Lineage(client, max_depth, parameters, properties)
    start_id = UUID(str(start_id))
    resource = lineage.resource(start_id)
    if resource is not None and resource.process_run_id is None:
        return lineage.up(resource) if direction == "up" else lineage.down(resource)
    run = lineage.run(resource.process_run_id if resource else start_id)
    if run is None:
        raise LookupError(f"no resource or run with id {start_id}")
    return lineage.run_up(run) if direction == "up" else lineage.run_down(run)


def _label(node):
    status = "" if node["status"] == "ACTIVE" else f" {node['status']}"
    if node["status"] == "MUTABLE":
        status += " (unfinished)"
    text = f'{node["kind"]} {node["template"]} "{node["name"]}"{status} [{node["id"]}]'
    if node.get("part_of"):
        text += f" (part of {node['part_of']})"
    if node["kind"] == "resource" or node["via"]["slot"] is None:
        return f"{text} in {node['namespace'] or '(root)'}"
    via = node["via"]
    whole = f", as part of {via['part_of']}" if via["part_of"] else ""
    return f"{text} (slot {via['slot']}{whole}) in {node['namespace'] or '(root)'}"


def _values(mapping):
    return ", ".join(f"{key}={value}" for key, value in mapping.items())


BRANCHES = (
    ("produced_by", "produced by "),
    ("copied_from", "copied from "),
    ("other_uses", "also an input to "),
    ("inputs", "input {}: "),
    ("input_runs", "input run: "),
    ("used_by", "used by "),
    ("copies", "copied to "),
    ("outputs", "output {}: "),
    ("used_by_runs", "taken as an input run by "),
)


def _branches(node):
    """Yield ``(lead, child node)`` in display order."""
    for key, lead in BRANCHES:
        value = node.get(key) or []
        if isinstance(value, dict) and "kind" in value:
            value = [value]
        if isinstance(value, dict):
            for slot, children in value.items():
                yield from ((lead.format(slot), child) for child in children)
        else:
            yield from ((lead, child) for child in value)


def _notes(node):
    for step in node.get("steps", []):
        roles = "; ".join(
            f"{role}=" + ", ".join(f'"{s["name"]}" [{s["id"]}]' for s in selection)
            for role, selection in step["roles"].items()
        )
        detail = "; ".join(
            part for part in (roles, _values(step["parameters"])) if part
        )
        yield f"step {step['step']}: {detail}"
    if node.get("more_steps"):
        yield f"and {node['more_steps']} more child steps"
    if node.get("parameters"):
        yield f"parameters: {_values(node['parameters'])}"
    if node.get("properties"):
        yield f"properties: {_values(node['properties'])}"
    if node.get("more_other_uses"):
        yield f"and {node['more_other_uses']} more runs with this input, not listed"


def _lines(node, indent="", lead=""):
    note = " (shown above)" if node.get("repeat") else ""
    note += " (not followed: depth limit)" if node.get("truncated") else ""
    lines = [f"{indent}{lead}{_label(node)}{note}"]
    lines += [f"{indent}  {text}" for text in _notes(node)]
    for child_lead, child in _branches(node):
        lines += _lines(child, indent + "  ", child_lead)
    return lines


def render(tree):
    """Return the lineage tree as indented text."""
    return "\n".join(_lines(tree))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", help="SQLite file or server URL")
    parser.add_argument("id", help="UUID of a resource or process run")
    parser.add_argument("--direction", choices=["up", "down"], default="up")
    parser.add_argument("--depth", type=int, default=12, help="runs to follow")
    parser.add_argument("--params", action="store_true", help="show step parameters")
    parser.add_argument("--props", action="store_true", help="show resource properties")
    parser.add_argument("--json", action="store_true", help="print JSON")
    arguments = parser.parse_args(argv)
    try:
        with open_readonly(arguments.source) as client:
            tree = trace(
                client,
                arguments.id,
                arguments.direction,
                arguments.depth,
                arguments.params,
                arguments.props,
            )
    except (OSError, RuntimeError, LookupError, ValueError, RecapError) as error:
        print(f"lineage: {error}", file=sys.stderr)
        return 2
    print(json.dumps(tree, indent=1, default=str) if arguments.json else render(tree))
    return 0


if __name__ == "__main__":
    sys.exit(main())
