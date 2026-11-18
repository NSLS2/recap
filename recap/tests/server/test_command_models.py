import hashlib
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from recap.commands.idempotency import command_fingerprint
from recap.commands.models import CreateProcessTemplate, CreateResource
from recap.dsl.drafts import ProcessTemplateDraft, ResourceSlotDraft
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
