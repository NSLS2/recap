"""Summarise what a RECAP database holds: namespaces, templates and counts.

    python describe.py DATABASE_OR_URL [--namespace PATH] [--json]

DATABASE_OR_URL is a SQLite file (read through a scratch snapshot) or a server
URL (key in RECAP_API_KEY).
"""

import argparse
import json
import sys
from collections import Counter

from recap_read import including_drafts, open_readonly, own, walk_namespaces

from recap import RecapError

STATUSES = {"ACTIVE": "active", "ARCHIVED": "archived", "MUTABLE": "draft"}
OWN_RUN_SLOT = "this_run"


def _attribute(template):
    attribute = {"name": template.name, "type": template.value_type}
    if template.unit:
        attribute["unit"] = template.unit
    if template.default_value is not None:
        attribute["default"] = template.default_value
    attribute.update(template.metadata or {})
    return attribute


def _groups(group_templates):
    return {
        group.name: [_attribute(a) for a in group.attribute_templates]
        for group in group_templates
    }


def _children(template):
    """Group child templates that share one definition, as a plate's wells do."""
    grouped = {}
    for name, child in template.children.items():
        shape = {
            "types": sorted(t.name for t in child.types),
            "properties": _groups(child.attribute_group_templates),
        }
        if child.children:
            shape["children"] = _children(child)
        key = json.dumps(shape, sort_keys=True, default=str)
        grouped.setdefault(key, {"names": [], **shape})["names"].append(name)
    for group in grouped.values():
        group["names"].sort()
    return sorted(grouped.values(), key=lambda group: group["names"])


def _records():
    return {"active": 0, "archived": 0, "draft": 0, "by_namespace": {}}


def _resource_template(template, path):
    return {
        "name": template.name,
        "version": template.version,
        "namespace": path,
        "status": template.status.name,
        "types": sorted(t.name for t in template.types),
        "labels": list(template.labels),
        "properties": _groups(template.attribute_group_templates),
        "children": _children(template),
        "records": _records(),
    }


def _process_template(template, path):
    return {
        "name": template.name,
        "version": template.version,
        "namespace": path,
        "status": template.status.name,
        "labels": list(template.labels),
        "slots": [
            {
                "name": slot.name,
                "direction": slot.direction.name,
                "type": slot.resource_type.name,
                "required": slot.required,
                "multiple": slot.multiple,
            }
            for slot in template.resource_slots
            if slot.name != OWN_RUN_SLOT
        ],
        "steps": [
            {
                "name": name,
                "parameters": _groups(step.attribute_group_templates),
                "roles": {
                    role: slot.name
                    for role, slot in sorted(step.resource_slots.items())
                },
            }
            for name, step in template.step_templates.items()
        ],
        "records": _records(),
    }


def _tally(records, path, templates):
    """Count records by status, and per template where the template is known."""
    statuses = Counter({"active": 0, "archived": 0, "draft": 0})
    for record in records:
        status = STATUSES[record.status.name]
        statuses[status] += 1
        template = templates.get(record.template.id)
        if template is not None:
            counts = template["records"]
            counts[status] += 1
            counts["by_namespace"][path] = counts["by_namespace"].get(path, 0) + 1
    return dict(statuses)


def _ancestors(namespace):
    parts = [part for part in namespace.split("/") if part]
    return ["/".join(parts[:depth]) for depth in range(len(parts))]


def describe(client, namespace=""):
    """Return namespaces, templates and record counts at and below ``namespace``.

    ``client`` is scoped to the root. Templates defined above ``namespace`` are
    included, because records below it are created from them.
    """
    namespaces, resource_templates, process_templates = [], {}, {}

    def templates(scoped, path):
        query = scoped.query_maker(on_unloaded="raise")
        mine = own(scoped)
        found = query.resource_templates(load="eager").include_archived().where(mine)
        for template in found.all():
            resource_templates[template.id] = _resource_template(template, path)
        found = query.process_templates(load="eager").include_archived().where(mine)
        for template in found.all():
            process_templates[template.id] = _process_template(template, path)

    for path in _ancestors(namespace):
        templates(client.namespace(path) if path else client, path)
    start = client.namespace(namespace) if namespace else client
    for path, scoped in walk_namespaces(start):
        templates(scoped, path)
        query = scoped.query_maker(on_unloaded="raise")
        mine = own(scoped)
        resources = including_drafts(query.resources().include("template").where(mine))
        runs = including_drafts(query.process_runs().include("template").where(mine))
        namespaces.append(
            {
                "path": path,
                "metadata": dict(scoped.namespace_context.metadata),
                "resources": _tally(resources, path, resource_templates),
                "runs": _tally(runs, path, process_templates),
            }
        )

    def by_name(found):
        return sorted(found.values(), key=lambda t: (t["name"], t["version"]))

    return {
        "namespaces": namespaces,
        "resource_templates": by_name(resource_templates),
        "process_templates": by_name(process_templates),
    }


def _count(counts, noun):
    total = counts["active"] + counts["archived"] + counts["draft"]
    plural = noun if total == 1 else f"{noun}s"
    if total == counts["active"]:
        return f"{total} {plural}"
    split = [
        f"{counts[key]} {key}" for key in ("active", "archived", "draft") if counts[key]
    ]
    return f"{total} {plural} ({', '.join(split)})"


