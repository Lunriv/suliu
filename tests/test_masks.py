"""同一字段的处理、受控披露和原值披露互相独立。"""

from . import test_governance as g
from .test_calculations import post, request_for
from .test_evaluation_engine import NUM
from .test_service import get, known, query

db = g.db
client = g.client


def masked_source(client):
    source = g.setup_source(
        client,
        descriptor={
            "grain": "item",
            "ordered": True,
            "fields": {"name": {"value": {"type": "text"}}, "amount": NUM},
        },
    )
    rows = [
        {"name": "first", "amount": "19.950"},
        {"name": "second", "amount": "2.250"},
    ]
    ref = g.submit(client, source, rows, g.A, count=2)["submission"]
    g.grant(client, "domain", None, {"actions": ["evaluate"]})
    fields = [["name"], ["amount"]]
    grant = g.grant(
        client,
        "submission",
        ref,
        {
            "recipient": "user",
            "read": fields,
            "describe": fields,
            "positions": [1],
            "masks": [
                {"method": "redact", "path": ["name"]},
                {"method": "round", "scale": 1, "path": ["amount"]},
            ],
            "actions": ["verify_delivery"],
        },
    )
    return ref, grant


def test_only_approved_transform_may_leave_the_permitted_position(client, db):
    ref, _ = masked_source(client)
    spec = get(client, "capabilities", target=ref)
    assert "query" not in {o["operation"] for o in spec["operations"]}
    assert not spec["calculationInput"]["project"]
    assert not spec["calculationInput"]["expression"]
    masks = {m["method"]: m for m in spec["calculationInput"]["masks"]}
    assert masks["round"]["scale"] == 1 and masks["redact"]["path"] == ["name"]
    req = request_for(ref, "name")
    port = req["definition"]["nodes"][0]["ports"][0]
    port["outputs"] = [{"key": k, "expr": m} for k, m in masks.items()]
    approved = post(client, "evaluations", {"evaluation": req})
    assert approved["outputs"][0]["rows"] == [{"redact": "***", "round": "2.2"}]
    assert all(
        text not in str(approved) for text in ("first", "second", "2.250", "19.950")
    )
    assert get(client, "deliveries/" + approved["deliveryRef"])["providedMembers"] == 1
    query(client, known(ref, ("name",)), 403)
    for attempt in (
        ["name"],
        {**masks["round"], "scale": 2},
        {"operand": ["name"], "to": NUM["value"]},
    ):
        port["outputs"] = [{"key": "probe", "expr": attempt}]
        post(client, "evaluations", {"evaluation": req}, 403)
    port["outputs"] = [{"key": "masked", "expr": masks["redact"]}]
    port["predicate"] = {"op": "eq", "args": [["name"], {"literal": "second"}]}
    post(client, "evaluations", {"evaluation": req}, 403)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (1,)
        assert tx.execute(
            "SELECT dependencies FROM service.output_input"
        ).fetchall() == [([["amount"], ["name"]],)]


def test_processing_alone_cannot_disclose_and_every_contributor_must_permit_mask(
    client, db
):
    from . import test_adoption as a
    from . import test_managed as managed

    binding, model = a.setup(client, db)
    one, two = [a.submit_values(client, binding, [text]) for text in ("x", "y")]
    target, base = a.create(client, model)
    fields = [["v"]]
    mask = {"method": "redact", "path": ["v"]}
    scope = {
        "actions": ["process"],
        "includeIn": [target],
        "combineIn": [target],
        "read": fields,
    }
    permit = scope | {"recipient": "viewer", "masks": [mask]}
    for ref in (one, two):
        a.permit(client, ref, target)
    g.grant(client, "submission", one, permit, token="owner")
    second = g.grant(client, "submission", two, scope, token="owner")
    a.adopt(client, target, base, a.part(one), a.part(two, 1))
    g.grant(client, "domain", None, {"actions": ["evaluate"]}, token="viewer")
    g.grant(
        client,
        "dataset",
        target,
        {
            "read": fields,
            "describe": fields,
            "masks": [mask],
            "recipient": "viewer",
            "processor": managed.PROCESSOR,
        },
        token="viewer",
    )
    req = request_for(target, "v")
    req["inputs"][0]["target"]["kind"] = "dataset"
    req["definition"]["nodes"][0]["ports"][0]["outputs"][0]["expr"] = mask

    def discover():
        return get(
            client, "capabilities", target=target, kind="dataset", token="viewer"
        )["calculationInput"]["masks"]

    assert not discover()
    post(client, "evaluations", {"evaluation": req}, 403, token="viewer")
    g.change(client, second["grant"], None)
    g.grant(client, "submission", two, permit, token="owner")
    assert discover()[0]["method"] == "redact"
    allowed = post(client, "evaluations", {"evaluation": req}, token="viewer")
    assert allowed["outputs"][0]["rows"] == [{"display": "***"}, {"display": "***"}]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (1,)
