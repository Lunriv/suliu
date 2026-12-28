"""05.4 以真实两域的签发版、身份和准入审计清查影响。"""

import json
import subprocess
from pathlib import Path

from . import test_combination as c
from . import test_governance as g
from . import test_identity as identity
from . import test_lineage as l
from . import test_retirement as retire
from .test_history import stamp
from .test_postgres import running_server
from .test_registry import A, B
from .test_service import service_app

db = g.db
client = g.client
inputs = c.inputs


def trace(api, match, **options):
    return l.trace(
        api, match["mapping"], kind="mapping", granularity="relation", **options
    )


def test_signed_mapping_stop_and_scope_of_prohibition(client, db, inputs):
    match = c.relation(client, inputs)
    other = c.relation(client, inputs, name="other")
    c.reader(client, inputs)
    first, second = c.permit(client, match, other)
    ref = match["mapping"]
    retire.permit(client, ref)
    before = [c.direct(client, end) for end, _ in inputs]
    definition = trace(client, match)
    assert definition["matched"] == 0 and definition["direction"] == "forward"
    assert [end["revision"] for end in definition["bindings"]] == [
        e["revision"] for e in match["inputs"]
    ]
    c.run(client, match)
    original = trace(client, match)["items"][0]
    assert original["admitted"] and [i["grant"] for i in original["inputs"]] == [
        first,
        second,
    ]
    assert "code" not in str(original)
    retire.decide(client, ref, appliesTo="binding")
    c.run(client, match)
    assert c.evidence(db)[0] == "allowed"
    retire.decide(client, ref, appliesTo="adoption")
    assert c.run(client, match, 409)["reason"] == "adoption_stopped"
    assert retire.decide(client, ref, action="retire")["outcome"] == "recorded"
    assert c.run(client, match, 409)["reason"] == "revision_retired"
    page = trace(client, match)
    assert original in page["items"] and page["admitted"] == 2
    assert page["retirements"][-1]["action"] == "retire"
    c.run(client, other)
    untouched = l.stop(client, other["mapping"], {"subject": "another"}, "mapping")
    assert l.inventory(client, untouched)["matched"] == 0
    c.run(client, other)
    assert c.evidence(db)[0] == "allowed"
    order = l.stop(
        client, other["mapping"], {"subject": "viewer", "purpose": "govern"}, "mapping"
    )
    c.run(client, other, 404)
    assert c.evidence(db)[2]["reason"] == "restricted"
    inv = l.inventory(client, order)
    assert (
        inv["matched"] == inv["admitted"] == 2
        and inv["withdrawalRef"] == order["withdrawalRef"]
    )
    assert inv["blockedScope"]["subject"] == "viewer"
    assert trace(client, other)["retirements"] == []
    assert before == [c.direct(client, end) for end, _ in inputs]


def test_identity_replacement_only_intersects_effective_decisions(client, db, inputs):
    match = c.relation(client, inputs, kind="entity")
    plain = c.relation(client, inputs, name="plain")
    c.reader(client, inputs, links=True)
    grant, _ = c.permit(client, match, plain)
    pair = {"left": inputs[0][0], "right": inputs[1][0], "scopeKey": "shared"}
    c.run(client, match)
    accepted = identity.decide(client, pair)["record"]["decision"]
    for day in (39, 40, 60):
        c.run(client, match, day=day)
    identity.decide(client, pair, "release", accepted, start=40, end=60)
    c.run(client, match)
    assert c.evidence(db)[0] == "unresolved"
    c.run(client, plain)
    assert c.evidence(db)[0] == "allowed"
    page = trace(client, match, identityDecision=accepted)
    assert page["matched"] == page["admitted"] == 3
    assert [i["validAt"] for i in page["items"] if i["identityReplaced"]] == [
        stamp(40).replace("+00:00", "Z")
    ]
    assert not trace(client, plain, identityDecision=accepted)["items"]
    assert trace(client, match)["matched"] == 5
    g.change(client, grant, c.terms(plain))
    c.run(client, match, 404, day=39)
    c.run(client, plain)
    assert c.evidence(db)[0] == "allowed"
    page = trace(client, match, grant=grant, limit=1)
    assert page["matched"] == 5 and page["truncated"]
    rest = page
    rows = []
    while True:
        rows.extend(rest["items"])
        if not rest["nextAfter"]:
            break
        rest = trace(client, match, grant=grant, after=rest["nextAfter"])
    assert len(rows) == len({i["decision"] for i in rows}) == 5
    assert all(
        i["inputs"][0]["closedAt"] and not i["inputs"][1]["closedAt"] for i in rows
    )
    assert "evidence-confirm" not in str(rows) and "identityStatus" not in str(rows)
    trace(client, plain, grant=grant, after=page["nextAfter"], status=409)
    assert all(c.direct(client, end) for end, _ in inputs)


def test_cross_domain_trace_requires_both_domains_and_valid_scope(client, inputs):
    match = c.relation(client, inputs)
    c.reader(client, inputs)
    c.permit(client, match)
    c.run(client, match)
    for domain in (A, B):
        g.grant(
            client,
            "domain",
            None,
            {"actions": ["trace"]},
            domain,
            token="owner",
            purpose="govern",
        )
        if domain == A:
            trace(client, match, token="owner", status=403)
    assert trace(client, match, token="owner")["admitted"] == 1
    l.stop(client, match["mapping"], {"path": ["code"]}, "mapping", status=422)
    l.stop(client, match["inputs"][0]["revision"], kind="mapping", status=404)
    l.trace(client, match["mapping"], kind="mapping", status=422)
    assert trace(client, match, scope={"purpose": "another"})["matched"] == 0


def test_workbench_relation_history(db, client, inputs):
    match = c.relation(client, inputs, kind="entity")
    c.reader(client, inputs, links=True)
    grant, _ = c.permit(client, match)
    pair = {"left": inputs[0][0], "right": inputs[1][0], "scopeKey": "shared"}
    c.run(client, match)
    record = identity.decide(client, pair)["record"]
    c.run(client, match)
    identity.decide(client, pair, "release", record["decision"])
    g.change(client, grant, None)
    order = l.stop(client, match["mapping"], kind="mapping")
    with running_server(db.settings, service_app) as api:
        run = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/relations.cjs")],
            input=json.dumps(
                {
                    "base": str(api.base_url).rstrip("/"),
                    "mapping": match["mapping"],
                    "pair": pair,
                    "validAt": stamp(50),
                    "knownAt": record["knownAt"],
                    "order": order["withdrawalRef"],
                }
            ),
            check=False,
            capture_output=True,
            timeout=60,
            text=True,
            encoding="utf8",
        )
        assert run.returncode == 0, run.stderr


def test_mapping_authority_outside_input_domain(client, db, inputs):
    # 两端同处 B，映射由 A 签发。A 的禁令不能只在 B 中检查。
    end, info = inputs[1]
    rev = info[2]["modelRevision"]
    match = c.relation(client, (inputs[1], inputs[1]))
    ref = match["mapping"]
    c.reader(client, inputs)
    g.grant(client, "revision", rev, c.terms(match), B, **c.WHO)
    retire.permit(client, ref)
    c.run(client, match)
    assert trace(client, match)["admitted"] == 1
    l.stop(client, ref, kind="mapping")
    c.run(client, match, 404)
    assert c.direct(client, end)
    assert trace(client, match)["matched"] == 1
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT domain_key,details->>'reason' FROM governance.audit WHERE result='denied'"
        ).fetchall() == [("A", "restricted")]
