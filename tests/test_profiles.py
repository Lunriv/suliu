"""画像沿用真实授权、取数、交付与计量路径。"""

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from suliu import storage
from suliu.computation import engine
from suliu.model.registry import resolve_model

from . import test_adoption as adoption
from . import test_analytics as a
from . import test_analytics_exploration as x
from . import test_analytics_virtual as virtual
from . import test_governance as g
from .test_analytics_results import result_input
from .test_calculations import request_for
from .test_managed import PROCESSOR
from .test_materializations import later
from .test_retrieval import TEXT, access, call, load
from .test_service import get
from .test_target_capabilities import options

client = a.client
db = a.db


def budget(client, amount=50):
    observations = x.budget(client, "observations", amount, concurrency=1)
    evaluations = x.budget(client, "evaluations", 20, concurrency=1)
    return observations, evaluations


def profile(client, item, status=200, **params):
    return call(client, "profiles", {"inputs": [item], **params}, status)


def test_profile_exact_nullable_and_length_only(client, db, monkeypatch):
    binding = a.numeric_source(
        client,
        actions=x.ACTIONS,
        fields={"payload": TEXT, "secret": TEXT, "group": a.GROUP, "at": a.TIME},
    )
    paths = [[k] for k in ("x", "id", "payload", "group", "at")]
    rows = [
        {
            "id": 1,
            "x": "9007199254740993.001",
            "group": "a",
            "at": "2026-01-01T00:00:00Z",
        },
        {
            "id": 2,
            "x": "-9007199254740992.999",
            "group": "b",
            "at": "2026-01-01T08:00:00+08:00",
        },
        {"id": 3, "x": "0", "group": "b"},
        {"id": 4, "group": "a"},
        {"id": 5, "x": None, "group": "c"},
    ]
    item, _ = load(
        client,
        binding,
        [r | {"payload": "测试文字", "secret": "unavailable"} for r in rows],
        access(paths),
    )
    offer = options(client, target=item["target"]["ref"], operation="profile")[
        "profile"
    ]
    assert offer["bindings"] == [{"operationId": "profileData"}]
    assert offer["constraints"]["explicitPaths"] == [["payload"]]
    assert sorted(offer["constraints"]["paths"]) == sorted(paths)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "read_rows", x.forbid_read)
        assert profile(client, item)["reason"] == "budget_missing"
    meter, _ = budget(client)
    report = profile(client, item, paths=paths)
    view = report["current"]
    assert "unavailable" not in str(report) and "测试文字" not in str(report)
    assert "secret" not in str(report) and "signatures" not in str(report)
    assert view["members"] == 5 and not view["reused"] and report["questions"] == []
    by = {v["path"][0]: v for v in view["fields"]}
    assert by["x"]["meanFraction"] == {"numerator": "1", "denominator": "1500"}
    assert by["x"]["unit"] == "m"
    assert [by["x"][k] for k in ("present", "nulls", "missing")] == [3, 1, 1]
    assert by["id"]["kind"] == "presence" and "mean" not in by["id"]
    assert by["payload"]["mean"] == "4"
    assert by["at"]["distinct"] == 1 and by["group"]["distinct"] == 3
    with monkeypatch.context() as patch:
        patch.setattr(storage, "read_rows", x.forbid_read)
        again = profile(client, item, paths=list(reversed(paths)), maxCandidates=1)
    assert again["current"] == view | {"reused": True}
    assert again["deliveryRef"] != report["deliveryRef"] and again["workRefs"] == []
    assert again["cost"] == {"observations": 0, "evaluations": 0}
    assert get(client, "budgets/" + meter)["settled"] == "5"
    assert get(client, "deliveries/" + again["deliveryRef"])["processing"] == "profile"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM analytics.claim").fetchone()[0] == 0
        assert (
            tx.execute(
                "SELECT count(*) FROM analytics.exploration WHERE state='observed'"
            ).fetchone()[0]
            == 1
        )


