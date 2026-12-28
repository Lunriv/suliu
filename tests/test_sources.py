from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from suliu.context import RequestContext
from suliu.database import Database
from suliu.governance.records import Denied
from suliu.ingestion import get_submission
from suliu.migrate import upgrade
from suliu.model.validation import scalar_value
from suliu.sources import Sources, SourceTarget
from suliu.storage import ReadError

from .permissions import grant, identify
from .test_postgres import db_settings, running_server
from .test_registry import (
    FLAT,
    FLAT_ROW,
    NESTED,
    A,
    B,
    allow_registration,
    allow_revision,
    contract,
    draft,
    issue,
    model_app,
    post,
)


@pytest.fixture
def config(settings, postgres):
    upgrade(postgres)
    return db_settings(
        settings, postgres, max_request_bytes=12000, max_response_bytes=8192
    )


@pytest.fixture
def client(config):
    with TestClient(model_app(config)) as result:
        yield result


def signed(client, descriptor, domain=A, prior=None):
    def create(body, previous):
        if previous:
            path = f"definitions/{previous['definition']}/revisions"
        else:
            path = "definitions"
        result = post(client, path, body, domain, status=201)
        allow_revision(client, result, domain)
        issue(client, result, domain, previous["revision"] if previous else None)
        return result

    if not prior:
        allow_registration(client, domain)
    old_model, old_contract = prior or (None, None)
    model = create(draft(descriptor, old_model and old_model["revision"]), old_model)
    agreement = create(
        contract(model["revision"], old_contract and old_contract["revision"]),
        old_contract,
    )
    return model, agreement


def register(client, agreement, domain=A, key="input", trusted=True, status=201):
    return post(
        client,
        "sources",
        {
            "sourceKey": key,
            "protocol": "json",
            "trustedKeys": trusted,
            "expectedRevision": None,
            "contractRevision": agreement["revision"],
        },
        domain,
        status=status,
    )


def allow_submit(client, binding, domain=A, token="owner"):
    grant(
        client,
        "source",
        binding["source"],
        {"actions": ["submit"]},
        domain,
        token=token,
        purpose="send",
        binding=binding["bindingRevision"],
    )


def allow_batch(
    client, item, domain=A, paths=(), *, token="owner", purpose="use", **scope
):
    grant(
        client,
        "submission",
        item["submission"],
        {
            "actions": ["receipt"],
            "describe": paths,
            "read": paths,
            "project": paths,
            **scope,
        },
        domain,
        token=token,
        purpose=purpose,
    )


def submit(
    client, binding, members, domain=A, key=None, count=None, status=201, token="owner"
):
    return post(
        client,
        f"sources/{binding['source']}/submissions",
        {
            "purpose": "send",
            "scope": ["batch"],
            "members": members,
            "bindingRevision": binding["bindingRevision"],
            "submissionKey": key,
            "expectedCount": count,
        },
        domain,
        status=status,
        token=token,
    )


def receipt(client, submission, domain=A, purpose="use", token="owner", status=200):
    response = client.get(
        f"/api/v1/submissions/{submission['submission']}",
        headers={"Authorization": "Bearer " + token},
        params={"purpose": purpose, "domain": domain.key, "scope": "batch"},
    )
    assert response.status_code == status, response.text
    return response.json()


def read(config, submission, paths, domain=A, purpose="use", token="owner", limit=None):
    ctx = RequestContext(identify(token), "test", domain.key, purpose, ("batch",))
    return Sources(Database(config), ctx).read(
        SourceTarget(UUID(submission["submission"])), tuple(paths), limit
    )


def test_source_api_contract(settings):
    schema = model_app(settings).openapi()
    submit_operation = schema["paths"]["/api/v1/sources/{id}/submissions"]["post"]
    media = "application/json"
    body = submit_operation["requestBody"]["content"][media]["schema"]
    assert {"members", "bindingRevision"} <= set(body["required"])
    for status in ("200", "201"):
        ref = submit_operation["responses"][status]["content"][media]["schema"]["$ref"]
        assert ref.endswith("/ReceiptReply")
    definitions = schema["components"]["schemas"]
    assert "target" not in definitions["ReceiptReply"]["properties"]
    details = definitions["ReconciliationReply"]["properties"]
    assert {"target", "missing", "unknown", "conflicts"} <= set(details)
    assert "members" not in details


