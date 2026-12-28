"""跨域关联须由整套约定和实际角色共同决定。"""

from . import test_combination as combination
from . import test_governance as g
from . import test_identity as identity
from . import test_interactions as interactions
from .test_calculation_browser import browser
from .test_history import stamp

base_db = interactions.base_db
client = interactions.client
db = interactions.db
inputs = interactions.inputs


def test_cross_domain_workbench(client, db, inputs):
    term = combination.relation(client, inputs) | {"operation": "join", "how": "inner"}
    combination.reader(client, inputs, links=True)
    grants = combination.permit(client, term)
    expected = interactions.run(
        client, interactions.evaluation(term, interactions.join(term))
    )
    data = browser(
        db.settings,
        script="interactions",
        grant=grants[1],
        term=term,
        validAt=stamp(50),
        **combination.WHO,
    )
    assert data["joined"]["outputs"][0]["rows"] == expected["outputs"][0]["rows"]
    assert data["joined"]["deliveryRef"] != expected["deliveryRef"]
    (decision,) = data["trace"]["items"][0]["processedOutputs"][0]["combinationUses"]
    assert decision["operation"] == "join"
    assert set(decision["grants"]) == set(grants)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.output_combination"
        ).fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM service.delivery_input").fetchone() == (
            4,
        )


def test_identity_workbench(client, db, inputs):
    pair = {"left": inputs[0][0], "right": inputs[1][0], "scopeKey": "shared"}
    identity.allow(client, pair)
    data = browser(
        db.settings,
        script="identity",
        pair=pair,
        start=stamp(0),
        end=stamp(100),
        cut=stamp(30),
        resumed=stamp(60),
        **combination.WHO,
    )
    assert data["candidate"]["status"] == "pending"
    assert data["agreed"]["status"] == "same"
    assert data["released"]["status"] == "released"
    assert identity.trace(client, pair, day=50) == data["released"]
    assert identity.trace(client, pair, day=60) == data["agreed"]
    assert (
        identity.trace(
            client, pair, day=50, known=data["candidate"]["record"]["knownAt"]
        )
        == data["candidate"]
    )


def test_cross_domain_condition_workbench(client, db, inputs):
    term = combination.relation(client, inputs)
    term.pop("mapping")
    term["operation"] = "condition"
    value = combination.VALUE
    for endpoint, domain in zip(term["inputs"], (g.A, g.B), strict=True):
        endpoint["keys"] = []
        g.grant(
            client,
            "submission",
            endpoint["target"]["ref"],
            {
                "read": [value],
                "count": True,
                "recipient": "viewer",
                "describe": [value],
                "project": [value],
                "disclose": [value],
            },
            domain,
            **combination.WHO,
        )
    term["inputs"][0]["projection"] = []
    combination.permit(client, term)
    left, right = ({"role": end["role"]} for end in term["inputs"])
    count = {"node": "size", "port": "count"}
    graph = {
        "inputs": [left, right],
        "nodes": [
            {
                "key": "size",
                "port": "count",
                "source": left,
                "scalar": True,
                "measures": [{"op": "count", "key": "n"}],
            },
            {
                "key": "accepted",
                "source": right,
                "ports": [
                    {
                        "key": "rows",
                        "predicate": {"op": "gt", "args": [count, {"literal": 1}]},
                        "outputs": [{"key": "out", "expr": value}],
                    }
                ],
            },
        ],
        "outputs": [{"key": "result", "source": {"node": "accepted", "port": "rows"}}],
    }
    expected = interactions.run(client, interactions.evaluation(term, graph))
    data = browser(
        db.settings,
        script="condition",
        term=term,
        validAt=stamp(50),
        **combination.WHO,
    )
    assert data["answer"]["outputs"][0]["rows"] == expected["outputs"][0]["rows"]
    assert data["answer"]["deliveryRef"] != expected["deliveryRef"]
    with db.transaction() as tx:
        assert (
            tx.execute(
                "SELECT operation, mapping_revision FROM governance.combination_use"
            ).fetchall()
            == [("condition", None)] * 2
        )