def test_profile_change_drives_bounded_exploration_and_reuses_prior(
    client, monkeypatch
):
    binding = a.numeric_source(client, actions=x.ACTIONS)
    prior, _ = a.batch(client, binding, 1, [1, 2, 2, 5])
    current, right = a.batch(client, binding, 1, [1, 1, 3, 5])
    obs, evals = budget(client)
    first = profile(client, prior, paths=[["x"]])
    answer = profile(client, current, reference=prior, paths=[["x"]])
    assert answer["reference"] == first["current"] | {"reused": True}
    assert (
        answer["current"]["fields"][0]["mean"]
        == answer["reference"]["fields"][0]["mean"]
    )
    assert answer["questions"] == [
        {
            "path": ["x"],
            "kind": "measure",
            "reason": "distribution_changed",
            "check": "describe",
        }
    ]
    assert answer["cost"] == {"observations": 4, "evaluations": 1}
    assert get(client, "budgets/" + obs)["settled"] == "8"
    assert get(client, "budgets/" + evals)["settled"] == "2"
    args = {
        "paths": [answer["questions"][0]["path"]],
        "reference": answer["reference"]["input"],
    }
    start = answer["current"]["input"]
    result = x.explore(client, start, **args)
    assert result["state"] == "observed" and "validation" not in result
    with monkeypatch.context() as patch:
        patch.setattr(storage, "read_rows", x.forbid_read)
        assert profile(client, start, **args)["cost"]["observations"] == 0
        assert x.explore(client, start, **args)["reason"] == "no_new_evidence"
        g.change(client, right, None)
        profile(client, start, status=404, **args)


def test_profile_reuses_live_materialization_without_running_producer(
    client, monkeypatch
):
    binding = a.numeric_source(client, actions=[*x.ACTIONS, "evaluate", "retain"])
    item, right = a.batch(client, binding, 1, [10, 12, 14])
    spec = request_for(item["target"]["ref"], "x")
    spec["outputs"] = [{"key": "x", "mode": "reference", "expiresAt": later()}]
    ref = call(client, "evaluations", {"evaluation": spec})["outputs"][0]["resultRef"]
    budget(client)
    target = result_input(ref)
    assert options(client, resultRef=ref)["profile"]["inputs"] == [target]
    monkeypatch.setattr(engine, "execute", x.forbid_read)
    answer = profile(client, target)
    assert answer["current"]["fields"][0]["mean"] == "12"
    monkeypatch.setattr(storage, "read_rows", x.forbid_read)
    assert profile(client, target)["current"] == answer["current"] | {"reused": True}
    g.change(client, right, None)
    profile(client, target, status=404)


def test_previously_profiled_material_cannot_independently_confirm(client):
    binding = a.numeric_source(client, actions=x.ACTIONS)
    initial, _ = a.batch(client, binding, 1, [1, 2, 2, 10, 11])
    seen, _ = a.batch(client, binding, 6, [3, 4, 5])
    budget(client)
    profile(client, seen, paths=[["x"]])
    result = x.explore(client, initial, confirmation=seen)
    check = result["validation"]
    assert check["verdict"] == "inconclusive" and check["independentWindows"] == 0
    assert check["independence"] == "unproven"


