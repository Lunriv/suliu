"""双域按实际用途核权，身份只取有权确认过的直接关系。"""

from copy import deepcopy

import pytest

from . import test_combination as c
from . import test_governance as g
from . import test_identity as identities
from .public_client import PublicClient, decode_rows
from .test_calculations import post
from .test_history import stamp
from .test_lineage import trace
from .test_postgres import running_server
from .test_service import service_app

base_db = g.db
client = g.client


@pytest.fixture
def db(base_db):
    base_db.settings = base_db.settings.model_copy(update={"max_members": 12})
    return base_db


@pytest.fixture
def inputs(client, db):
    pair = tuple(identities.source(client, d) for d in (g.A, g.B))
    with db.transaction() as tx:
        ref = tx.execute("""SELECT id FROM governance.grant_record WHERE subject='viewer'
             AND domain_key='A' AND permissions->'actions' ? 'trace'""").fetchone()[0]
    g.change(client, str(ref), None)
    g.grant(
        client,
        "domain",
        None,
        {"actions": ["trace", "withdraw", "evaluate", "retain"]},
        **c.WHO,
    )
    return pair


def join(term):
    left, right = ({"role": e["role"]} for e in term["inputs"])
    first, second = term["inputs"]
    return {
        "inputs": [left, right],
        "nodes": [
            {
                "key": "match",
                "port": "pairs",
                "how": term["how"],
                "left": left,
                "right": right,
                "mapping": term.get("mapping"),
                "identity": term.get("identity", False),
                "on": [{"left": first["keys"][0], "right": second["keys"][0]}],
                "outputs": [
                    {"key": side, "side": side, "path": endpoint["projection"][0]}
                    for side, endpoint in (("left", first), ("right", second))
                ],
            }
        ],
        "outputs": [{"key": "result", "source": {"node": "match", "port": "pairs"}}],
    }


def evaluation(term, graph):
    return {
        "definition": graph,
        "inputs": [
            {
                "source": {"role": e["role"]},
                "domain": e["domain"],
                "target": e["target"],
            }
            for e in term["inputs"]
        ],
        "combinations": [{"combination": term, "validAt": stamp(50)}],
        "outputs": [{"key": "result"}],
    }


def run(client, req, status=200):
    return post(
        client,
        "evaluations",
        {"purpose": "govern", "evaluation": req},
        status,
        "viewer",
    )


def test_joint_use_is_not_inferred_and_uses_only_the_given_operation(
    client, db, inputs
):
    term = c.relation(client, inputs) | {"operation": "join", "how": "inner"}
    c.reader(client, inputs, links=True)
    req = evaluation(term, join(term))
    run(client, req, 404)
    grants = c.permit(client, term)
    response = run(client, req)
    assert response["outputs"][0]["members"] == 1
    assert response["outputs"][0]["descriptor"]["grain"] == "pair"
    assert "code" not in str(response)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.output_combination"
        ).fetchone() == (1,)
        rows = tx.execute("SELECT dependencies FROM service.delivery_input").fetchall()
        assert len(rows) == 2 and all(["code"] in v[0] for v in rows)
    trap = deepcopy(req)
    trap["definition"]["nodes"][0]["how"] = "left"
    run(client, trap, 403)
    g.post(
        client,
        f"grants/{grants[1]}/changes",
        {"purpose": "manage", "expectedRevision": grants[1], "permissions": None},
        g.B,
        token="admin",
    )
    run(client, req, 404)


def test_real_identity_pending_same_release_and_ordinary_key_independent(
    client, inputs
):
    term = c.relation(client, inputs, kind="entity") | {
        "operation": "join",
        "how": "inner",
        "identity": True,
    }
    plain = c.relation(client, inputs, name="plain") | {
        "operation": "join",
        "how": "inner",
    }
    for i, (end, _) in enumerate(inputs):
        g.grant(
            client,
            "submission",
            end["submission"],
            {
                "read": [c.VALUE, c.KEY],
                "project": [c.VALUE],
                "describe": [c.VALUE],
                "count": True,
                "disclose": [c.VALUE],
                "recipient": "viewer",
                **identities.permission(inputs[1 - i][0]),
            },
            (g.A, g.B)[i],
            **c.WHO,
        )
    c.permit(client, term, plain)
    pair = {"scopeKey": "shared", "left": inputs[0][0], "right": inputs[1][0]}
    req = evaluation(term, join(term))
    pending = identities.decide(client, pair, "propose")["record"]["decision"]
    assert run(client, req, 422)["reason"] == "unresolved_identity"
    confirmed = identities.decide(client, pair, previous=pending)["record"]["decision"]
    assert run(client, req)["outputs"][0]["members"] == 1
    aggregate = deepcopy(req)
    definition = aggregate["definition"]
    definition["nodes"].append(
        {
            "key": "total",
            "port": "data",
            "source": definition["outputs"][0]["source"],
            "measures": [{"op": "count", "key": "n", "basis": "entity"}],
        }
    )
    definition["outputs"][0]["source"] = {"node": "total", "port": "data"}
    assert run(client, aggregate)["outputs"][0]["rows"] == [{"n": "1"}]
    identities.decide(client, pair, "release", confirmed)
    assert run(client, req, 422)["reason"] == "unresolved_identity"
    assert run(client, aggregate, 422)["reason"] == "unresolved_identity"
    assert run(client, evaluation(plain, join(plain)))["outputs"][0]["members"] == 1


