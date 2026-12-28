"""把一轮真实直读与交接的旧列装入 0005 库，再原库升级，核对旧引用与重启读取。"""

from datetime import UTC, datetime
from shutil import copyfile
from uuid import UUID

import psycopg
import pytest
from psycopg import sql

from suliu.api import create_app
from suliu.governance.records import record_restriction
from suliu.migrate import MIGRATIONS, upgrade
from suliu.model.registry import Domain

from . import conftest
from . import test_governance as g
from .test_joint import check_original, first_round
from .test_lineage import authorize, trace
from .test_postgres import running_server
from .test_registry import post
from .test_service import get, known, query, service_app
from .test_sources import register, submit

db = g.db
legacy_db = conftest.postgres


def copy_history(db, legacy_db, *, managed=False):
    # 仅搬运 旧库已有的列，不能依赖新表、新许可或新版的默认值。
    with (
        psycopg.connect(db.settings.database_url.get_secret_value()) as source,
        psycopg.connect(legacy_db) as target,
    ):
        for table in (
            "model.domain",
            "model.definition",
            "model.revision",
            "model.binding",
            "ingestion.source",
            "ingestion.binding",
            "ingestion.submission",
            "ingestion.reconciliation",
            *(("storage.dataset", "storage.revision") if managed else ()),
            "storage.representation",
            "storage.member",
            "governance.grant_record",
            "governance.restriction",
            "governance.audit",
            "service.handoff",
            "service.delivery_input",
            "service.delivery",
            *(
                (
                    "ingestion.source_revision",
                    "ingestion.revision_occurrence",
                    "storage.requirement",
                    "storage.source_part",
                    "governance.judgment",
                    "storage.adoption",
                )
                if managed
                else ()
            ),
        ):
            name = sql.Identifier(*table.split("."))
            columns = target.execute(
                sql.SQL("SELECT * FROM {} LIMIT 0").format(name)
            ).description
            stmt = sql.SQL("COPY {} ({}) ").format(
                name, sql.SQL(",").join(sql.Identifier(c.name) for c in columns)
            )
            with (
                source.cursor().copy(stmt + sql.SQL("TO STDOUT")) as out,
                target.cursor().copy(stmt + sql.SQL("FROM STDIN")) as inp,
            ):
                for row in out:
                    inp.write(row)


def test_upgrade_legacy_history(db, legacy_db, tmp_path):
    original = first_round(db.settings)
    ref = UUID(original["submission"])
    with db.transaction() as tx:
        block = record_restriction(
            tx, g.ctx(), ref, basis="restricted", position=1, path=("tag",)
        )
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT no_confirm CHECK (false) NOT VALID"
        )
    with running_server(db.settings, service_app) as api:
        pending = query(api, known(ref, ("id",)))["deliveryRef"]
    scripts = sorted(MIGRATIONS.glob("*.sql"))
    for f in scripts[:5]:
        copyfile(f, tmp_path / f.name)
    assert len(upgrade(legacy_db, tmp_path)) == 5
    copy_history(db, legacy_db)
    with psycopg.connect(legacy_db) as target:
        target.execute(
            """UPDATE governance.grant_record SET permissions=permissions-'include_in'-'combine_in'-'reference_until'-'copy_until'-'processor'"""
        )
    assert upgrade(legacy_db) == [p.name for p in scripts[5:]]
    assert not upgrade(legacy_db)
    with psycopg.connect(legacy_db) as conn:
        assert conn.execute("SELECT count(*) FROM storage.dataset").fetchone() == (0,)
        assert conn.execute(
            "SELECT member_position FROM governance.restriction WHERE id=%s", (block,)
        ).fetchone() == (1,)
        assert (
            conn.execute(
                "SELECT count(*) FROM governance.audit WHERE result='denied'"
            ).fetchone()[0]
            > 0
        )
    settings = db.settings.model_copy(
        update={"database_url": type(db.settings.database_url)(legacy_db)}
    )
    with running_server(settings, service_app) as api:
        check_original(api, original)
        assert get(api, "deliveries/" + pending)["observation"] == "unconfirmed"
        assert trace(api, ref)["unconfirmed"] == 1
        assert len(query(api, known(ref, ("id",)))["result"]) == 2
        query(api, known(ref, ("id",)), 404, token="viewer")
    with (
        psycopg.connect(legacy_db) as conn,
        pytest.raises(psycopg.errors.CheckViolation),
    ):
        conn.execute("""INSERT INTO governance.restriction
            (organization,domain_key,binding_revision,basis) VALUES ('org','A',1,'invalid')""")
    settings = settings.model_copy(update={"max_members": 12})
    first_delivery = managed_round(settings, original)
    correction_round(settings, original, first_delivery)


