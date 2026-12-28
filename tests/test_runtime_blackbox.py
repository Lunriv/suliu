"""仅用公开 HTTP 契约，验证同名异构域、同委托键、分别计费和回流。"""

from datetime import UTC, datetime, timedelta

import pytest

from . import test_feedback as f
from . import test_governance as g
from . import test_mapping as mapping
from . import test_runtime as work
from .permissions import A, B
from .test_calculations import request_for
from .test_registry import contract, draft
from .test_service import get
from .test_sources import allow_submit, register, submit

client = g.client
db = g.db


def onboard(client, domain, value_type, value):
    source = g.setup_source(
        client,
        domain,
        descriptor={
            "grain": "entry",
            "ordered": False,
            "fields": {"v": {"value": value_type}},
        },
    )
    proof_source = f.proof_source(client, domain)
    ref = submit(client, source, [{"v": value}], domain, count=1)["submission"]
    g.grant(
        client,
        "domain",
        None,
        {"actions": [*work.RIGHTS, "submit_feedback", "review_feedback"]},
        domain,
    )
    paths = [["v"]]
    g.grant(
        client,
        "submission",
        ref,
        {
            "read": paths,
            "describe": paths,
            "project": paths,
            "disclose": paths,
            "recipient": "user",
        },
        domain,
    )
    budget = f.put(
        client,
        "budgets",
        {
            "kind": "evaluation",
            "unit": "evaluations",
            "ceiling": "1",
            "startsAt": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
            "endsAt": work.expiry(),
            "basis": "agreed",
        },
        status=201,
        domain=domain,
    )
    body = work.scheduled("v", key="same") | {"evaluation": request_for(ref, "v")}
    ticket = f.put(client, "tasks", body, domain=domain, status=202)
    assert f.put(client, "tasks", body, domain=domain)["taskRef"] == ticket["taskRef"]
    state = get(client, "runs/" + ticket["runRef"], domain=domain.key)
    assert state["status"] == "completed" and "rows" not in str(state)
    result = state["outputs"][0]["resultRef"]
    request = {"kind": "result", "resultRef": result}
    provided = f.put(client, "deliveries", request, domain=domain)
    assert provided["outputs"][0]["rows"] == [{"display": str(value)}]
    delivery = provided["deliveryRef"]
    contract = f.put(
        client,
        f"deliveries/{delivery}/feedback",
        {"terms": f.terms(proof_source, "L1")},
        domain=domain,
        status=201,
    )
    instant = get(client, "deliveries/" + delivery, domain=domain.key)["confirmedAt"]
    (material,), _ = f.stage(
        client,
        proof_source,
        [f.observation(contract, observedAt=instant)],
        domain=domain,
    )
    return {
        "task": ticket["taskRef"],
        "run": ticket["runRef"],
        "budget": budget["budgetRef"],
        "claim": request,
        "delivery": delivery,
        "material": material,
    }


def test_same_key_and_field_have_independent_authority_usage_and_feedback(client):
    left = onboard(client, A, {"type": "text"}, "seven")
    right = onboard(client, B, {"type": "integer", "minimum": "0", "maximum": "99"}, 7)
    assert left["task"] != right["task"]
    for domain, own, other in [(A, left, right), (B, right, left)]:
        assert (
            get(client, "tasks", domain=domain.key, action="evaluate", workKey="same")[
                "taskRef"
            ]
            == own["task"]
        )
        for endpoint in ("task", "run", "budget", "delivery", "material"):
            path = {
                "task": "tasks",
                "run": "runs",
                "budget": "budgets",
                "delivery": "deliveries",
                "material": "materials",
            }[endpoint]
            get(client, path + "/" + other[endpoint], domain=domain.key, status=404)
        f.put(client, "deliveries", other["claim"], domain=domain, status=404)
        f.verify(client, other["material"], domain=domain, status=404)
        before = get(client, "deliveries/" + own["delivery"], domain=domain.key)
        assert before["feedback"]["verified"] == ["L0"]
        path = "materials/" + own["material"]
        assert get(client, path, domain=domain.key)["status"] == "pending"
        confirmed = f.verify(client, own["material"], domain=domain)
        assert (
            confirmed["deliveryRef"] == own["delivery"]
            and confirmed["feedback"]["missing"] == []
        )
        assert get(client, path, domain=domain.key)["status"] == "verified"
        account = get(client, "budgets/" + own["budget"], domain=domain.key)
        assert account["settled"] == "1" and account["available"] == "0"


