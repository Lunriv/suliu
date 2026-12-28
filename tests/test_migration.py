"""03.3 使用公开签发、采用和交付入口，迁移不改写历史。"""

import json
import subprocess
from copy import deepcopy
from pathlib import Path
from uuid import UUID

import pytest

from suliu import datasets, storage

from . import test_adoption as a
from . import test_corrections as c
from . import test_evolution as e
from . import test_governance as g
from . import test_history as h
from . import test_quality as q
from . import test_revision_adoption as r
from .test_lineage import authorize, stop, trace
from .test_registry import issue
from .test_service import get, query

base_db = a.base_db
db = a.db
client = g.client


def signed(api, db, old, descriptor, bind=True):
    revision = e.revision(api, db, old, descriptor)
    g.grant(
        api,
        "revision",
        revision,
        {"actions": ["issue"]},
        token="owner",
        purpose="register",
    )
    issue(api, {"revision": revision}, previous=old)
    if bind:
        g.grant(api, "revision", revision, {"actions": ["bind"]})
    return revision


def migrate(api, x, base, prior, target, status=201, readers=()):
    return a.adopt(
        api,
        x,
        base
        | {
            "modelRevision": target,
            "expectedSelection": prior["selection"],
            "migration": {"content": prior["content"], "readers": readers},
        },
        status=status,
    )


def test_migrate_patch_and_time_views(client, db):
    binding, x, base = c.setup(client, db)
    old = base["modelRevision"]
    rule = {
        "quality": {
            "purpose": "use",
            "predicate": {"path": r.LABEL, "op": "missing"},
            "minimumPercent": 0,
        }
    }
    base = a.change(client, x, base, rule)
    authorize(client)
    g.grant(client, "dataset", x, r.TARGET, token="viewer")
    origin = c.send(
        client,
        binding,
        "append",
        [c.row("A")],
        [c.identity("k")],
        validFrom=h.stamp(0),
        validUntil=h.stamp(100),
    )["submission"]
    r.permit(client, origin, x, "append")
    one = a.adopt(client, x, base, a.part(origin))
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "B"}]],
        [c.identity("k", 2, 1)],
        validFrom=h.stamp(30),
        validUntil=h.stamp(60),
    )["submission"]
    r.permit(client, patch, x, "patch", fields=[["code"]])
    two = r.adopt(client, x, base, one, patch)
    g.grant(client, "content", two["content"], r.TARGET, token="viewer")
    before = h.read(client, x)
    descriptor = deepcopy(c.DESC)
    descriptor["fields"]["items"]["value"]["items"]["maximum"] = "999"
    descriptor["fields"]["code"]["label"] = "renamed"
    new = signed(client, db, old, descriptor)
    assert h.read(client, x)["resolvedInputs"][0]["revision"] == old
    assert migrate(client, x, base, one, new, 409)["reason"] == "selection_conflict"
    assert (
        migrate(client, x, base, two, new, 409, [{"readerRevision": old}])["reason"]
        == "incompatible_input"
    )
    three = migrate(
        client,
        x,
        base,
        two,
        new,
        readers=[{"readerRevision": old, "operations": [{"path": ["code"]}]}],
    )
    assert three["content"] != two["content"]
    assert q.proof(db, three)["rechecked"] == 0
    after = h.read(client, x)
    assert after["result"] == before["result"] == [{"v": "B"}]
    assert after["resolvedInputs"][0]["revision"] == new
    assert (
        h.read(client, x, 40, two["adoptedAt"])["resolvedInputs"][0]["revision"] == old
    )
    assert h.read(client, x, 40)["result"] == after["result"]
    earlier = h.read(client, x, 10)
    assert earlier["result"] == [{"v": "A"}]
    assert earlier["contents"][0]["content"] == one["content"]
    assert earlier["contents"][0]["timeBasis"]["content"] == three["content"]
    for receipt, revision in ((before, old), (earlier, new), (after, new)):
        assert (
            get(client, "deliveries/" + receipt["deliveryRef"], token="viewer")[
                "revision"
            ]
            == revision
        )
    pinned = r.issue(client, two["content"], [["code"]], "content")
    assert query(client, pinned, token="viewer")["resolvedInputs"][0]["revision"] == old
    proof = trace(client, after["deliveryRef"], "delivery")["items"][0]
    (part,) = proof["contributions"]
    assert part["previousContent"] == two["content"]
    assert part["previousModelRevision"] == old and part["contentModelRevision"] == new
    assert part["submission"] == patch
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM storage.member m JOIN storage.representation r ON r.id=m.representation_id WHERE r.content_id=%s",
            (three["content"],),
        ).fetchone() == (0,)
        assert tx.execute(
            "SELECT details->'migration'->>'fromModel' FROM governance.audit WHERE id=%s",
            (three["decision"],),
        ).fetchone() == (old,)
    e.permit(client, old, new)
    impact = e.collect(client, old, new)
    assert x in impact and earlier["deliveryRef"] in impact
    assert x not in e.collect(client, new, old)
    correction = c.send(
        client,
        binding,
        "patch",
        [[{"path": r.LABEL, "remove": True}]],
        [c.identity("k", 3, 2)],
        validFrom=h.stamp(40),
        validUntil=h.stamp(50),
    )["submission"]
    r.permit(client, correction, x, "patch", fields=[r.LABEL])
    four = r.adopt(client, x, base | {"modelRevision": new}, three, correction)
    assert q.proof(db, four)["rechecked"] == 1
    assert h.read(client, x)["result"] == after["result"]
    back = a.adopt(
        client,
        x,
        base | {"content": two["content"], "expectedSelection": four["selection"]},
    )
    assert back["content"] == two["content"]
    assert h.read(client, x)["resolvedInputs"][0]["revision"] == old
    stop(client, patch, {"path": ["code"]})
    query(client, pinned, 403, "viewer")
    assert h.read(client, x, 10)["result"] == [{"v": "A"}]