def test_source_identity_uses_confirmed_members_without_an_entity_grant(
    client, db, inputs
):
    term = c.relation(client, inputs, kind="source_object") | {
        "operation": "join",
        "how": "inner",
        "identity": True,
    }
    for (end, _), domain in zip(inputs, (g.A, g.B), strict=True):
        g.grant(
            client,
            "submission",
            end["submission"],
            {
                "read": [c.KEY, c.VALUE],
                "project": [c.VALUE],
                "describe": [c.VALUE],
                "positions": [1],
                "disclose": [c.VALUE],
                "recipient": "viewer",
            },
            domain,
            **c.WHO,
        )
    c.permit(client, term)
    req = evaluation(term, join(term))
    assert run(client, req)["outputs"][0]["members"] == 1
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT identity_basis FROM governance.combination_use"
        ).fetchone() == ([],)
        assert tx.execute(
            "SELECT count(*) FROM governance.identity_link"
        ).fetchone() == (0,)


def test_equal_visible_keys_cannot_override_source_cardinality(client, inputs):
    term = c.relation(client, inputs, kind="source_object") | {
        "operation": "join",
        "how": "inner",
        "identity": True,
    }
    c.reader(client, inputs)
    c.permit(client, term)
    assert (
        run(client, evaluation(term, join(term)), 422)["reason"]
        == "maximum_cardinality"
    )


@pytest.mark.parametrize("how", ["anti", "left"])
def test_no_global_absence_from_hidden_right_side(client, inputs, how):
    term = c.relation(client, inputs) | {"operation": "join", "how": how}
    for i, (end, _) in enumerate(inputs):
        extra = (
            {"positions": [0]}
            if i == 0
            else {"internal": [{"path": ["meta", "label"], "value": "different"}]}
        )
        g.grant(
            client,
            "submission",
            end["submission"],
            {
                "read": [c.KEY, c.VALUE, ["meta", "label"]],
                "project": [c.VALUE],
                "describe": [c.VALUE],
                "disclose": [c.VALUE],
                "recipient": "viewer",
                **extra,
            },
            (g.A, g.B)[i],
            **c.WHO,
        )
    graph = join(term)
    if how == "anti":
        graph["nodes"][0]["outputs"].pop()
        term["inputs"][1]["projection"] = []
    c.permit(client, term)
    req = evaluation(term, graph)
    assert run(client, req, 409)["reason"] == "incomplete_input"
    graph["nodes"][0]["requireComplete"] = False
    output = run(client, req)["outputs"][0]
    assert output["rows"] == [] and output["coverage"] == "partial"


def test_count_by_source_uses_independent_member_keys_not_equal_field_values(
    client, inputs
):
    end = inputs[0][0]
    slot = {"role": "in"}
    g.grant(
        client,
        "submission",
        end["submission"],
        {
            "read": [c.KEY],
            "count": True,
            "expression": [c.KEY],
            "describe": [c.KEY],
            "disclose": [c.KEY],
            "recipient": "viewer",
        },
        g.A,
        **c.WHO,
    )
    aggregate = {
        "key": "totals",
        "port": "summary",
        "source": slot,
        "measures": [
            {"op": "count", "basis": "source_object", "key": "objects"},
            {"op": "count_distinct", "path": c.KEY, "key": "values"},
        ],
    }
    graph = {
        "inputs": [slot],
        "nodes": [aggregate],
        "outputs": [{"key": "result", "source": {"node": "totals", "port": "summary"}}],
    }
    req = {
        "definition": graph,
        "inputs": [
            {
                "source": slot,
                "target": {"kind": "source_slice", "ref": end["submission"]},
            }
        ],
        "outputs": [{"key": "result"}],
    }
    assert run(client, req)["outputs"][0]["rows"] == [{"objects": "2", "values": "1"}]
    aggregate["measures"][0]["basis"] = "entity"
    assert run(client, req, 422)["reason"] == "member_identity_required"