def pair_input(client, domain, role, value):
    mapping.allow(client, "domain", None, domain, "register", "register_source")
    descriptor = {
        "grain": "row",
        "ordered": False,
        "key": [["id"]],
        "fields": {k: {"value": {"type": "text"}} for k in ("id", "v")},
    }
    revision = mapping.register(client, draft(descriptor), domain)["revision"]
    agreement = mapping.register(client, contract(revision), domain)
    binding = register(client, agreement, domain, trusted=False)
    allow_submit(client, binding, domain)
    rows = [{"id": "same", "v": value}]
    ref = submit(client, binding, rows, domain, count=1)["submission"]
    paths = [["v"]]
    g.grant(
        client,
        "submission",
        ref,
        {
            "read": [*paths, ["id"]],
            "project": paths,
            "disclose": paths,
            "describe": paths,
            "recipient": "user",
        },
        domain,
    )
    return {
        "role": role,
        "ordinal": 0,
        "domain": domain.key,
        "revision": revision,
        "target": {"kind": "source_slice", "ref": ref},
        "keys": [["id"]],
        "projection": paths,
    }


@pytest.mark.parametrize("withdraw", ["permission", "mapping"])
def test_two_domains_stop_only_the_derived_combination(client, withdraw):
    ends = [
        pair_input(client, A, "model", "left"),
        pair_input(client, B, "peer", "right"),
    ]
    g.grant(client, "domain", None, {"actions": work.RIGHTS})
    declaration = mapping.mapping([end["revision"] for end in ends])
    declaration["draft"]["body"]["purposes"] = ["use"]
    rev = mapping.register(client, declaration | {"shortKey": "pair"})["revision"]
    match = {
        "operation": "join",
        "how": "inner",
        "scopeKey": "segment",
        "mapping": rev,
        "inputs": ends,
        "targetGrain": "row",
    }
    roles = [{"role": end["role"]} for end in ends]
    source = {
        "key": "single",
        "source": roles[0],
        "ports": [{"key": "data", "outputs": [{"key": "v", "expr": ["v"]}]}],
    }
    joined = {
        "key": "both",
        "port": "data",
        "left": roles[0],
        "right": roles[1],
        "how": "inner",
        "mapping": rev,
        "on": [{"left": ["id"], "right": ["id"]}],
        "outputs": [
            {"key": side, "side": side, "path": ["v"]} for side in ("left", "right")
        ],
    }
    keys = ("both", "single")
    evaluation = {
        "definition": {
            "inputs": roles,
            "nodes": [source, joined],
            "outputs": [
                {"key": k, "source": {"node": k, "port": "data"}} for k in keys
            ],
        },
        "inputs": [
            {"source": role, "domain": end["domain"], "target": end["target"]}
            for role, end in zip(roles, ends, strict=True)
        ],
        "combinations": [{"combination": match, "validAt": mapping.START}],
        "outputs": [{"key": k} for k in keys],
    }
    body = {
        "workKey": "pair",
        "action": "evaluate",
        "evaluation": evaluation,
        "expiresAt": work.expiry(),
    }
    f.put(client, "tasks", body, status=404)
    permissions = {
        "actions": ["combine"],
        "combinations": [
            {
                "combination": match,
                "recipient": "user",
                "validFrom": mapping.START,
                "validUntil": mapping.END,
            }
        ],
    }
    grants = [
        g.grant(client, "revision", end["revision"], permissions, domain)["grant"]
        for domain, end in zip((A, B), ends, strict=True)
    ]
    ticket = work.submit(client, body)
    path = "runs/" + ticket["runRef"]
    state = get(client, path)
    assert state["status"] == "completed", state
    pair, independent = state["outputs"]
    claim = {"kind": "result", "resultRef": pair["resultRef"]}
    provided = f.put(client, "deliveries", claim)
    assert provided["outputs"][0]["rows"] == [{"left": "left", "right": "right"}]
    if withdraw == "permission":
        g.change(client, grants[0], None)
        error = 404
    else:
        mapping.permit(client, rev)
        mapping.allow(
            client, "domain", None, A, "trace", token="viewer", purpose="govern"
        )
        mapping.decide(client, rev, appliesTo="adoption", status=403)
        assert get(client, path) == state
        mapping.allow(
            client, "domain", None, B, "trace", token="viewer", purpose="govern"
        )
        mapping.decide(client, rev, appliesTo="adoption")
        error = 409
    after = get(client, path)
    assert after["status"] == "completed"
    assert not after["outputs"][0]["available"] and not after["outputs"][0].get(
        "resultRef"
    )
    assert after["outputs"][1] == independent
    f.put(client, "deliveries", claim, status=error)
    one = f.put(client, "deliveries", claim | {"resultRef": independent["resultRef"]})
    assert one["outputs"][0]["rows"] == [{"v": "left"}]
    f.put(
        client,
        f"tasks/{ticket['taskRef']}/runs",
        {"expectedRun": ticket["runRef"], "expiresAt": work.expiry()},
        status=error,
    )
    assert get(client, "tasks/" + ticket["taskRef"])["runRef"] == ticket["runRef"]