@pytest.mark.parametrize("change", ["meaning", "narrow", "nested_key", "unit", "shape"])
def test_no_inference_from_matching_samples(client, db, change):
    descriptor = deepcopy(c.DESC)
    descriptor["fields"]["items"]["value"]["items"].update(dimension="length", unit="m")
    descriptor["fields"]["meta"]["value"]["fields"]["label"]["meaning"] = "a"
    binding, old = a.setup(client, db, descriptor)
    x, base = a.create(client, old)
    ref = a.submit(client, binding, [c.row("a")], count=1)["submission"]
    a.permit(client, ref, x, read=c.FIELDS)
    first = a.adopt(client, x, base, a.part(ref))
    fields = descriptor["fields"]
    nested = fields["meta"]["value"]["fields"]
    number = fields["items"]["value"]["items"]
    if change == "meaning":
        nested["label"]["meaning"] = "b"
    elif change == "narrow":
        number["maximum"] = "10"
    elif change == "nested_key":
        nested["other"] = nested.pop("label")
    elif change == "unit":
        number["unit"] = "cm"
    else:
        fields["code"] = {"value": {"type": "boolean"}}
    new = signed(client, db, old, descriptor)
    assert migrate(client, x, base, first, new, 409)["reason"] == "incompatible_input"
    with db.transaction() as tx:
        assert storage.heads(tx, UUID(x))[""].model == UUID(old)
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (1,)


def test_withdrawal_applies_to_migration_and_reselection_without_quality(client, db):
    binding, old = a.setup(client, db)
    x, base = a.create(client, old)
    ref = a.submit_values(client, binding, "abc")
    a.permit(client, ref, x)
    first = a.adopt(client, x, base, a.part(ref))
    new = signed(client, db, old, a.MODEL)
    authorize(client)
    stop(client, first["content"], kind="content")
    migrate(client, x, base, first, new, 404)
    # 独立形成的切面不继承前版的禁令，切回时仍按目标内容核权。
    second = a.adopt(
        client,
        x,
        base | {"expectedSelection": first["selection"]},
        a.part(ref, positions=[1]),
    )
    a.adopt(
        client,
        x,
        base | {"content": first["content"], "expectedSelection": second["selection"]},
        status=404,
    )
    with db.transaction() as tx:
        assert storage.heads(tx, UUID(x))[""].selection == UUID(second["selection"])
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (2,)