def condition(term):
    term = deepcopy(term)
    term.pop("mapping")
    term["operation"] = "condition"
    for endpoint in term["inputs"]:
        endpoint["keys"] = []
    term["inputs"][0]["projection"] = []
    return term


def filtered(term, threshold):
    a, b = ({"role": e["role"]} for e in term["inputs"])
    scalar = {"node": "size", "port": "count"}
    value = term["inputs"][1]["projection"][0]
    return {
        "inputs": [a, b],
        "nodes": [
            {
                "key": "size",
                "port": "count",
                "source": a,
                "measures": [{"op": "count", "key": "n"}],
                "scalar": True,
            },
            {
                "key": "accepted",
                "source": b,
                "ports": [
                    {
                        "key": "rows",
                        "predicate": {
                            "op": "gt",
                            "args": [scalar, {"literal": threshold}],
                        },
                        "outputs": [{"key": "out", "expr": value}],
                    }
                ],
            },
        ],
        "outputs": [{"key": "result", "source": {"node": "accepted", "port": "rows"}}],
    }


def test_cross_domain_scalar_approval_precedes_member_access(
    client, db, inputs, monkeypatch
):
    from suliu import storage

    term = condition(c.relation(client, inputs))
    for (end, _), domain in zip(inputs, (g.A, g.B), strict=True):
        permit = {
            "read": [c.VALUE],
            "count": True,
            "recipient": "viewer",
            "describe": [c.VALUE],
            "project": [c.VALUE],
            "disclose": [c.VALUE],
        }
        g.grant(client, "submission", end["submission"], permit, domain, **c.WHO)
    req = evaluation(term, filtered(term, 1))
    before = [c.direct(client, end) for end, _ in inputs]
    assert before == [[{"c0": "u"}, {"c0": "u"}]] * 2

    def denied_before_read():
        def forbidden(*args, **kw):
            raise AssertionError("read before authorization")

        with monkeypatch.context() as patch:
            patch.setattr(storage, "open_read", forbidden)
            assert "deliveryRef" not in run(client, req, 404)

    denied_before_read()
    grants = c.permit(client, term)
    result = run(client, req)
    assert result["outputs"][0]["members"] == 2
    receipt = result["deliveryRef"]
    (historic,) = trace(client, receipt, "delivery")["items"]
    assert historic["providedMembers"] == 2
    (proof,) = historic["processedOutputs"][0]["combinationUses"]
    assert proof["operation"] == "condition" and proof["grants"] == grants
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT operation,mapping_revision FROM governance.combination_use"
        ).fetchone() == ("condition", None)
    g.change(client, grants[0], None)
    denied_before_read()
    assert trace(client, receipt, "delivery")["items"] == [historic]
    assert trace(client, grants[0], "combination_grant")["provided"] == 1
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (3,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (3,)
    assert [c.direct(client, end) for end, _ in inputs] == before


def test_public_client_binds_and_decodes_cross_domain_outputs(client, db, inputs):
    relation = c.relation(client, inputs)
    match = relation | {"operation": "join", "how": "inner"}
    gate = condition(relation)
    for (end, _), domain in zip(inputs, (g.A, g.B), strict=True):
        g.grant(
            client,
            "submission",
            end["submission"],
            {
                "read": [c.VALUE, c.KEY],
                "positions": [0],
                "count": True,
                "recipient": "viewer",
                "describe": [c.VALUE],
                "project": [c.VALUE],
                "disclose": [c.VALUE],
            },
            domain,
            **c.WHO,
        )
    grants = c.permit(client, match, gate)
    settings = db.settings.model_copy(update={"max_response_bytes": 32768})
    with running_server(settings, service_app) as api:
        public = PublicClient(api, domain="A", credentials={"viewer": "viewer"})
        who = {"identity": "viewer", "purpose": "govern"}
        root = public.call("getCapabilities", **who)
        actions = {o["operation"]: o["bindings"] for o in root["operations"]}
        assert "catalog" not in actions
        assert {"operationId": "evaluate"} in actions["evaluate"]
        bindings = []
        for end in match["inputs"]:
            info = public.call(
                "getCapabilities",
                domain=end["domain"],
                target=end["target"]["ref"],
                **who,
            )
            query = next(o for o in info["operations"] if o["operation"] == "query")
            (slot,) = query["inputs"]
            assert slot["revision"] == end["revision"]
            if end["domain"] == g.B:
                assert not {"call", "evaluate"} & {
                    op["operation"] for op in info["operations"]
                }
            assert info["calculationInput"]["project"] == end["projection"]
            assert info["calculationInput"]["count"]
            bindings.append(
                {
                    "source": {"role": end["role"], "ordinal": end["ordinal"]},
                    "domain": end["domain"],
                    "target": slot["target"],
                    "revision": slot["revision"],
                }
            )

        graph = join(match)
        selection = filtered(gate, 0)
        graph["nodes"].extend(selection["nodes"])
        graph["nodes"].append(
            {
                "key": "summary",
                "port": "total",
                "source": graph["inputs"][1],
                "measures": [{"op": "count", "key": "n"}],
            }
        )
        graph["outputs"].extend(
            [
                {"key": "selected", "source": selection["outputs"][0]["source"]},
                {"key": "left", "source": {"node": "size", "port": "count"}},
                {"key": "right", "source": {"node": "summary", "port": "total"}},
            ]
        )
        only_left = {
            "definition": graph,
            "inputs": bindings[:1],
            "outputs": [{"key": "left"}],
        }
        single = public.call("evaluate", evaluation=only_left, **who)
        assert decode_rows(single["outputs"][0]) == [{"n": 1}]
        joint = {
            "definition": graph,
            "inputs": bindings,
            "outputs": [{"key": o["key"]} for o in graph["outputs"]],
            "combinations": [{"combination": match, "validAt": stamp(50)}],
        }
        denied = public.call("evaluate", evaluation=joint, status=403, **who)
        assert "deliveryRef" not in denied
        joint["combinations"].append({"combination": gate, "validAt": stamp(50)})
        result = public.call("evaluate", evaluation=joint, **who)
        assert {o["key"]: (o["shape"], decode_rows(o)) for o in result["outputs"]} == {
            "result": ("collection", [{"left": "u", "right": "u"}]),
            "selected": ("collection", [{"out": "u"}]),
            "left": ("scalar", [{"n": 1}]),
            "right": ("record", [{"n": 1}]),
        }
        history = public.call(
            "trace",
            direction="backward",
            granularity="member",
            start={
                "target": {"kind": "delivery", "ref": result["deliveryRef"]},
                "scope": {},
            },
            **who,
        )
        (record,) = history["items"]
        assert record["providedMembers"] == 4
        assert {
            o["key"]: [
                (u["operation"], u["grants"]) for u in o.get("combinationUses", [])
            ]
            for o in record["processedOutputs"]
        } == {
            "result": [("join", grants)],
            "selected": [("condition", grants)],
            "left": [],
            "right": [],
        }


def test_batch_identity_resolves_direct_pairs_without_transitive_rights(
    client, inputs, monkeypatch
):
    from suliu.database import Session

    term = c.relation(client, inputs, kind="entity") | {
        "operation": "join",
        "how": "inner",
        "identity": True,
    }
    left, right = (v[0] for v in inputs)
    for end, peer, domain in ((left, right, g.A), (right, left, g.B)):
        g.grant(
            client,
            "submission",
            end["submission"],
            {
                "read": [c.VALUE, c.KEY],
                "project": [c.VALUE],
                "describe": [c.VALUE],
                "disclose": [c.VALUE],
                "recipient": "viewer",
                **identities.permission(peer, positions=(0, 1)),
            },
            domain,
            **c.WHO,
        )

    def pair(i, j):
        return {
            "left": left | {"position": i},
            "right": right | {"position": j},
            "scopeKey": "shared",
        }

    identities.decide(client, pair(0, 0))
    second = identities.decide(client, pair(1, 0))["record"]["decision"]
    # A0、A1 都与 B0 有直接关系，不产生 A0 和 A1 之间的核查权。
    assert (
        identities.trace(
            client, pair(0, 0) | {"right": left | {"position": 1}}, status=403
        )["reason"]
        == "forbidden"
    )
    request = evaluation(term, join(term))
    run(client, request, 404)
    end = identities.decide(client, pair(1, 0), "release", second)["record"]["decision"]
    identities.decide(client, pair(1, 0), previous=end, relation="different")
    identities.decide(client, pair(0, 1), relation="different")
    waiting = identities.decide(client, pair(1, 1), "propose")["record"]["decision"]
    c.permit(client, term)
    assert run(client, request, 422)["reason"] == "unresolved_identity"
    identities.decide(client, pair(1, 1), previous=waiting)

    snapshots = []
    execute = Session.execute

    def observe(tx, sql, *args, **kwargs):
        if "FROM governance.identity_link" in str(sql):
            snapshots.append(args[0])
        return execute(tx, sql, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", observe)
    assert run(client, request)["outputs"][0]["members"] == 2
    # 准入、响应头与正文交接各最多一次集合读取，不按四个候选对往返。
    assert 0 < len(snapshots) <= 3
    assert all(len(params[4]) == len(params[5]) == 2 for params in snapshots)
