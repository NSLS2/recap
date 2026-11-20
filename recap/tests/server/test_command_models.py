import hashlib
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from recap.commands.idempotency import command_fingerprint
from recap.commands.models import (
    CopyProcessRun,
    CreateProcessRun,
    CreateProcessTemplate,
    CreateResource,
    UpdateProcessRun,
)
from recap.dsl.drafts import (
    ChildStepDraft,
    ProcessRunDraft,
    ProcessRunStepDraft,
    ProcessTemplateDraft,
    ResourceSlotDraft,
)
from recap.schemas.process import ProcessRunCopyChanges, ProcessRunCopyOptions
from recap.server.rest_models import UpdateProcessRunRequest
from recap.utils.general import Direction


@pytest.mark.parametrize("explicit", [False, True])
def test_slot_draft_omits_multiple_when_single(explicit):
    values = {"multiple": False} if explicit else {}
    single = ResourceSlotDraft(
        name="s", resource_type="sample", direction=Direction.input, **values
    )
    many = single.model_copy(update={"multiple": True})
    legacy_slot = {
        "name": "s",
        "resource_type": "sample",
        "direction": "input",
        "required": True,
        "create_resource_type": False,
    }
    assert single.model_dump(mode="json") == legacy_slot
    assert many.model_dump(mode="json") == {**legacy_slot, "multiple": True}
    assert (
        ResourceSlotDraft.model_validate_json(many.model_dump_json()).multiple is True
    )

    draft = ProcessTemplateDraft(name="Pool", version="1.0", resource_slots=[single])
    legacy_draft = {
        "id": None,
        "name": "Pool",
        "version": "1.0",
        "labels": [],
        "resource_slots": [legacy_slot],
        "steps": [],
    }
    assert draft.model_dump(mode="json") == legacy_draft
    assert json.loads(draft.model_dump_json()) == legacy_draft
    assert (
        ProcessTemplateDraft.model_validate(legacy_draft).resource_slots[0].multiple
        is False
    )
    command = CreateProcessTemplate(namespace_path="beamline/amx", draft=draft)
    legacy_body = {"namespace_path": "beamline/amx", "draft": legacy_draft}
    assert json.loads(command.model_dump_json()) == legacy_body
    payload = {
        "method": "POST",
        "route": "/process-templates/{namespace_path}",
        "namespace": "beamline/amx",
        "source_id": None,
        "body": legacy_body,
    }
    expected = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert (
        command_fingerprint(
            method="POST",
            route_template="/process-templates/{namespace_path}",
            namespace_path="beamline/amx",
            source_id=None,
            body=command,
        )
        == expected
    )
    many_draft = draft.model_copy(update={"resource_slots": (many,)})
    assert (
        ProcessTemplateDraft.model_validate_json(many_draft.model_dump_json())
        .resource_slots[0]
        .multiple
        is True
    )


def test_create_resource_forbids_server_fields():
    with pytest.raises(ValidationError, match="namespace_id"):
        CreateResource(
            namespace_path="beamline/endstation",
            name="robot",
            template_id=uuid4(),
            namespace_id=uuid4(),
        )


@pytest.mark.parametrize("field", ["id", "status", "revision"])
def test_create_resource_forbids_other_server_fields(field):
    values = {
        "namespace_path": "beamline/endstation",
        "name": "robot",
        "template_id": uuid4(),
        field: "server-controlled",
    }

    with pytest.raises(ValidationError, match=field):
        CreateResource(**values)


def test_create_resource_is_immutable():
    command = CreateResource(
        namespace_path="beamline/endstation",
        name="robot",
        template_id=uuid4(),
    )

    with pytest.raises(ValidationError, match="frozen"):
        command.name = "replacement"


def test_single_assignment_body_is_unchanged():
    tid, rid = uuid4(), uuid4()
    draft = ProcessRunDraft(
        name="r", description="", template_id=tid, assignments={"plate": rid}
    )
    assert draft.model_dump(mode="json")["assignments"] == {"plate": str(rid)}


def test_resource_ids_are_tuples_in_memory_and_bare_on_the_wire():
    tid, rid, a, b = uuid4(), uuid4(), uuid4(), uuid4()
    draft = ProcessRunDraft(
        name="r",
        description="",
        template_id=tid,
        assignments={"plate": rid, "samples": [a, b, str(a)]},
    )
    assert draft.assignments == {"plate": (rid,), "samples": (a, b)}
    assert draft.model_dump(mode="json")["assignments"] == {
        "plate": str(rid),
        "samples": [str(a), str(b)],
    }
    assert draft.model_dump()["assignments"] == {"plate": rid, "samples": [a, b]}
    assert ProcessRunDraft.model_validate(draft.model_dump()) == draft
    assert ProcessRunDraft.model_validate(draft.model_dump(mode="json")) == draft