def test_conditions_and_stale_adoption(client, db, monkeypatch):
    binding, old = a.setup(client, db)
    x, base = a.create(client, old, rules={"quality": q.TEST})
    ref = a.submit_values(client, binding, "aab")
    a.permit(client, ref, x)
    first = a.adopt(client, x, base, a.part(ref))
    new = signed(client, db, old, a.MODEL | {"key": [["v"]]}, bind=False)
    migrate(client, x, base, first, new, 404)
    g.grant(client, "revision", new, {"actions": ["bind"]})
    assert migrate(client, x, base, first, new, 409)["reason"] == "duplicate_key"
    second = a.adopt(
        client,
        x,
        base | {"expectedSelection": first["selection"]},
        a.part(ref, positions=[0, 2]),
    )
    bad = a.change(client, x, base, {"quality": q.TEST | {"minimumPercent": 100}})
    assert migrate(client, x, bad, second, new, 409)["reason"] == "quality_failed"
    base = a.change(
        client,
        x,
        bad,
        {"quality": q.TEST | {"predicate": {"path": ["v"], "value": "b"}}},
    )
    original = datasets._assess_fixed
    replacement = {}

    def after(*args):
        result = original(*args)
        if args[3].migration:
            replacement.update(
                a.adopt(
                    client,
                    x,
                    base | {"expectedSelection": second["selection"]},
                    a.part(ref, positions=[2, 1]),
                )
            )
        return result

    with monkeypatch.context() as edits:
        edits.setattr(datasets, "_assess_fixed", after)
        assert (
            migrate(client, x, base, second, new, 409)["reason"] == "selection_conflict"
        )
    with db.transaction() as tx:
        assert storage.heads(tx, UUID(x))[""].selection == UUID(
            replacement["selection"]
        )
        assert tx.execute(
            "SELECT count(*) FROM storage.revision WHERE model_revision=%s", (new,)
        ).fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM governance.judgment").fetchone() == (3,)
    final = a.change(client, x, base, {"quality": q.TEST})
    adopted = migrate(client, x, final, replacement, new)
    assert q.proof(db, adopted)["rechecked"] == 2


def test_independent_scope_and_optional_extension(client, db):
    binding, old = a.setup(client, db)
    x, base = a.create(client, old, partitions=["left", "right"])
    ref = a.submit_values(client, binding, "ab")
    a.permit(client, ref, x, disclose=[["v"]], recipient="viewer")
    permissions = r.TARGET | {
        key: [["v"]] for key in ("project", "read", "describe", "disclose")
    }
    g.grant(client, "dataset", x, permissions, token="viewer")
    left = base | {"scopeKey": "left"}
    right = base | {"scopeKey": "right"}
    first = a.adopt(client, x, left, a.part(ref, positions=[0]))
    other = a.adopt(client, x, right, a.part(ref, positions=[1]))
    new = signed(
        client,
        db,
        old,
        a.MODEL
        | {
            "fields": a.MODEL["fields"]
            | {"optional": {"value": {"type": "text"}, "required": False}}
        },
    )
    migrate(client, x, left, first, new)
    found = get(client, "catalog/search", kind="dataset", token="viewer", q="v")
    assert {
        (hit["description"]["scopeKey"], hit["revision"]) for hit in found["items"]
    } == {("left", new), ("right", old)}
    assert not get(
        client, "catalog/search", kind="dataset", token="viewer", q="optional"
    )["items"]
    for scope, expected in (("left", new), ("right", old)):
        spec = get(
            client,
            "capabilities",
            kind="dataset",
            target=x,
            scopeKey=scope,
            token="viewer",
        )
        assert spec["revision"] == expected
        assert "optional" not in str(spec)
    assert (
        get(
            client, "capabilities", kind="dataset", target=x, token="viewer", status=409
        )["reason"]
        == "incompatible_input"
    )
    migrate(client, x, right, other, new)
    assert h.read(client, x, field="v")["result"] == [{"v": "a"}, {"v": "b"}]
    assert (
        get(client, "catalog", kind="dataset", token="viewer")["items"][0]["revision"]
        == new
    )


def test_workbench_label_change(client, db):
    binding, old = a.setup(client, db)
    x, base = a.create(client, old)
    ref = a.submit_values(client, binding, "ab")
    a.permit(client, ref, x)
    first = a.adopt(client, x, base, a.part(ref))
    new = signed(
        client,
        db,
        old,
        a.MODEL | {"fields": {"v": a.MODEL["fields"]["v"] | {"label": "renamed"}}},
    )
    with a.running_server(db.settings, a.service_app) as api:
        run = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/adoption.cjs")],
            input=json.dumps(
                {
                    "base": str(api.base_url).rstrip("/"),
                    "target": x,
                    "model": new,
                    "requirement": base["requirement"],
                    "migration": first | {"readers": [{"readerRevision": old}]},
                }
            ),
            capture_output=True,
            encoding="utf8",
            timeout=60,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        _, _, content, selection = json.loads(run.stdout)
    with db.transaction() as tx:
        head = storage.heads(tx, UUID(x))[""]
        assert (head.model, head.content, head.selection) == (
            UUID(new),
            UUID(content),
            UUID(selection),
        )
        assert tx.execute("SELECT count(*) FROM storage.member").fetchone() == (2,)