EXTRA = Domain("org", "F-72")
PATH = ["envelope", "magnitude"]
DESCRIPTOR = {
    "grain": "sample",
    "ordered": False,
    "fields": {
        "envelope": {
            "value": {
                "type": "object",
                "fields": {
                    "magnitude": {
                        "value": {
                            "type": "decimal",
                            "precision": 14,
                            "scale": 3,
                            "dimension": "length",
                            "unit": "mm",
                            "additive": True,
                        }
                    },
                    "memo": {
                        "required": False,
                        "nullable": True,
                        "value": {"type": "text"},
                    },
                },
            }
        },
        "eligible": {"value": {"type": "boolean"}},
    },
}


def acceptance_app(settings):
    def authority(tx, ctx, old, new):
        if (
            ctx.domain == EXTRA.key
            and ctx.identity == g.identify("admin")
            and ctx.purpose == "manage"
        ):
            return "test-domain-F"
        return g.authority(tx, ctx, old, new)

    return create_app(settings, authenticate=g.identify, grant_authority=authority)


def managed_round(settings, original):
    domain = EXTRA
    use = {"purpose": "use", "domain": domain.key}
    read = {
        "actions": ["list", "verify_delivery"],
        "describe": [PATH],
        "read": [PATH],
        "project": [PATH],
        "disclose": [PATH],
    }
    target = read | {
        "recipient": "viewer",
        "processor": {"subject": "owner", "actor": "owner", "role": "member"},
    }
    with running_server(settings, acceptance_app) as api:
        first = g.setup_source(api, domain, DESCRIPTOR)
        second = register(
            api, {"revision": first["contractRevision"]}, domain, "independent"
        )
        g.grant(
            api,
            "source",
            second["source"],
            {"actions": ["submit"]},
            domain,
            token="owner",
            purpose="send",
        )

        def batch(binding, values):
            return submit(
                api,
                binding,
                [{"envelope": {"magnitude": v}, "eligible": True} for v in values],
                domain,
                count=len(values),
            )["submission"]

        s = batch(first, ["1.125", "2.250", "3.375"])
        t = batch(second, ["2.250", "4.500"])
        g.grant(
            api,
            "submission",
            s,
            read | {"positions": [1], "recipient": "bot"},
            domain,
            token="agent",
        )
        direct = query(api, known(s, tuple(PATH)) | use, token="agent")
        assert direct["result"] == [{"c0": "2.250"}]
        model = direct["resolvedInputs"][0]["revision"]
        g.grant(api, "domain", None, {"actions": ["register_dataset"]}, domain)
        g.grant(api, "revision", model, {"actions": ["bind"]}, domain)
        authorize(api, domain)

        def create(key):
            dataset = post(
                api,
                "datasets",
                use
                | {
                    "namespace": "new",
                    "stableKey": key,
                    "modelRevision": model,
                    "requirements": {},
                },
                domain,
                token="user",
                status=201,
            )
            g.grant(api, "dataset", dataset["dataset"], {"actions": ["adopt"]}, domain)
            g.grant(api, "dataset", dataset["dataset"], target, domain, token="viewer")
            return dataset

        x, y = create("X"), create("Y")
        for ref, targets in ((s, [x["dataset"], y["dataset"]]), (t, [x["dataset"]])):
            p = {"actions": ["process"], "includeIn": targets, "combineIn": targets}
            g.grant(
                api,
                "submission",
                ref,
                p | {"read": [PATH, ["envelope", "memo"], ["eligible"]]},
                domain,
            )
            g.grant(
                api,
                "submission",
                ref,
                p
                | {
                    "read": [PATH, ["eligible"]],
                    "disclose": [PATH],
                    "recipient": "viewer",
                    "internal": [{"path": ["eligible"], "value": True}]
                    if ref == t
                    else [],
                },
                domain,
                token="owner",
            )

        def adopt(dataset, *ranges):
            ref = dataset["dataset"]
            parts = [
                {
                    "role": "sample",
                    "ordinal": i,
                    "submission": source,
                    "positions": positions,
                }
                for i, (source, positions) in enumerate(ranges)
            ]
            result = post(
                api,
                f"datasets/{ref}/adoptions",
                use
                | {
                    "candidate": {
                        "requirement": dataset["requirement"],
                        "expectedSelection": None,
                        "basis": "selected",
                        "modelRevision": model,
                        "parts": parts,
                    }
                },
                domain,
                token="user",
                status=201,
            )
            g.grant(api, "content", result["content"], target, domain, token="viewer")
            return result

        main = adopt(x, (s, [0, 1]), (t, [0, 1]))
        subset = adopt(y, (s, [1]))

        def issue(ref, **kwargs):
            info = get(
                api,
                "capabilities",
                target=ref,
                domain=domain.key,
                token="viewer",
                operation="query",
                **kwargs,
            )
            (op,) = info["operations"]
            assert op["fields"]["project"] == [PATH]
            return use | {
                "inputs": op["inputs"],
                "projection": [{"path": PATH, "key": "c0"}],
            }

        current = issue(x["dataset"], kind="dataset")
        fixed = issue(main["content"], kind="content", dataset=x["dataset"])
        for body in (
            issue(y["dataset"], kind="dataset"),
            issue(subset["content"], kind="content", dataset=y["dataset"]),
        ):
            reply = query(api, body, token="viewer")
            assert (
                reply["result"] == direct["result"]
                and reply["descriptor"] == direct["descriptor"]
            )
        reply = query(api, current, token="viewer")
        assert sorted(r["c0"] for r in reply["result"]) == [
            "1.125",
            "2.250",
            "2.250",
            "4.500",
        ]
        query(api, known(t, tuple(PATH)) | use, 404, "viewer")
    with running_server(settings, acceptance_app) as api:
        check_original(api, original)
        for body in (current, fixed):
            assert (
                len(query(api, body | {"distinct": True}, token="viewer")["result"])
                == 3
            )
        assert (
            get(
                api,
                "deliveries/" + reply["deliveryRef"],
                domain=domain.key,
                token="viewer",
            )["providedMembers"]
            == 4
        )
        assert (
            trace(
                api,
                t,
                scope={"position": 0, "path": ["eligible"]},
                ctx={"domain": domain.key, "purpose": "govern"},
            )["provided"]
            == 3
        )
    return reply