def _totals(namespaces):
    def total(kind):
        return {
            status: sum(namespace[kind][status] for namespace in namespaces)
            for status in ("active", "archived", "draft")
        }

    resources, runs = total("resources"), total("runs")
    line = f"TOTAL {len(namespaces)} namespaces, "
    line += f"{_count(resources, 'resource')}, {_count(runs, 'run')}"
    hidden = sum(
        counts[key] for counts in (resources, runs) for key in ("archived", "draft")
    )
    return line if hidden else f"{line}; none archived or unfinished"


def _attribute_text(attribute):
    extra = {key: value for key, value in attribute.items() if key != "default"}
    text = f"{extra.pop('name')} {extra.pop('type')}"
    if "unit" in extra:
        text += f" [{extra.pop('unit')}]"
    if "choices" in extra:
        text += " {" + ", ".join(map(str, extra.pop("choices"))) + "}"
    return text + "".join(f" {key}={value}" for key, value in sorted(extra.items()))


def _group_lines(groups, indent):
    return [
        f"{indent}{group}: " + ", ".join(_attribute_text(a) for a in attributes)
        for group, attributes in groups.items()
    ]


def _names(names):
    return ", ".join(names) if len(names) <= 6 else f"{names[0]} ... {names[-1]}"


def _child_lines(children, indent):
    lines = []
    for child in children:
        lines.append(
            f"{indent}children {_names(child['names'])} "
            f"({len(child['names'])}; types: {', '.join(child['types'])})"
        )
        lines += _group_lines(child["properties"], indent + "  ")
        lines += _child_lines(child.get("children", []), indent + "  ")
    return lines


def _heading(template, noun, detail):
    records = template["records"]
    largest = sorted(records["by_namespace"].items(), key=lambda item: -item[1])
    where = [f"{path or '(root)'} {count}" for path, count in largest[:4]]
    if len(largest) > 4:
        where.append(f"and {len(largest) - 4} more namespaces")
    status = "" if template["status"] == "ACTIVE" else f" {template['status']}"
    line = f"  {template['name']} {template['version']}{status}"
    line += f" [defined in {template['namespace'] or '(root)'}"
    line += f"; {detail}]" if detail else "]"
    return f"{line} {_count(records, noun)}" + (
        f": {', '.join(where)}" if where else ""
    )


def _slot_line(slot):
    flags = ["many"] if slot["multiple"] else []
    flags += [] if slot["required"] else ["optional"]
    return f"    {slot['direction']:<6} {slot['name']}: " + ", ".join(
        [slot["type"], *flags]
    )


def render(summary, max_namespaces=60):
    """Return the summary as compact text; defaults are only in the JSON form."""
    lines = [_totals(summary["namespaces"]), ""]
    lines.append(
        "NAMESPACES (records stored in each; resource counts include children)"
    )
    for namespace in summary["namespaces"][:max_namespaces]:
        path = namespace["path"]
        indent = "  " * (path.count("/") + (2 if path else 1))
        counts = ", ".join(
            [
                _count(namespace["resources"], "resource"),
                _count(namespace["runs"], "run"),
            ]
        )
        lines.append(f"{indent}{path or '(root)'}: {counts}")
        lines += [
            f"{indent}  {key}: {value}" for key, value in namespace["metadata"].items()
        ]
    hidden = len(summary["namespaces"]) - max_namespaces
    if hidden > 0:
        lines.append(f"  {hidden} more namespaces not shown; narrow with --namespace")

    lines += ["", "RESOURCE TEMPLATES (group: property type [unit] {choices})"]
    for template in summary["resource_templates"]:
        detail = "types: " + ", ".join(template["types"])
        if template["labels"]:
            detail += "; labels: " + ", ".join(template["labels"])
        lines.append(_heading(template, "record", detail))
        lines += _group_lines(template["properties"], "    ")
        lines += _child_lines(template["children"], "    ")

    lines += [
        "",
        "PROCESS TEMPLATES (slots, then steps with group: parameter type [unit])",
    ]
    for template in summary["process_templates"]:
        detail = (
            "labels: " + ", ".join(template["labels"]) if template["labels"] else ""
        )
        lines.append(_heading(template, "run", detail))
        built_in = [slot for slot in template["slots"] if slot["name"] == "input_runs"]
        declared = [slot for slot in template["slots"] if slot not in built_in]
        lines += [_slot_line(slot) for slot in declared + built_in]
        for step in template["steps"]:
            roles = ", ".join(f"{role}={slot}" for role, slot in step["roles"].items())
            lines.append(
                f"    step {step['name']}" + (f" (roles: {roles})" if roles else "")
            )
            lines += _group_lines(step["parameters"], "      ")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", help="SQLite file or server URL")
    parser.add_argument("--namespace", default="", help="describe this subtree only")
    parser.add_argument("--json", action="store_true", help="print JSON")
    arguments = parser.parse_args(argv)
    try:
        with open_readonly(arguments.source) as client:
            summary = describe(client, arguments.namespace.strip("/"))
    except (OSError, RuntimeError, RecapError) as error:
        print(f"describe: {error}", file=sys.stderr)
        return 2
    print(
        json.dumps(summary, indent=1, default=str)
        if arguments.json
        else render(summary)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