def test_binding_history_and_exact_read_after_restart(config):
    with running_server(config, model_app) as api:
        first = signed(api, FLAT)
        binding = register(api, first[1])
        allow_submit(api, binding)
        grant(
            api,
            "source",
            binding["source"],
            {"actions": ["rebind"]},
            token="owner",
            purpose="register",
        )
        original = submit(api, binding, [FLAT_ROW], count=1, key="delivery")
        assert "target" not in original and original["coverage"] == "complete"
        paths = [(k,) for k in FLAT["fields"]]
        allow_batch(api, original, paths=paths)
        allow_batch(api, original, purpose="send")
        updated = FLAT | {"fields": FLAT["fields"] | {"n": {"value": {"type": "text"}}}}
        second = signed(api, updated, prior=first)
        path = f"sources/{binding['source']}/bindings"
        body = {"expectedRevision": 1, "contractRevision": second[1]["revision"]}
        newer = post(api, path, body, status=201)
        assert newer["bindingRevision"] == 2
        post(api, path, body, status=409)
        submit(api, binding, [FLAT_ROW], count=1, key="new", status=409)
        changed = FLAT_ROW | {"n": "not numeric"}
        allow_submit(api, newer)
        current = submit(api, newer, [changed], count=1)
        allow_batch(api, current, paths=paths)
    with running_server(config, model_app) as api:
        assert (
            submit(api, binding, [FLAT_ROW], count=1, key="delivery", status=200)
            == original
        )
        assert receipt(api, original)["target"] == {
            "kind": "source_slice",
            "ref": original["submission"],
        }
        assert receipt(api, current)["validCount"] == 1
    for item, row, refs, number in [
        (original, FLAT_ROW, first, 1),
        (current, changed, second, 2),
    ]:
        result = read(config, item, paths)
        assert result.members == [row]
        assert result.slice.source == UUID(binding["source"])
        assert result.slice.binding_revision == number
        assert result.slice.model.revision == UUID(refs[0]["revision"])
        assert result.slice.model.contract_revision == UUID(refs[1]["revision"])
        assert result.slice.positions == (0,) and not result.truncated


def test_nested_members_and_granted_scope(client, config):
    _, agreement = signed(client, NESTED, B)
    binding = register(client, agreement, B)
    allow_submit(client, binding, B)
    rows = [
        {"items": []},
        {"items": [{"n": False}, {"n": True}, {"n": True}], "n": None},
        {"items": [], "n": ""},
    ]
    sub = submit(client, binding, rows, B, count=3)
    allow_batch(client, sub, B, [["n"], ["items", "n"]])
    allow_batch(client, sub, B, [["n"]], token="viewer", positions=[1], maxMembers=1)
    allow_batch(client, sub, B, token="user")
    assert read(config, sub, [("n",), ("items",)], B).members == rows
    limited = read(config, sub, [("n",)], B, token="viewer")
    assert limited.members == [{"n": None}] and limited.slice.positions == (1,)
    with pytest.raises(Denied, match="operation_not_granted"):
        read(config, sub, [("items",)], B, token="viewer")
    with pytest.raises(ReadError, match="unsupported_path"):
        read(config, sub, [("items", "n")], B)
    assert read(config, sub, [("items",)], B, limit=1).truncated
    assert receipt(client, sub, B, token="user")["target"] is None
    with pytest.raises(Denied, match="operation_not_granted"):
        read(config, sub, [("n",)], B, token="user")
    with pytest.raises(Denied, match="no_grant"):
        read(config, sub, [("n",)], B, purpose="denied")
    receipt(client, sub, A, status=404)
    submit(client, binding, rows, A, count=3, status=404)


def test_external_intent_and_repeated_members(client, config):
    _, agreement = signed(client, NESTED, B)
    binding = register(client, agreement, B)
    allow_submit(client, binding, B)
    row = {"items": [], "n": "Same"}
    pair = [row, row]
    sub = submit(client, binding, pair, B, key="a", count=2)
    allow_batch(client, sub, B, [["n"]])
    allow_batch(client, sub, B, purpose="send")
    allow_submit(client, binding, B, token="user")
    assert (
        submit(
            client,
            binding,
            [{"n": "Same", "items": []}, row],
            B,
            key="a",
            count=2,
            status=200,
        )
        == sub
    )
    for rows, count in [([row], 2), (pair, 3), ([row, {"n": "same", "items": []}], 2)]:
        assert (
            submit(client, binding, rows, B, key="a", count=count, status=409)["reason"]
            == "submission_conflict"
        )
    result = read(config, sub, [("n",)], B)
    assert result.members == [
        {"n": "Same"},
        {"n": "Same"},
    ] and result.slice.positions == (0, 1)
    distinct = [
        submit(client, binding, pair, B, key=k, count=2) for k in ("b", None, None)
    ]
    distinct.append(submit(client, binding, pair, B, key="a", count=2, token="user"))
    assert len({s["submission"] for s in [sub, *distinct]}) == 5
    plain = register(client, agreement, B, key="plain", trusted=False)
    allow_submit(client, plain, B)
    submit(client, plain, pair, B, key="x", status=422)
    with Database(config).transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.submission").fetchone() == (
            5,
        )
        assert tx.execute("SELECT count(*) FROM storage.member").fetchone() == (10,)