def test_profile_budget_bridge_limits_simultaneous_and_partial_work(client, db):
    binding = a.numeric_source(client, actions=x.ACTIONS)
    current, _ = a.batch(client, binding, 1, [1, 2])
    prior, _ = a.batch(client, binding, 1, [2, 3])
    rows, units = budget(client, 2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = list(pool.map(lambda _: profile(client, current), range(2)))
    assert sum(r["cost"]["observations"] for r in requests) == 2
    assert any(r["state"] == "observed" for r in requests)
    blocked = profile(client, current, reference=prior)
    assert blocked["reason"] == "budget_exhausted" and "deliveryRef" not in blocked
    call(
        client,
        f"budgets/{rows}/changes",
        {
            "expectedRevision": 1,
            "ceiling": "4",
            "maxConcurrency": 1,
            "basis": "new allocation",
        },
    )
    done = profile(client, current, reference=prior)
    assert done["current"]["reused"] and not done["reference"]["reused"]
    assert done["cost"] == {"observations": 2, "evaluations": 1}
    assert get(client, "budgets/" + rows)["settled"] == "4"
    assert get(client, "budgets/" + units)["settled"] == "2"
    with db.transaction() as tx:
        assert (
            tx.execute(
                "SELECT count(*) FROM analytics.exploration WHERE state='observed'"
            ).fetchone()[0]
            == 2
        )


def setup_profile_dataset(
    client, db, *, series=(("10", "15"), ("12", "35")), scope=None
):
    binding = a.source(
        client, {"v": a.AMOUNT}, [*x.ACTIONS, "register_dataset", "trace"]
    )
    with db.transaction() as tx:
        revision = str(
            resolve_model(tx, g.A, revision=UUID(binding["contractRevision"])).revision
        )
    g.grant(client, "revision", revision, {"actions": ["bind", "compare"]})
    registered = call(
        client,
        "datasets",
        {
            "namespace": "generic",
            "stableKey": "series",
            "modelRevision": revision,
            "scope": ["definition"],
            "requirements": {},
            "partitions": [scope] if scope else [],
        },
        201,
    )
    dataset = registered["dataset"]
    g.grant(
        client,
        "dataset",
        dataset,
        access([["v"]])
        | {
            "actions": ["adopt", "verify_delivery", "verify_quality"],
            "processor": PROCESSOR,
        },
    )
    selection = None
    selections = []
    for values in series:
        source = adoption.submit_values(client, binding, values)
        adoption.permit(client, source, dataset)
        right = g.grant(
            client,
            "submission",
            source,
            {
                "actions": ["process"],
                "read": [["v"]],
                "disclose": [["v"]],
                "includeIn": [dataset],
                "combineIn": [dataset],
                "recipient": "user",
            },
            token="owner",
        )["grant"]
        selection = adoption.adopt(
            client,
            dataset,
            {
                "requirement": registered["requirement"],
                "modelRevision": revision,
                "expectedSelection": selection,
                **({"scopeKey": scope} if scope else {}),
                "basis": "confirmed",
            },
            adoption.part(source),
        )["selection"]
        selections.append(selection)
    return dataset, right, selections


def test_dataset_change_reuses_fixed_profiles_and_checks_processing(
    client, db, monkeypatch
):
    dataset, right, choices = setup_profile_dataset(client, db)
    delta = get(client, f"datasets/{dataset}/changes")

    assert choices == [delta[role]["selection"] for role in ("previous", "current")]

    def point(label):
        at = delta[label]
        return {
            "role": "dataset",
            "ordinal": 0,
            "target": {
                "kind": "dataset",
                "ref": dataset,
                "knownAt": at["adoptedAt"],
                "selections": [at["selection"]],
            },
            "revision": at["modelRevision"],
        }

    current, prior = point("current"), point("previous")
    budget(client)
    answer = profile(client, current, reference=prior)
    assert answer["cost"] == {"observations": 4, "evaluations": 2}
    assert answer["questions"][0]["reason"] == "range_changed"
    assert (
        answer["current"]["input"] == current and answer["reference"]["input"] == prior
    )
    with monkeypatch.context() as patch:
        patch.setattr(storage, "read_rows", x.forbid_read)
        same = profile(client, current, reference=prior)
        assert same["cost"]["observations"] == 0
        assert get(client, "deliveries/" + same["deliveryRef"])["providedMembers"] == 2
    assert (
        x.explore(
            client, current, reference=prior, paths=[answer["questions"][0]["path"]]
        )["state"]
        == "observed"
    )
    g.change(client, right, None)
    blocked = profile(client, current, reference=prior)
    assert blocked["state"] == "stopped" and blocked["reason"] == "no_eligible_fields"
    assert "current" not in blocked and "deliveryRef" not in blocked
    assert blocked["cost"] == {"observations": 0, "evaluations": 0}
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.handoff WHERE query_basis->>'processing'='profile'"
        ).fetchone() == (2,)
        for response, reads in ((answer, True), (same, False)):
            inputs = tx.execute(
                """SELECT input_scope->'physical',input_scope->'readPositions'
                   FROM service.delivery_input WHERE delivery_id=%s""",
                (response["deliveryRef"],),
            ).fetchall()
            assert len(inputs) == 2
            assert all(
                bool(physical) == reads and positions == [0, 1]
                for physical, positions in inputs
            )