def test_resource_ids_round_trip_across_command_boundaries():
    tid, rid, a, b = uuid4(), uuid4(), uuid4(), uuid4()
    values = {"plate": str(rid), "samples": (a, str(a), b)}
    child = ChildStepDraft(
        id=uuid4(), parent_id=uuid4(), template_id=tid, name="child", resources=values
    )
    step = ProcessRunStepDraft(resources=values)
    draft = ProcessRunDraft(
        name="r",
        description="",
        template_id=tid,
        assignments=values,
        steps={"Mix": step},
        child_steps=[child],
    )
    models = [
        CreateProcessRun(namespace_path="beamline/amx", draft=draft),
        UpdateProcessRun(
            process_run_id=uuid4(),
            expected_revision=1,
            assignments=values,
            child_steps=[child],
        ),
        UpdateProcessRunRequest(assignments=values, child_steps=[child]),
        CopyProcessRun(
            source_process_run_id=uuid4(),
            destination_namespace_path="beamline/amx",
            options=ProcessRunCopyOptions(
                changes=ProcessRunCopyChanges(assignments=values, child_steps=[child])
            ),
        ),
    ]
    for model in [draft, step, child, *models]:
        assert type(model).model_validate(model.model_dump()) == model
        assert type(model).model_validate(model.model_dump(mode="json")) == model
    for model in [draft, models[1], models[2], models[3].options.changes]:
        assert model.assignments == {"plate": (rid,), "samples": (a, b)}
        assert model.model_dump()["assignments"] == {"plate": rid, "samples": [a, b]}
    assert step.resources == child.resources == {"plate": (rid,), "samples": (a, b)}
    assert child.model_dump(mode="json")["resources"] == {
        "plate": str(rid),
        "samples": [str(a), str(b)],
    }


def test_resource_ids_legacy_adapter_normalizes_and_serializes():
    from recap.dsl.drafts import RESOURCE_IDS_BY_NAME

    a, b = uuid4(), uuid4()
    values = RESOURCE_IDS_BY_NAME.validate_python(
        {"single": str(a), "many": [str(a), b, a], "empty": []}
    )
    assert values == {"single": (a,), "many": (a, b), "empty": ()}
    assert RESOURCE_IDS_BY_NAME.dump_python(values) == {
        "single": a,
        "many": [a, b],
        "empty": [],
    }
    assert RESOURCE_IDS_BY_NAME.dump_python(values, mode="json") == {
        "single": str(a),
        "many": [str(a), str(b)],
        "empty": [],
    }


@pytest.mark.parametrize("value", ["invalid", [uuid4(), "invalid"], [None], 42])
def test_resource_ids_reject_invalid_ids(value):
    with pytest.raises(ValidationError):
        ProcessRunDraft(
            name="r",
            description="",
            template_id=uuid4(),
            assignments={"samples": value},
        )


def test_resource_ids_single_update_fingerprint_matches_legacy_payload():
    from recap.commands.service import _UpdateProcessRunFingerprint

    rid, run_id = uuid4(), uuid4()
    body = _UpdateProcessRunFingerprint(
        description=None,
        status=None,
        assignments={"plate": (rid,)},
        steps=None,
        expected_revision=1,
    )
    legacy_body = {
        "description": None,
        "status": None,
        "assignments": {"plate": str(rid)},
        "steps": None,
        "expected_revision": 1,
    }
    assert body.model_dump(mode="json") == legacy_body
    expected = hashlib.sha256(
        json.dumps(
            {
                "method": "PATCH",
                "route": "/api/v1/process-runs/{process_run_id}",
                "namespace": None,
                "source_id": str(run_id),
                "body": legacy_body,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    assert (
        command_fingerprint(
            method="PATCH",
            route_template="/api/v1/process-runs/{process_run_id}",
            namespace_path=None,
            source_id=run_id,
            body=body,
        )
        == expected
    )


def test_resource_ids_legacy_step_fingerprint_preserves_singleton_body():
    from recap.commands.service import _UpdateProcessRunFingerprint

    rid = uuid4()
    body = _UpdateProcessRunFingerprint(
        description=None,
        status=None,
        assignments=None,
        steps={"child": {"resources": {"inputs": (rid,)}, "parameters": {}}},
        expected_revision=1,
    )
    assert body.model_dump()["steps"]["child"]["resources"] == {"inputs": rid}
    assert body.model_dump(mode="json")["steps"]["child"]["resources"] == {
        "inputs": str(rid)
    }
