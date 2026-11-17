import json
import multiprocessing
import time

import pytest

from core.extensions.inputs import McpInputs, checked_form
from core.extensions.secrets import SecretConfigurationError, SecretVault
from core.extensions.service import ExtensionService
from core.extensions.bundles import BundleStore
from core.extensions.store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, ExtensionStore
from core.runtime_context import AuthScope

ALICE = AuthScope("issuer", "tenant", "alice")
FORM = {"type": "object", "properties": {"quantity": {"type": "integer", "minimum": 1, "maximum": 5}}, "required": ["quantity"]}


@pytest.fixture
def inputs(tmp_path):
    store = ExtensionStore(str(tmp_path / "facts.db"))
    vault = SecretVault(store, key=b"i" * 32)
    service = ExtensionService(store, BundleStore(tmp_path / "blobs"), vault)
    asset = service.save_mcp(ALICE, name="synthetic input", config={"url": "https://synthetic.example/mcp"})
    return McpInputs(store, vault), asset


def begin(inputs, **kwargs):
    service, asset = inputs
    return service.begin(ALICE, asset["id"], run_id="run-one", bot_id="public-bot", message="How many?", schema=FORM, **kwargs)


def _answer_process(path, input_id, start, result):
    service = McpInputs(ExtensionStore(path), SecretVault(ExtensionStore(path), key=b"i" * 32))
    start.wait(5)
    try:
        service.respond(ALICE, input_id, run_id="run-one", action="accept", content={"quantity": 2})
        result.put("accepted")
    except ExtensionConflict:
        result.put("conflict")