def test_profile_filter_and_description_changes_recheck_visible_members(
    client, db, monkeypatch
):
    binding = a.numeric_source(client, actions=x.ACTIONS, fields={"gate": TEXT})

    def permit(key):
        return access([["x"]]) | {
            "read": [["x"], ["gate"]],
            "internal": [{"path": ["gate"], "value": key}],
        }

    item, right = load(
        client,
        binding,
        [
            {"id": 1, "x": "10", "gate": "a"},
            {"id": 2, "x": "96", "gate": "b"},
            {"id": 3, "x": "20", "gate": "a"},
        ],
        permit("a"),
    )
    budget(client)
    first = profile(client, item)
    assert first["current"]["fields"][0]["mean"] == "15"
    with monkeypatch.context() as patch:
        patch.setattr(storage, "read_rows", x.forbid_read)
        same = profile(client, item)
    assert "gate" not in str(same) and same["current"]["reused"]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT input_scope->'readPositions' FROM service.delivery_input WHERE delivery_id=%s",
            (same["deliveryRef"],),
        ).fetchone() == ([0, 2],)
    assert g.change(client, right, permit("b"), status=422)["reason"] == "not_narrower"
    g.change(client, right, None)
    g.grant(client, "submission", item["target"]["ref"], permit("b"))
    changed = profile(client, item)
    assert (
        not changed["current"]["reused"]
        and changed["current"]["fields"][0]["mean"] == "96"
    )
    with db.transaction() as tx:
        restriction = g.record_restriction(
            tx,
            g.ctx(),
            UUID(item["target"]["ref"]),
            basis="restricted",
            subject="user",
            purpose="use",
            action="describe",
            path=("x",),
        )
    monkeypatch.setattr(storage, "read_rows", x.forbid_read)
    a.analyze(client, item, status=404)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM governance.audit WHERE restriction_id=%s AND result='denied'",
            (restriction,),
        ).fetchone() == (1,)
    assert profile(client, item, status=404)["reason"] == "not_found"


def test_profile_partial_charge_resumes_only_the_missing_slice(client, db):
    binding = a.numeric_source(client, actions=x.ACTIONS)
    current, _ = a.batch(client, binding, 1, [1, 2])
    prior, _ = a.batch(client, binding, 1, [3, 4, 5])
    rows, _ = budget(client, 3)
    partial = profile(client, current, reference=prior)
    assert (
        partial["state"] == "deferred"
        and "deliveryRef" not in partial
        and "current" not in partial
    )
    assert partial["cost"] == {"observations": 2, "evaluations": 1}
    call(
        client,
        f"budgets/{rows}/changes",
        {
            "expectedRevision": 1,
            "ceiling": "5",
            "maxConcurrency": 1,
            "basis": "new allocation",
        },
    )
    complete = profile(client, current, reference=prior)
    assert partial["workRefs"] == [complete["current"]["workRef"]]
    assert complete["workRefs"] == [complete["reference"]["workRef"]]
    assert complete["cost"] == {"observations": 3, "evaluations": 1}
    assert get(client, "budgets/" + rows)["settled"] == "5"


def test_virtual_profile_stops_before_expanding_unknown_shape(client, db, monkeypatch):
    current, *_ = virtual.virtual(client, db)
    monkeypatch.setattr(engine, "execute", x.forbid_read)
    result = profile(client, current)
    assert result["reason"] == "materialized_slice_required"
    assert result["cost"]["observations"] == 0 and "deliveryRef" not in result