def correction_round(settings, original, first_delivery):
    """同库复用 P1 模型。供应固定在中间修订，重启后再切换、切回、停供。"""
    from . import test_adoption as a
    from . import test_corrections as c
    from . import test_lifecycle as life
    from . import test_releases as rel
    from . import test_revision_adoption as r
    from . import test_supply as supply
    from . import test_supply_stop as exit_check
    from .test_lineage import inventory, stop
    from .test_registry import FLAT_ROW, contract, issue

    with running_server(settings, service_app) as api:
        model = original["model"]
        spec = contract(model) | {"shortKey": "timed"}
        spec["draft"]["body"]["changes"] = c.POLICY | {"writable": [["tag"]]}
        definition = post(api, "definitions", spec, status=201)
        g.grant(
            api,
            "revision",
            definition["revision"],
            {"actions": ["issue", "bind"]},
            token="owner",
            purpose="register",
        )
        issue(api, definition)
        binding = register(api, definition, key="new")
        g.grant(
            api,
            "source",
            binding["source"],
            {"actions": ["submit"]},
            token="owner",
            purpose="send",
        )
        g.grant(api, "domain", None, {"actions": ["register_dataset"]})
        g.grant(api, "revision", model, {"actions": ["bind"]})
        x, base = a.create(api, model)
        fields = [[k] for k in FLAT_ROW]
        g.grant(
            api,
            "dataset",
            x,
            r.TARGET
            | {k: fields for k in ("read", "describe", "project", "disclose")}
            | {
                "actions": [*r.TARGET["actions"], *rel.ACTIONS, "withdraw_release"],
                "releaseRecipients": ["owner"],
            },
            token="viewer",
        )
        g.grant(
            api,
            "dataset",
            x,
            {
                "actions": ["query_supply", "verify_delivery"],
                "recipient": "owner",
                "supply": [
                    {
                        "scopeKey": "main",
                        "port": "dataset",
                        "revision": model,
                        "fields": [["tag"]],
                    }
                ],
            },
            token="owner",
        )

        def permit_source(ref, action, paths):
            r.permit(api, ref, x, action, fields=paths)
            rights = {
                "actions": ["process"],
                "includeIn": [x],
                "combineIn": [x],
                "read": paths,
                "corrections": [action],
            }
            g.grant(api, "submission", ref, rights, token="viewer")
            g.grant(
                api,
                "submission",
                ref,
                rights | {"recipient": "owner", "disclose": [["tag"]]},
                token="owner",
            )

        initial = c.send(
            api, binding, "append", [FLAT_ROW], [c.identity("row")], validFrom=c.DATE
        )["submission"]
        permit_source(initial, "append", fields)
        first = a.adopt(api, x, base, a.part(initial))

        def patch(v, prior, number, start):
            sub = c.send(
                api,
                binding,
                "patch",
                [[{"path": ["tag"], "value": v}]],
                [c.identity("row", number, number - 1)],
                validFrom=start,
            )["submission"]
            permit_source(sub, "patch", [["tag"]])
            return r.adopt(api, x, base, prior, sub), sub

        b, change = patch("b", first, 2, "2025-01-01T00:00:00Z")

        def plan(api, known=None):
            spec = get(
                api,
                "capabilities",
                target=x,
                kind="dataset",
                validAt="2025-01-05T00:00:00Z",
                **({"knownAt": known} if known else {}),
                token="viewer",
                operation="query",
            )
            return {
                "domain": "A",
                "purpose": "use",
                "inputs": spec["operations"][0]["inputs"],
                "projection": [{"path": ["tag"], "key": "v"}],
            }

        sent = query(api, plan(api), token="viewer")
        assert sent["result"] == [{"v": "b"}]
        live = supply.publish(api, x, b["content"])
        request = supply.request(api, x)
        last, _ = patch("a", b, 3, "2025-01-03T00:00:00Z")
    with running_server(settings, acceptance_app) as api:
        check_original(api, original)
        assert (
            get(
                api,
                "deliveries/" + first_delivery["deliveryRef"],
                domain=EXTRA.key,
                token="viewer",
            )["contents"]
            == first_delivery["contents"]
        )
        prior_request = plan(api, b["adoptedAt"])
        historical = query(api, prior_request, token="viewer")
        assert historical["result"] == sent["result"]
        assert query(api, plan(api), token="viewer")["result"] == [{"v": "a"}]
        assert (
            get(api, "deliveries/" + sent["deliveryRef"], token="viewer")["contents"]
            == sent["contents"]
        )
        assert trace(api, sent["deliveryRef"], "delivery")["items"][0]["contents"] == [
            b["content"]
        ]
        supplied = query(api, request, token="owner")
        assert supplied["outputs"][0]["result"] == [{"x0": "b"}]
        first_doc = live["manifest"]["release"]
        s1 = live["selection"]
        second = rel.prepare(api, x, last["content"], s1, supply=supply.WINDOW)[
            "manifest"
        ]["release"]
        # 客户端在响应头到达时断开，不读取选择回执，也不重发写请求。
        with api.stream(
            "POST",
            f"/api/v1/releases/{second}/selections",
            headers={"Authorization": "Bearer viewer"},
            json={
                "domain": "A",
                "purpose": "use",
                "scope": ["definition"],
                "expectedSelection": s1,
                "approval": "refresh",
            },
        ) as response:
            assert response.status_code == 201 and not response.is_stream_consumed

        def recover():
            return get(
                api,
                f"releases/{second}/selections",
                token="viewer",
                scopeKey="main",
                recipient="owner",
                expectedSelection=s1,
                approval="refresh",
            )

        s2 = recover()["selection"]
        assert query(api, supply.request(api, x), token="owner")["outputs"][0][
            "result"
        ] == [{"x0": "a"}]
        back = rel.choose(api, first_doc, s2, "return")
        assert back["number"] == 3 and back["selection"] != s1
        recovered = recover()
        assert (recovered["selection"], recovered["effectiveUntil"]) == (
            s2,
            back["effectiveAt"],
        )
        with psycopg.connect(settings.database_url.get_secret_value()) as conn:
            assert conn.execute(
                "SELECT id FROM service.selection WHERE target_id=%s ORDER BY number",
                (x,),
            ).fetchall() == [(UUID(ref),) for ref in (s1, s2, back["selection"])]
        query(api, request, 409, "owner")
        final_request = supply.request(api, x)
        exit_check.stop(api, first_doc, back["selection"])
        query(api, final_request, 404, "owner")
        assert query(api, plan(api), token="viewer")["result"] == [{"v": "a"}]
        life.officer(api)
        order = stop(api, change)
        assert {i["deliveryRef"] for i in inventory(api, order)["items"]} == {
            sent["deliveryRef"],
            supplied["deliveryRef"],
            historical["deliveryRef"],
        }
        assert inventory(api, order)["pendingExternal"] == 3
        assert life.verify(
            api,
            order,
            {
                "kind": "external",
                "holder": "owner",
                "delivery": supplied["deliveryRef"],
                "outcome": "erased",
                "evidence": "verified-copy",
                "observedAt": datetime.now(UTC).isoformat(),
            },
        )["verified"]
    with running_server(settings, acceptance_app) as api:
        check_original(api, original)
        assert inventory(api, order)["pendingExternal"] == 2
        assert (
            get(api, "deliveries/" + supplied["deliveryRef"], token="owner")[
                "supplySelection"
            ]
            == s1
        )
        query(api, prior_request, 403, "viewer")
        assert query(api, plan(api), token="viewer")["result"] == [{"v": "a"}]
        print(
            "supply history",
            original["delivery"],
            first_delivery["deliveryRef"],
            sent["deliveryRef"],
            s1,
            s2,
            back["selection"],
            supplied["deliveryRef"],
            order["withdrawalRef"],
        )