def test_two_real_workers_answer_once_and_only_invocation_owner_consumes(inputs):
    service, _asset = inputs
    record, owner = begin(inputs)
    context = multiprocessing.get_context("spawn")
    start, result = context.Event(), context.Queue()
    workers = [context.Process(target=_answer_process, args=(service.store.path, record["id"], start, result)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        start.set()
        assert sorted(result.get(timeout=15) for _ in workers) == ["accepted", "conflict"]
        for worker in workers:
            worker.join(10)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
            worker.join(5)
        result.close()
    with pytest.raises(ExtensionPermissionError):
        service.take(ALICE, record["id"], "another-owner")
    assert service.take(ALICE, record["id"], owner) == {"action": "accept", "content": {"quantity": 2}}
    assert service._job(ALICE, record["id"])["result"] is None
    with pytest.raises(ExtensionConflict):
        service.take(ALICE, record["id"], owner)


@pytest.mark.parametrize("scope", [AuthScope("other", "tenant", "alice"), AuthScope("issuer", "other", "alice"), AuthScope("issuer", "tenant", "bob")])
def test_public_bot_inputs_are_private_to_full_identity(inputs, scope):
    service, _asset = inputs
    record, _owner = begin(inputs)
    assert service.pending(scope, bot_id="public-bot") == []
    with pytest.raises(ExtensionNotFound):
        service.respond(scope, record["id"], run_id="run-one", action="accept", content={"quantity": 1})
    with pytest.raises(ExtensionNotFound):
        service.respond(ALICE, record["id"], run_id="another-run", action="cancel")
    assert "lease_id" not in record and "ciphertext" not in record


def test_response_values_are_encrypted_and_removed_on_cancel_delete_or_expiry(inputs):
    service, asset = inputs
    form = {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}
    record, owner = service.begin(ALICE, asset["id"], run_id="run-one", message="Note", schema=form)
    service.respond(ALICE, record["id"], run_id="run-one", action="accept", content={"note": "synthetic-only-hidden-answer"})
    with service.store.connection() as connection:
        raw = dict(connection.execute("SELECT * FROM extension_jobs WHERE id=?", (record["id"],)).fetchone())
    assert "synthetic-only-hidden-answer" not in json.dumps(raw)
    assert '"Note"' not in json.dumps(raw) and '"schema"' not in raw["payload_json"]
    service.store.cancel_job(ALICE, record["id"])
    assert service._job(ALICE, record["id"])["result"] is None
    with pytest.raises(ExtensionConflict):
        service.take(ALICE, record["id"], owner)
    record, owner = begin(inputs, ttl=0.01)
    time.sleep(0.02)
    assert service.pending(ALICE) == []
    with pytest.raises(ExtensionConflict):
        service.respond(ALICE, record["id"], run_id="run-one", action="accept", content={"quantity": 1})
    begin(inputs)
    assert service._job(ALICE, record["id"])["result"] is None
    assert service._job(ALICE, record["id"])["error_code"] == "expired"
    service.store.delete_asset(ALICE, asset["id"], expected_version=asset["version"])
    assert service.pending(ALICE) == []


@pytest.mark.parametrize("content", [None, [], {"quantity": True}, {"quantity": 0}, {"quantity": 6}, {"quantity": 1, "extra": "bad"}])
def test_form_contract_rejection_keeps_the_original_request_answerable(inputs, content):
    service, _asset = inputs
    record, owner = begin(inputs)
    with pytest.raises(ValueError):
        service.respond(ALICE, record["id"], run_id="run-one", action="accept", content=content)
    assert service.take(ALICE, record["id"], owner) is None
    service.respond(ALICE, record["id"], run_id="run-one", action="decline")
    assert service.take(ALICE, record["id"], owner) == {"action": "decline", "content": None}


def test_revocation_and_expired_owner_cannot_resume_input(inputs):
    service, asset = inputs
    record, owner = begin(inputs)
    service.respond(ALICE, record["id"], run_id="run-one", action="accept", content={"quantity": 1})
    service.store.save_asset(ALICE, kind="mcp", name=asset["name"], config=asset["config"], enabled=False,
                             asset_id=asset["id"], expected_version=asset["version"])
    with pytest.raises(ExtensionConflict):
        service.take(ALICE, record["id"], owner)
    assert service.pending(ALICE) == []
    service.close(ALICE, record["id"], owner, reason="revoked")
    assert service._job(ALICE, record["id"])["result"] is None


def test_input_reservation_capacity_and_missing_key_are_fail_closed(inputs):
    service, asset = inputs
    with pytest.raises(SecretConfigurationError):
        McpInputs(service.store, None).begin(ALICE, asset["id"], run_id="run", message="Test", schema=FORM)
    records = [begin(inputs) for _ in range(4)]
    with pytest.raises(ExtensionConflict):
        begin(inputs)
    assert len(service.pending(ALICE)) == 4
    for record, owner in records:
        service.close(ALICE, record["id"], owner)
    assert service.pending(ALICE) == []


@pytest.mark.parametrize("field", [
    {"type": "string", "pattern": "(a+)+$"},
    {"type": "object", "properties": {}},
    {"$ref": "https://synthetic.example/schema"},
    {"type": "string", "enum": ["same", "same"]},
    {"type": "string", "oneOf": [{"const": "a", "unexpected": True}]},
    {"type": "string", "format": "password"},
    {"type": "number", "maximum": 10 ** 1000},
    {"type": "array", "items": {"type": "object"}},
    {"type": "array", "items": {"type": "string", "enum": ["a"]}, "maxItems": True},
])
def test_unrenderable_or_unbounded_form_cannot_be_presented(field):
    with pytest.raises(ValueError):
        checked_form({"type": "object", "properties": {"value": field}})


@pytest.mark.parametrize("name", ["__proto__", "constructor", "password", "api_key", "accessToken", "private-key"])
def test_credential_and_prototype_form_fields_are_rejected(name):
    with pytest.raises(ValueError):
        checked_form({"type": "object", "properties": {name: {"type": "string"}}})


def test_declared_defaults_do_not_fill_a_missing_required_answer(inputs):
    service, asset = inputs
    record, owner = service.begin(ALICE, asset["id"], run_id="run", message="Choose",
                                  schema={"type": "object", "properties": {"confirm": {"type": "boolean", "default": True}}, "required": ["confirm"]})
    with pytest.raises(ValueError):
        service.respond(ALICE, record["id"], run_id="run", action="accept", content={})
    assert service.take(ALICE, record["id"], owner) is None


@pytest.mark.parametrize("format_name,value,valid", [
    ("date", "2024-02-29", True), ("date", "2025-02-29", False),
    ("date-time", "2026-11-13T01:02:03+08:00", True), ("date-time", "2026-11-13T01:02:03", False),
    ("email", "synthetic@example.test", True), ("email", "not-an-email", False),
    ("uri", "urn:synthetic:item", True), ("uri", "/relative-only", False),
])
def test_elicitation_formats_are_asserted_without_optional_validator_dependencies(inputs, format_name, value, valid):
    service, asset = inputs
    record, owner = service.begin(ALICE, asset["id"], run_id="formats", message="Format",
                                  schema={"type": "object", "properties": {"value": {"type": "string", "format": format_name}}, "required": ["value"]})
    if valid:
        service.respond(ALICE, record["id"], run_id="formats", action="accept", content={"value": value})
        assert service.take(ALICE, record["id"], owner)["content"] == {"value": value}
    else:
        with pytest.raises(ValueError):
            service.respond(ALICE, record["id"], run_id="formats", action="accept", content={"value": value})
        assert service.take(ALICE, record["id"], owner) is None


def test_encrypted_response_cannot_be_transplanted_to_another_input(inputs):
    service, _asset = inputs
    first, owner = begin(inputs)
    second, _other_owner = begin(inputs)
    for record in (first, second):
        service.respond(ALICE, record["id"], run_id="run-one", action="accept", content={"quantity": 1})
    with service.store.connection(write=True) as connection:
        connection.execute("UPDATE extension_jobs SET result_json=(SELECT result_json FROM extension_jobs WHERE id=?) WHERE id=?", (second["id"], first["id"]))
    with pytest.raises(SecretConfigurationError):
        service.take(ALICE, first["id"], owner)


def test_full_response_budget_fits_the_reserved_encrypted_envelope(inputs):
    from core.extensions.store import encode
    service, asset = inputs
    record, owner = service.begin(ALICE, asset["id"], run_id="boundary", message="Two texts",
                                  schema={"type": "object", "properties": {name: {"type": "string"} for name in ("a", "b")}})
    content = {"a": "a" * 4096, "b": "b" * (8192 - 4096 - len(encode({"a": "", "b": ""})))}
    assert len(encode(content).encode()) == 8192
    service.respond(ALICE, record["id"], run_id="boundary", action="accept", content=content)
    assert service.take(ALICE, record["id"], owner)["content"] == content


def test_bounded_maintenance_erases_expired_input_prompt_and_answer(inputs):
    from core.extensions.retention import collect_records
    service, _asset = inputs
    record, owner = begin(inputs)
    service.respond(ALICE, record["id"], run_id="run-one", action="accept", content={"quantity": 1})
    future = time.time() + 1000
    preview = collect_records(service.store, dry_run=True, limit=1, blob_cutoff=future, now=future)
    assert preview["expired_inputs"] == 1 and service._job(ALICE, record["id"])["result"] is not None
    assert collect_records(service.store, dry_run=False, limit=1, blob_cutoff=future, now=future) == preview
    job = service._job(ALICE, record["id"])
    assert job["state"] == "failed" and job["result"] is None and "prompt_sealed" not in job["payload"]
    with pytest.raises(ExtensionConflict):
        service.take(ALICE, record["id"], owner)