def test_reconciliation_and_empty_batch(client, config):
    _, agreement = signed(client, NESTED, B)
    binding = register(client, agreement, B)
    allow_submit(client, binding, B)
    empty = submit(client, binding, [], B, count=0)
    paths = [["items", "n"]]
    allow_batch(client, empty, B, paths)
    result = read(config, empty, [("items",)], B)
    assert result.members == [] and result.slice.coverage == "complete"
    rows = [
        {"items": []},
        {"items": [], "extra": "private"},
        {"items": [{"n": "invalid"}]},
    ]
    partial = submit(client, binding, rows, B, count=5)
    allow_batch(client, partial, B, paths)
    allow_batch(client, partial, B, paths, purpose="partial", allowPartial=True)
    check = receipt(client, partial, B)
    assert check["received"] == 3 and check["missing"] == 2 and check["validCount"] == 1
    assert check["target"] is None and "private" not in str(check)
    assert check["conflicts"] == [
        {"member": 2, "path": ["items", 0, "n"], "reason": "boolean"}
    ]
    assert check["unknown"] == []
    with Database(config).transaction() as tx:
        unknown = get_submission(tx, B, UUID(partial["submission"])).batch.unknown
        assert [(u.member, u.path, u.reason) for u in unknown] == [
            (1, ("extra",), "unknown_field")
        ]
    with pytest.raises(ReadError, match="incomplete_batch"):
        read(config, partial, [("items",)], B)
    allowed = read(config, partial, [("items",)], B, purpose="partial")
    assert allowed.members == [{"items": []}] and allowed.slice.positions == (0,)
    assert allowed.slice.missing == 2 and allowed.slice.excluded == (1, 2)
    assert receipt(client, partial, B, purpose="partial")["target"]
    unknown = submit(client, binding, rows[:1], B)
    allow_batch(client, unknown, B, paths)
    summary = receipt(client, unknown, B)
    assert summary["coverage"] == "unknown" and summary["missing"] is None
    with pytest.raises(ReadError, match="incomplete_batch"):
        read(config, unknown, [("items",)], B)
    extra = submit(client, binding, rows[:1], B, count=0)
    allow_batch(client, extra, B, paths)
    assert receipt(client, extra, B)["excess"] == 1
    with pytest.raises(ReadError, match="incomplete_batch"):
        read(config, extra, [("items",)], B)
    no_valid = submit(client, binding, rows[1:], B, count=2)
    allow_batch(client, no_valid, B, paths, purpose="partial", allowPartial=True)
    with pytest.raises(ReadError, match="incomplete_batch"):
        read(config, no_valid, [("items",)], B, purpose="partial")


def test_input_and_binding_rejections(client, config):
    model, agreement = signed(client, FLAT)
    register(client, model, status=422)
    allow_registration(client, B)
    register(client, agreement, B, status=404)
    binding = register(client, agreement)
    allow_submit(client, binding)
    register(client, agreement, status=409)
    submit(client, binding, [FLAT_ROW], token="viewer", status=404)
    submit(client, binding, [FLAT_ROW] * 4, status=413)
    submit(client, binding, [FLAT_ROW], count=-1, status=422)
    unsupported = submit(client, binding, [FLAT_ROW | {"tag": "a\x00b"}], status=422)
    assert unsupported["reason"] == "unsupported_json_value"
    path = f"/api/v1/sources/{binding['source']}/submissions"
    for data, status in [
        (b'{"members":', 400),
        (b'{"members":[],"members":[]}', 400),
        (b'{"members":[{"n":1.0234567890123456789}]}', 422),
    ]:
        response = client.post(
            path,
            content=data,
            headers={
                "Authorization": "Bearer owner",
                "Content-Type": "application/json",
            },
        )
        assert response.status_code == status
    with Database(config).transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.submission").fetchone() == (
            0,
        )


def test_member_failure_rolls_back_intake(client, config):
    _, agreement = signed(client, NESTED, B)
    binding = register(client, agreement, B)
    allow_submit(client, binding, B)
    db = Database(config)
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE storage.member ADD CONSTRAINT interrupt CHECK (position <> 1)"
        )
    rejected = submit(
        client,
        binding,
        [{"items": []}, {"items": [], "extra": 1}],
        B,
        key="a",
        count=2,
        status=500,
    )
    assert rejected["reason"] == "internal_error"
    with db.transaction() as tx:
        for table in (
            "ingestion.submission",
            "ingestion.reconciliation",
            "storage.representation",
            "storage.member",
        ):
            assert tx.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        tx.execute("ALTER TABLE storage.member DROP CONSTRAINT interrupt")
    sub = submit(client, binding, [{"items": []}, {"items": []}], B, key="a", count=2)
    assert sub["accepted"] and sub["validCount"] == 2


def test_precise_wire_values_and_positions(client, config):
    descriptor = FLAT | {
        "fields": FLAT["fields"]
        | {
            "n": {"value": {"type": "decimal", "precision": 42, "scale": 12}},
            "day": {"value": {"type": "date"}},
            "s": {"value": {"type": "text"}},
        }
    }
    _, agreement = signed(client, descriptor)
    binding = register(client, agreement)
    allow_submit(client, binding)
    row = FLAT_ROW | {
        "n": "123456789012345678901234567890.123456789000",
        "day": "2024-02-29",
        "s": " A中e\u0301\U0001f600 ",
    }
    other = row | {"id": 1, "t": "2026-05-01T00:00:00Z", "n": row["n"][:-3], "s": "a"}
    sub = submit(client, binding, [row, other], count=2)
    allow_batch(client, sub, paths=[(k,) for k in row])
    allow_batch(client, sub, paths=[["s"]], purpose="small", maxMembers=1)
    result = read(config, sub, [(k,) for k in row])
    assert result.members == [row, other]
    for name in ("n", "t"):
        spec = result.slice.model.descriptor.field((name,)).value
        assert scalar_value(spec, result.members[0][name]) == scalar_value(
            spec, result.members[1][name]
        )
    limited = read(config, sub, [("s",)], limit=1)
    assert limited.positions == (0,) and limited.slice.positions == (0, 1)
    assert limited.truncated and limited.members == [{"s": row["s"]}]
    with pytest.raises(ReadError, match="input_limit"):
        read(config, sub, [("s",)], purpose="small", limit=1)


def test_subtree_projection_and_missing_representation(client, config):
    descriptor = {
        "grain": "row",
        "ordered": True,
        "fields": {
            "p": {
                "value": {
                    "type": "object",
                    "fields": {
                        "key": {"value": {"type": "text"}},
                        "other": {"value": {"type": "text"}},
                    },
                },
                "nullable": True,
                "required": False,
            }
        },
    }
    _, agreement = signed(client, descriptor, B)
    binding = register(client, agreement, B)
    allow_submit(client, binding, B)
    sub = submit(
        client,
        binding,
        [{}, {"p": None}, {"p": {"key": "", "other": "hidden"}}],
        B,
        count=3,
    )
    allow_batch(client, sub, B, [["p", "key"]], purpose="child")
    allow_batch(client, sub, B, [["p", "key"], ["p", "other"]])
    result = read(config, sub, [("p", "key")], B, purpose="child")
    assert result.members == [{}, {"p": None}, {"p": {"key": ""}}]
    with pytest.raises(Denied, match="operation_not_granted"):
        read(config, sub, [("p",)], B, purpose="child")
    with Database(config).transaction() as tx:
        tx.execute("UPDATE storage.representation SET layout='unsupported'")
    with pytest.raises(ReadError, match="representation_unavailable"):
        read(config, sub, [("p",)], B)


def test_concurrent_external_redelivery(client, config):
    _, agreement = signed(client, NESTED, B)
    binding = register(client, agreement, B)
    allow_submit(client, binding, B)
    context = RequestContext(identify("owner"), "test", "B", "send", ("batch",))

    def send():
        return Sources(Database(config), context).submit(
            UUID(binding["source"]), 1, [{"items": []}], 1, "same"
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        results = [f.result() for f in futures if f.exception() is None]
        rejected = [f.exception() for f in futures if f.exception() is not None]
    assert len(results) == len(rejected) == 1
    original, created = results[0]
    assert created and isinstance(rejected[0], Denied)
    assert (
        rejected[0].use.action == "receipt"
        and rejected[0].use.target.ref == original.id
    )
    allow_batch(client, {"submission": str(original.id)}, B, purpose="send")
    assert send() == (original, False)
    with Database(config).transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.submission").fetchone() == (
            1,
        )


def test_large_expected_count_roundtrip_and_write_budget(client, config):
    _, agreement = signed(client, FLAT)
    binding = register(client, agreement)
    allow_submit(client, binding)
    small = config.model_copy(update={"max_response_bytes": 80})
    with TestClient(model_app(small)) as limited:
        assert (
            submit(limited, binding, [FLAT_ROW], count=1, status=422)["reason"]
            == "response_limit"
        )
    with Database(config).transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.submission").fetchone() == (
            0,
        )
    accepted = submit(client, binding, [FLAT_ROW], count="9007199254740995")
    allow_batch(client, accepted)
    detail = receipt(client, accepted)
    assert (
        detail["expected"] == "9007199254740995"
        and detail["missing"] == "9007199254740994"
    )
