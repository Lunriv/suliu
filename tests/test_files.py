"""F1–F4 使用隔离的真实版本桶和 PostgreSQL，按公开请求核查原件、交接和退出。"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from threading import Event

import psycopg
import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from suliu import storage
from suliu.api import create_app
from suliu.config import FileSettings
from suliu.database import Database
from suliu.objects import ObjectUnavailable, Originals, Volume
from suliu.recovery import reconcile_restored

from . import test_adoption as a
from . import test_governance as g
from . import test_lifecycle as life
from . import test_lineage as line
from . import test_supply as supply
from . import test_supply_stop as stop
from .test_service import AUTH, get, known, query, service_app
from .test_sources import receipt

base_db = a.base_db
db = a.db
FIELDS = [["v"]]
READ = {
    "read": FIELDS,
    "describe": FIELDS,
    "project": FIELDS,
    "disclose": FIELDS,
    "recipient": "user",
    "actions": ["verify_delivery", "receipt", "export"],
}


@pytest.fixture
def file_app(db):
    if not os.environ.get("SULIU_TEST_FILES"):
        pytest.skip("需配置独立的 SULIU_TEST_FILES 版本桶")
    files = FileSettings.model_validate_json(os.environ["SULIU_TEST_FILES"])
    if os.environ.get("SULIU_FILES"):
        live = FileSettings.model_validate_json(os.environ["SULIU_FILES"])
        assert files.binding != live.binding and (files.endpoint, files.bucket) != (
            live.endpoint,
            live.bucket,
        )
    db.settings = db.settings.model_copy(
        update={"files": files, "max_response_bytes": 32768}
    )
    app = service_app(db.settings)
    yield app
    with db.transaction() as tx:
        ids = tx.execute(
            "SELECT id FROM storage.original WHERE removed_by IS NULL"
        ).fetchall()
    for (ref,) in ids:
        app.state.originals.discard(ref)


@pytest.fixture
def api(file_app):
    with TestClient(file_app) as client:
        yield client


def source(api, db):
    binding, version = a.setup(api, db)
    ref = binding["source"]
    g.grant(api, "source", ref, {"actions": ["submit", "submit_file"]}, purpose="send")
    return ref, version


def encode(groups):
    manifest = {
        "domain": "A",
        "scope": ["batch"],
        "purpose": "send",
        "bindingRevision": 1,
        "expectedCount": sum(map(len, groups)),
        "submissionKey": "fixed",
        "volumes": [],
    }
    parts = []
    for n, group in enumerate(groups):
        data = json.dumps(group, ensure_ascii=False).encode()
        manifest["volumes"].append(
            {
                "number": n,
                "size": len(data),
                "members": len(group),
                "mediaType": "application/json",
                "sha256": sha256(data).hexdigest(),
            }
        )
        parts.append((f"volume-{n}", (f"{n}.json", data, "application/json")))
    return manifest, parts


def send(api, src, manifest, parts, status=201, token="user"):
    reply = api.post(
        f"/api/v1/sources/{src}/submissions",
        headers={"Authorization": "Bearer " + token},
        data={"manifest": json.dumps(manifest)},
        files=parts,
    )
    assert reply.status_code == status, reply.text
    return reply.json()


def upload(api, db):
    src, revision = source(api, db)
    m, files = encode([[{"v": "甲"}, {"v": "乙"}], [{"v": "丙"}]])
    sub = send(api, src, m, files)
    g.grant(api, "submission", sub["submission"], READ)
    return sub, revision


def request(
    api,
    body,
    *,
    resume=None,
    status=200,
    token="user",
    width=1,
    media="application/json",
    accept="application/json",
):
    reply = api.post(
        "/api/v1/deliveries",
        json={
            "query": body,
            "mediaType": media,
            "volumeMembers": width,
            "resume": resume,
        },
        headers={"Authorization": "Bearer " + token, "Accept": accept},
    )
    assert reply.status_code == status, reply.text
    if status == 200:
        assert sha256(reply.content).hexdigest() == reply.headers["X-Volume-SHA256"]
        assert reply.headers["X-Delivery-Ref"] == reply.json()["deliveryRef"]
        assert reply.headers["Content-Disposition"].startswith("attachment;")
    return reply.json()


def resume(ref, number, *confirmed):
    return {"deliveryRef": ref, "number": number, "confirmed": confirmed}


def test_f1_acceptance_and_versioned_original(api, db, monkeypatch):
    src, _ = source(api, db)
    spec = api.get("/openapi.json").json()["paths"]
    assert (
        "multipart/form-data"
        in spec["/api/v1/sources/{id}/submissions"]["post"]["requestBody"]["content"]
    )
    op = get(api, "capabilities", purpose="send", operation="submit")["operations"][0]
    assert op["constraints"]["upload"] == "multipart/form-data"
    m, parts = encode([[{"v": "甲"}], [{"v": "001.2300"}]])
    store = api.app.state.originals
    send(api, src, m, parts, 404, token="owner")
    # 未受理的候选不进入读取、正式采用或血缘。
    from suliu import ingestion

    def refuse(*args):
        with db.transaction() as tx:
            assert tx.execute(
                "SELECT count(*) FROM storage.original WHERE representation_id IS NULL"
            ).fetchone() == (2,)
            assert tx.execute(
                "SELECT count(*) FROM ingestion.submission"
            ).fetchone() == (0,)
        raise ingestion.IntakeError("binding_conflict")

    with monkeypatch.context() as patch:
        patch.setattr(ingestion, "accept_submission", refuse)
        send(api, src, m, parts, 409)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.original").fetchone() == (0,)
    sub = send(api, src, m, parts)
    ref = sub["submission"]
    g.grant(api, "submission", ref, READ)
    g.grant(api, "submission", ref, {"actions": ["receipt"]}, purpose="send")
    assert send(api, src, m, parts, 200) == sub
    alternate = encode([[{"v": "甲"}, {"v": "001.2300"}]])
    assert send(api, src, *alternate, 409)["reason"] == "submission_conflict"
    originals = receipt(api, sub, token="user")["originals"]
    assert [r["start"] for r in originals] == [0, 1]
    assert store.bucket not in str(originals)
    for meta, (_, (_, data, _)) in zip(originals, parts, strict=True):
        rid = meta["representation"]
        with db.transaction() as tx:
            version, active = tx.execute(
                "SELECT o.version,r.active FROM storage.original o JOIN storage.representation r ON r.id=o.representation_id WHERE o.id=%s",
                (rid,),
            ).fetchone()
            assert version and not active
            assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (
                0,
            )
        raw = store.client.get_object(
            store.bucket, "originals/" + rid, version_id=version
        )
        try:
            assert raw.read() == data
        finally:
            raw.close()
            raw.release_conn()
        assert sha256(data).hexdigest() == meta["sha256"]
    assert query(api, known(ref, ("v",)))["result"] == [
        {"c0": "甲"},
        {"c0": "001.2300"},
    ]


def test_cleanup_cannot_discard_an_uncommitted_binding(api, db, monkeypatch):
    src, _ = source(api, db)
    store = api.app.state.originals
    bind = storage.bind_originals
    cleanup = Database(db.settings.model_copy(update={"statement_timeout_ms": 250}))

    def before_commit(tx, submission, refs, volumes, versions):
        bind(tx, submission, refs, volumes, versions)
        # 另一连接尚不知道受理结果。等待超时也不允许先删除对象。
        with pytest.raises(psycopg.errors.QueryCanceled):
            storage.discard_candidates(cleanup, store, refs)

    monkeypatch.setattr(storage, "bind_originals", before_commit)
    sub = send(api, src, *encode([[{"v": "kept"}]]))
    with db.transaction() as tx:
        ref, version, size, digest = tx.execute(
            """SELECT o.id, o.version, r.payload_bytes, encode(r.digest,'hex')
               FROM storage.original o JOIN storage.representation r ON r.id=o.representation_id
               WHERE r.submission_id=%s""",
            (sub["submission"],),
        ).fetchone()
    storage.discard_candidates(db, store, [ref])
    store.verify(ref, version, size, digest)


def test_cleanup_only_discards_unbound_candidates_for_matching_store(api, db):
    src, _ = source(api, db)
    manifest, parts = encode([[{"v": "kept"}]])
    send(api, src, manifest, parts)
    original = api.app.state.originals
    # 两个逻辑存储共用测试桶，错误选中的键会真的被移除。
    current = Originals(
        db.settings.files.model_copy(update={"store_id": original.binding[0] + "-next"})
    )
    volume = Volume(parts[0][1][1], manifest["volumes"][0]["sha256"], 1)
    with db.transaction() as tx:
        bound, version, decision = tx.execute(
            "SELECT id,version,prepared_by FROM storage.original"
        ).fetchone()
        (old,) = storage.reserve_originals(tx, decision, original, [volume])
        (new,) = storage.reserve_originals(tx, decision, current, [volume])
    old_version = original.put(old, volume)
    new_version = current.put(new, volume)

    refs = [old, new, bound]
    storage.discard_candidates(db, current, refs)
    current.verify_absent(new, new_version)
    original.verify(old, old_version, len(volume.data), volume.digest)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT id FROM storage.original WHERE representation_id IS NULL"
        ).fetchall() == [(old,)]

    storage.discard_candidates(db, original, refs)
    original.verify_absent(old, old_version)
    original.verify(bound, version, len(volume.data), volume.digest)
    with db.transaction() as tx:
        assert tx.execute("SELECT id FROM storage.original").fetchall() == [(bound,)]


def test_f2_manifest_and_types(api, db):
    src, _ = source(api, db)
    m, parts = encode([[{"v": "x"}], [{"v": "y"}]])
    assert send(api, src, m, parts[:1], 422)["reason"] == "incomplete_volumes"
    assert send(api, src, m, parts + parts[:1], 422)["reason"] == "duplicate_volume"
    send(api, src, m | {"expectedCount": 3}, parts, 422)
    send(api, src, m | {"volumes": list(reversed(m["volumes"]))}, parts, 422)
    send(api, src, m, [("volume-0", ("x", b"[]", "text/csv")), parts[1]], 415)
    for name, value in [
        ("sha256", "f" * 64),
        ("size", 1),
        ("members", 7),
        ("mediaType", "text/csv"),
    ]:
        send(
            api,
            src,
            m | {"volumes": [m["volumes"][0] | {name: value}, m["volumes"][1]]},
            parts,
            422,
        )
    send(api, src, *encode([[{"v": 1.23}]]), 422)
    send(api, src, *encode([[{"v": "0" * 25000}]]), 413)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.submission").fetchone() == (
            0,
        )
    body = known(send(api, src, m, parts)["submission"], ("v",))
    request(api, body, media="text/csv", status=422)
    request(api, body, accept="text/csv", status=406)
    assert (
        api.post(
            "/api/v1/deliveries",
            headers=AUTH | {"Content-Type": "text/plain"},
            content=b"x",
        ).status_code
        == 415
    )
    with TestClient(
        create_app(
            db.settings.model_copy(update={"files": None}),
            authenticate=g.identify,
            grant_authority=g.authority,
        )
    ) as disabled:
        # 关闭文件通道后仍能领取计算结果和订阅快照，不能发布或接受文件下载契约。
        public = disabled.get("/openapi.json").json()
        claim = public["paths"]["/api/v1/deliveries"]["post"]
        assert claim["operationId"] == "takeResult"
        assert "Download" not in public["components"]["schemas"]
        assert "X-Volume-SHA256" not in str(claim)
        request(disabled, body, status=422)
        send(disabled, src, m, parts, 415)
        assert "multipart" not in str(get(disabled, "capabilities", purpose="send"))


def test_f2_replacement_requires_all_volumes(api, db):
    from datetime import timedelta

    from . import test_corrections as corrections
    from . import test_revision_adoption as revisions
    from .test_registry import post

    binding, target, base = corrections.setup(api, db)
    first = corrections.send(
        api, binding, "append", [corrections.row("a")], [corrections.identity("a")]
    )
    revisions.permit(api, first["submission"], target, "append")
    adopted = revisions.adopt(api, target, base, None, first["submission"])
    g.grant(api, "dataset", target, revisions.TARGET, token="viewer")
    body = revisions.issue(api, target, [["code"]])
    now = datetime.now(UTC)
    post(
        api,
        "grants",
        {
            "purpose": "manage",
            "expectedRevision": None,
            "grant": {
                "subject": "user",
                "actor": "user",
                "role": "member",
                "purpose": "send",
                "target": {
                    "kind": "source",
                    "ref": binding["source"],
                    "binding": binding["bindingRevision"],
                },
                "permissions": {"actions": ["submit", "submit_file"]},
                "validFrom": (now - timedelta(minutes=1)).isoformat(),
                "validUntil": (now + timedelta(hours=1)).isoformat(),
            },
        },
        token="admin",
        status=201,
    )
    manifest, parts = encode([[corrections.row("b")], [corrections.row("c")]])
    manifest.update(
        bindingRevision=binding["bindingRevision"],
        change={
            "generation": "first",
            "action": "replace",
            "complete": True,
            "validFrom": corrections.DATE,
            "references": [corrections.identity("b"), corrections.identity("c")],
        },
    )
    assert (
        send(api, binding["source"], manifest, parts[:1], 422)["reason"]
        == "incomplete_volumes"
    )
    assert query(api, body, token="viewer")["result"] == [{"v0": "a"}]
    accepted = send(api, binding["source"], manifest, parts)["submission"]
    assert query(api, body, token="viewer")["result"] == [{"v0": "a"}]
    revisions.permit(api, accepted, target, "replace")
    result = revisions.adopt(api, target, base, adopted, accepted)
    assert result["memberCount"] == 2
    assert query(api, body, 409, token="viewer")["reason"] == "selection_conflict"
    body = revisions.issue(api, target, [["code"]])
    assert sorted(r["v0"] for r in query(api, body, token="viewer")["result"]) == [
        "b",
        "c",
    ]


def test_submit_file_restriction_during_upload(api, db, monkeypatch):
    from uuid import UUID

    from .test_sources import submit

    src, _ = source(api, db)
    store = api.app.state.originals
    put = store.put
    written = []

    def restrict(ref, volume):
        version = put(ref, volume)
        written.append(ref)
        with db.transaction() as tx:
            g.record_restriction(
                tx,
                g.ctx("admin", purpose="manage"),
                None,
                source=UUID(src),
                binding=1,
                action="submit_file",
                subject="user",
                purpose="send",
                basis="file intake closed",
            )
        return version

    monkeypatch.setattr(store, "put", restrict)
    manifest, parts = encode([[{"v": "a"}]])
    send(api, src, manifest, parts, 404)
    op = get(api, "capabilities", purpose="send", operation="submit")["operations"][0]
    assert "upload" not in op.get("constraints", {})
    send(api, src, manifest, parts, 404)
    assert len(written) == 1
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.original").fetchone() == (0,)
    assert submit(
        api, {"source": src, "bindingRevision": 1}, [{"v": "a"}], count=1, token="user"
    )["submission"]


def test_file_discovery_requires_the_mounted_download_and_receipt(api, db):
    from suliu.service_api import service_routes

    sub, _ = upload(api, db)
    for hidden in ("downloadFile", "verifyDelivery"):
        routes = service_routes(files=True)
        for route in routes.routes:
            if route.operation_id == hidden:
                route.include_in_schema = False
        app = create_app(db.settings, authenticate=g.identify, routes=[routes])
        with TestClient(app) as reader:
            spec = get(
                reader, "capabilities", target=sub["submission"], operation="query"
            )
            (offer,) = spec["operations"]
            ids = {binding["operationId"] for binding in offer["bindings"]}
            constraints = offer["constraints"]
            assert "query" in ids
            assert "resumeView" not in constraints
            if hidden == "downloadFile":
                assert "downloadFile" not in ids
                assert not {"fileFormat", "resume", "volumeUnit"} & constraints.keys()
            else:
                assert "downloadFile" in ids
                assert constraints["volumeUnit"] == "single"
                assert constraints["resume"] == "unavailable"


def test_export_prohibition_and_single_volume_discovery(api, db):
    from uuid import UUID

    sub, _ = upload(api, db)
    ref = sub["submission"]
    body = known(ref, ("v",))
    d = request(api, body)["deliveryRef"]
    with db.transaction() as tx:
        g.record_restriction(
            tx,
            g.ctx("admin", purpose="manage"),
            UUID(ref),
            subject="user",
            purpose="use",
            basis="no file",
            action="export",
        )
    assert "downloadFile" not in str(get(api, "capabilities", target=ref))
    assert query(api, body)["result"]
    for boundary in (None, resume(d, 1, 0), resume(d, 1, 2)):
        request(api, body, resume=boundary, status=403)
    g.grant(
        api,
        "submission",
        ref,
        READ | {"recipient": "viewer", "actions": ["export"]},
        token="viewer",
    )
    spec = get(api, "capabilities", token="viewer", target=ref, operation="query")
    assert spec["operations"][0]["constraints"]["resume"] == "unavailable"
    assert len(request(api, body, token="viewer", width=None)["result"]) == 3
    request(api, body, token="viewer", status=404)


def test_scope_after_first_volume_and_changed_grant(api, db):
    src, _ = source(api, db)
    ref = send(api, src, *encode([[{"v": v} for v in "abc"]]))["submission"]
    first = g.grant(api, "submission", ref, READ)["grant"]
    line.authorize(api)
    life.officer(api)
    body = known(ref, ("v",))
    d = request(api, body)["deliveryRef"]
    changed = g.change(api, first, READ | {"actions": ["export", "verify_delivery"]})
    request(api, body, resume=resume(d, 1, 0))
    history = line.trace(api, d, "delivery")["items"][0]
    attempts = history["file"]["decisions"]
    assert [(a["number"], a["grant"]) for a in attempts] == [
        (0, first),
        (1, changed["grant"]),
    ]
    assert len({a["readDecision"] for a in attempts}) == 2
    assert len({a["disclosureDecision"] for a in attempts}) == 2
    assert "decisions" not in get(api, "deliveries/" + d)["file"]
    order = line.stop(api, ref, {"position": 2})
    page = line.inventory(api, order)
    assert page["matched"] == 1 and page["provided"] == page["pendingExternal"] == 0
    assert page["items"][0]["providedMembers"] == 0
    assert page["items"][0]["evidence"] is None and page["notSent"] == 1
    assert page["items"][0]["pending"] is None
    life.verify(
        api,
        order,
        {
            "kind": "external",
            "holder": "user",
            "delivery": d,
            "outcome": "erased",
            "observedAt": datetime.now(UTC).isoformat(),
            "evidence": "wrong scope",
        },
        409,
    )
    request(api, body, resume=resume(d, 2, 0, 1), status=403)


def test_scoped_file_duplicates_and_hidden_dependencies(api, db):
    binding, _ = a.setup(api, db)
    ref = a.submit_values(api, binding, "aabb")
    g.grant(api, "submission", ref, READ)
    line.authorize(api)
    body = known(ref, ("v",)) | {"distinct": True}
    first = request(api, body)
    assert first["result"] == [{"c0": "a"}]
    for pos in range(4):
        history = line.trace(api, ref, scope={"path": ["v"], "position": pos})
        assert history["matched"] == 1
        assert history["provided"] == int(pos < 2)
        assert history["notSent"] == int(pos >= 2)
        assert history["items"][0]["file"]["scopeVolumes"] == [pos // 2]
    assert line.trace(api, first["deliveryRef"], "delivery")["items"][0][
        "duplicateGroups"
    ] == {"0": [0, 1], "2": [2, 3]}


def test_large_stored_output_maps_duplicate_to_one_position(db):
    # 交接依据先入库，覆盖 PostgreSQL 读取大字段的真实路径。
    with db.transaction() as tx:
        tx.execute(
            """CREATE TEMP TABLE handed ON COMMIT DROP AS
               SELECT jsonb_build_object(
                   'positions',jsonb_agg(i ORDER BY i),
                   'duplicates',jsonb_object_agg(i,jsonb_build_array(i,i+1))
               ) AS basis FROM generate_series(0,32766,2) i"""
        )
        positions = tx.execute(
            """SELECT pos FROM handed CROSS JOIN LATERAL service.affected_outputs(
                   '{"positions":[32767]}','{}',basis,'rows',0,32767,false,false
               ) pos"""
        ).fetchall()
        assert positions == [(16383,)]
        tx.execute(
            """CREATE TEMP TABLE segment ON COMMIT DROP AS
               WITH paths AS (
                   SELECT jsonb_build_object('positions',jsonb_agg(i ORDER BY i),
                                             'logical',jsonb_agg(i ORDER BY i)) AS part
                   FROM generate_series(0,16383) i
               )
               SELECT part,jsonb_build_object('paths',jsonb_build_array(part),'offset',16384) AS scope
               FROM paths"""
        )
        # 第二段的逻辑位置从零开始，整段贡献经去重后只对应后半页。
        bounds = tx.execute(
            """SELECT min(pos),max(pos),count(*) FROM handed CROSS JOIN segment
               CROSS JOIN LATERAL service.affected_outputs(
                   part,scope,basis,'rows',0,NULL,true,false
               ) pos"""
        ).fetchone()
        assert bounds == (8192, 16383, 8192)


def test_file_condition_only_dependency(api, db):
    from .test_service import permissions

    ref = str(g.load_batch(api))
    rights = permissions()
    g.grant(
        api, "submission", ref, rights | {"actions": [*rights["actions"], "export"]}
    )
    line.authorize(api)
    body = known(ref, ("name",)) | {"filter": line.FILTER}
    first = request(api, body)
    assert first["result"] == [{"c0": "second"}]
    assert (
        line.trace(api, ref, scope={"position": 0, "path": ["flag"]})["provided"] == 1
    )
    assert line.trace(api, ref, scope={"path": ["internal"]})["provided"] == 1
    assert (
        line.trace(api, ref, scope={"position": 0, "path": ["name"]})["provided"] == 0
    )


def test_file_preflights_later_volume(api, db):
    binding, _ = a.setup(api, db)
    ref = a.submit_values(api, binding, ["a", "x" * 8000])
    g.grant(api, "submission", ref, READ)
    body = known(ref, ("v",))
    full = api.post("/api/v1/queries", headers=AUTH, json=body)
    assert full.status_code == 200
    request(api, body, width=2**63, status=422)
    cfg = db.settings.model_copy(update={"max_response_bytes": len(full.content) + 10})
    with TestClient(service_app(cfg)) as other:
        assert request(other, body, status=422)["reason"] == "response_limit"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.file_attempt").fetchone() == (
            0,
        )


def test_resume_basis_fits_when_full_receipt_does_not(api, db):
    binding, _ = a.setup(api, db)
    ref = a.submit_values(api, binding, "ab")
    purpose = "测" * 140
    g.grant(api, "submission", ref, READ, purpose=purpose)
    body = known(ref, ("v",)) | {"purpose": purpose}
    spec = get(api, "capabilities", target=ref, purpose=purpose, operation="query")
    view = spec["operations"][0]["constraints"]["resumeView"]
    cfg = db.settings.model_copy(update={"max_response_bytes": 1050})
    with TestClient(service_app(cfg)) as other:
        d = request(other, body)["deliveryRef"]
        path = "deliveries/" + d
        assert (
            get(other, path, purpose=purpose, status=422)["reason"] == "response_limit"
        )
        get(other, path, purpose=purpose, view=view, token="viewer", status=404)
        basis = get(other, path, purpose=purpose, view=view)
        assert basis == {"deliveryRef": d, "confirmed": [0]}
        assert request(other, body, resume=basis | {"number": 1})["result"] == [
            {"c0": "b"}
        ]
    cfg = db.settings.model_copy(
        update={
            "max_request_bytes": len(
                json.dumps(
                    {
                        "query": body,
                        "mediaType": "application/json",
                        "volumeMembers": 1,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            )
        }
    )
    with TestClient(service_app(cfg)) as other:
        reply = other.post(
            "/api/v1/deliveries",
            json={
                "query": body,
                "mediaType": "application/json",
                "volumeMembers": 1,
            },
            headers=AUTH,
        )
        assert reply.status_code == 422 and reply.json()["reason"] == "response_limit"


def test_f3_original_volume_union_and_reauthorization(api, db):
    sub, _ = upload(api, db)
    ref = sub["submission"]
    line.authorize(api)
    body = known(ref, ("v",))
    spec = get(api, "capabilities", target=ref, operation="query")["operations"][0]
    assert {"operationId": "downloadFile"} in spec["bindings"]
    first = request(api, body)
    delivery = first["deliveryRef"]
    assert first["result"] == [{"c0": "甲"}] and first["volume"]["volumeCount"] == 3
    info = get(api, "deliveries/" + delivery)
    assert info["file"]["confirmed"] == [0] and info["file"]["missing"] == [1, 2]
    request(api, body, resume=resume(delivery, 2, 1), status=409)
    request(api, body, resume=resume(delivery, 0, 0), width=2, status=409)
    request(api, body, resume=resume(delivery, 0, 0), media="text/csv", status=422)
    request(api, body, resume=resume(delivery, 3, 0), status=422)
    assert request(api, body, resume=resume(delivery, 2, 0))["result"] == [{"c0": "丙"}]
    gap = get(api, "deliveries/" + delivery)
    assert gap["providedMembers"] == 2 and gap["file"]["continuousMembers"] == 1
    assert gap["observation"] == "partial"
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(DISTINCT body_digest) FROM service.file_attempt WHERE delivery_id=%s",
            (delivery,),
        ).fetchone() == (2,)
    assert request(api, body, resume=resume(delivery, 0, 0, 2)) == first
    repeat = get(api, "deliveries/" + delivery)
    assert (
        repeat["observedBytes"] == gap["observedBytes"]
        and repeat["file"]["attempts"] == 3
    )
    trace = line.trace(api, delivery, "delivery")["items"][0]
    assert trace["providedPositions"] == [0, 2] and trace["providedMembers"] == 2
    middle = request(api, body, resume=resume(delivery, 1, 0, 2))
    assert middle["result"] == [{"c0": "乙"}]
    full = get(api, "deliveries/" + delivery)
    assert full["file"]["continuousMembers"] == 3 and full["observation"] == "complete"
    assert full["file"]["confirmed"] == [0, 1, 2] and full["providedMembers"] == 3
    assert request(api, body)["deliveryRef"] != delivery
    g.grant(api, "submission", ref, READ | {"recipient": "viewer"}, token="viewer")
    request(api, body, resume=resume(delivery, 1, 0, 1, 2), token="viewer", status=404)
    g.grant(
        api,
        "submission",
        ref,
        READ | {"recipient": "owner", "actions": ["verify_delivery"]},
        token="owner",
    )
    assert query(api, body, token="owner")["result"]
    request(api, body, token="owner", status=404)


def test_f3_incomplete_attempts_and_unknown_confirmation(api, db, monkeypatch):
    sub, _ = upload(api, db)
    body = known(sub["submission"], ("v",))
    first = request(api, body)["deliveryRef"]
    line.authorize(api)
    life.officer(api)
    original = JSONResponse.__call__
    refs = []

    async def interrupt(self, scope, receive, send):
        if "X-Delivery-Ref" not in self.headers:
            return await original(self, scope, receive, send)
        refs.append(self.headers["X-Delivery-Ref"])
        await send(
            {"type": "http.response.start", "status": 200, "headers": self.raw_headers}
        )
        if stage == "body_unknown":
            await send(
                {"type": "http.response.body", "body": self.body[:7], "more_body": True}
            )
        raise ConnectionError("interrupted")

    for stage in ("headers_only", "body_unknown"):
        with monkeypatch.context() as patch:
            patch.setattr(JSONResponse, "__call__", interrupt)
            with pytest.raises(ConnectionError):
                request(api, body)
        check = get(api, "deliveries/" + refs[-1])
        assert check["evidence"] is None and check["observation"] == stage
        request(api, body, resume=resume(refs[-1], 1, 0), status=409)
    with monkeypatch.context() as patch:
        patch.setattr(JSONResponse, "__call__", interrupt)
        with pytest.raises(ConnectionError):
            request(api, body, resume=resume(first, 1, 0))
    partial = get(api, "deliveries/" + first)
    assert partial["file"]["pending"] == [1] and partial["providedMembers"] == 1
    assert partial["file"]["confirmed"] == [0]
    for position, sent, pending in [(0, 1, 0), (1, 0, 1), (2, 0, 0)]:
        page = line.trace(api, sub["submission"], scope={"position": position})
        attempt = next(item for item in page["items"] if item["deliveryRef"] == first)
        assert bool(attempt["evidence"]) == bool(sent)
        assert bool(attempt["file"]["pending"]) == bool(pending)
    assert partial["file"]["lastAttempt"] == {
        "number": 1,
        "observation": "body_unknown",
        "observedBytes": 7,
    }
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT reject_confirmation CHECK (false) NOT VALID"
        )
    unknown = request(api, body)["deliveryRef"]
    info = get(api, "deliveries/" + unknown)
    assert info["observation"] == "unconfirmed" and not info["evidence"]
    assert info["file"]["pending"] == [0]
    order = line.stop(api, sub["submission"])
    inventory = line.inventory(api, order)
    assert inventory["notSent"] == 1 and inventory["unconfirmed"] == 3
    items = life.copies(api, order)["items"]
    pending = next(row["pendingHandoffs"] for row in items if row["selected"])
    assert refs[2] == first
    assert set(pending) == {first, refs[1], unknown}
    from . import test_retirement as retirement

    model = get(api, "deliveries/" + first)["revision"]
    retirement.permit(api, model)
    impact = retirement.decide(api, model)["impact"]
    assert impact["confirmed"] == 1
    assert impact["unconfirmed"] == inventory["unconfirmed"]
    assert not any(r["pendingHandoffs"] for r in items if r.get("original"))


def test_f3_empty_volume_and_missing_export(api, db):
    src, _ = source(api, db)
    sub = send(api, src, *encode([[]]))
    ref = sub["submission"]
    grant = g.grant(api, "submission", ref, READ)
    body = known(ref, ("v",))
    first = request(api, body)
    assert first["result"] == [] and first["volume"]["volumeCount"] == 1
    info = get(api, "deliveries/" + first["deliveryRef"])
    assert info["evidence"] == "L0" and info["providedMembers"] == 0
    assert info["file"]["confirmed"] == [0] and info["observation"] == "complete"
    g.change(api, grant["grant"], READ | {"actions": ["receipt", "verify_delivery"]})
    assert "downloadFile" not in str(get(api, "capabilities", target=ref))
    request(api, body, resume=resume(first["deliveryRef"], 0, 0), status=404)
    assert query(api, body)["result"] == []


def test_unsent_port_keeps_dependency_without_disclosure(api, db):
    _, seed, removed, fields, _, body = supply.independent_fields(
        api, db, "export", "verify_delivery"
    )
    life.officer(api)
    result = request(api, body, token="owner")
    assert [len(p["result"]) for p in result["outputs"]] == [1, 0]
    assert line.trace(api, removed)["provided"] == 1
    assert line.trace(api, seed, scope={"path": fields[0]})["provided"] == 1
    scope = {"path": fields[1]}
    page = line.trace(api, seed, scope=scope)
    assert page["matched"] == 1 and page["provided"] == 0
    assert page["items"][0]["supplyInputs"][0]["providedPositions"] == []
    order = line.stop(api, seed, scope)
    assert line.inventory(api, order)["pendingExternal"] == 0
    life.verify(
        api,
        order,
        {
            "kind": "external",
            "holder": "owner",
            "delivery": result["deliveryRef"],
            "outcome": "erased",
            "observedAt": datetime.now(UTC).isoformat(),
            "evidence": "unprovided",
        },
        409,
    )


def test_f4_restored_originals_follow_verified_disposal(db, file_app, copy_database):
    store = file_app.state.originals
    with TestClient(file_app) as client:
        sub, _ = upload(client, db)
        ref = sub["submission"]
        line.authorize(client)
        life.officer(client)
        originals = [
            r["representation"]
            for r in life.locate(client, ref)["items"]
            if r.get("original")
        ]
    with copy_database(db) as old:
        with TestClient(service_app(db.settings)) as client:
            order = line.stop(client, ref)
            life.dispose(client, originals[0], "isolate", order)
        assert reconcile_restored(old, db, datetime.now(UTC)).pending
        assert not reconcile_restored(old, db, datetime.now(UTC), store=store).pending
        with TestClient(service_app(old.settings)) as client:
            rows = life.copies(client, order)["items"]
            assert next(r for r in rows if r["representation"] == originals[0])[
                "isolated"
            ]
            query(client, known(ref, ("v",)), 403)
        with TestClient(service_app(db.settings)) as client:
            life.dispose(client, originals[0], "erase", order)
        assert not reconcile_restored(old, db, datetime.now(UTC), store=store).pending
        with old.transaction() as tx:
            assert tx.execute(
                "SELECT removed_by IS NOT NULL FROM storage.original WHERE id=%s",
                (originals[0],),
            ).fetchone()[0]
        store.discard(originals[1])
        assert reconcile_restored(old, db, datetime.now(UTC), store=store).pending


def test_restore_checks_every_historical_store(db, file_app, copy_database):
    config = db.settings.files
    files = config.model_copy(update={"store_id": config.binding[0] + "-next"})
    second = service_app(db.settings.model_copy(update={"files": files}))
    original, current = file_app.state.originals, second.state.originals
    with TestClient(file_app) as api:
        src, _ = source(api, db)
        sub = send(api, src, *encode([[{"v": "first"}]]))
        line.authorize(api)
        life.officer(api)
        rid = next(
            r["representation"]
            for r in life.locate(api, sub["submission"])["items"]
            if r.get("original")
        )
        life.dispose(api, rid, "release")
    with TestClient(second) as api:
        manifest, parts = encode([[{"v": "second"}]])
        send(api, src, manifest | {"submissionKey": "second"}, parts)
    with copy_database(db) as old:
        through = datetime.now(UTC)
        assert (
            reconcile_restored(old, db, through, store=current).pending
            == "missing_store"
        )
        stores = {current.binding: current, original.binding: current}
        assert (
            reconcile_restored(old, db, through, store=stores).pending
            == "missing_store"
        )
        stores[original.binding] = original
        assert reconcile_restored(old, db, through, store=stores).pending is None


def test_f4_supply_shared_references_stop_and_removal(api, db, monkeypatch):
    src, model = source(api, db)
    sub = send(api, src, *encode([[{"v": "a"}, {"v": "b"}]]))
    ref = sub["submission"]
    x, base = a.create(api, model)
    supply.permit(api, x)
    g.grant(
        api,
        "dataset",
        x,
        {
            "actions": ["query_supply", "verify_delivery", "export"],
            "recipient": "owner",
            "supply": [
                {
                    "scopeKey": "main",
                    "port": "dataset",
                    "revision": model,
                    "fields": FIELDS,
                }
            ],
        },
        token="owner",
    )
    a.permit(api, ref, x)
    g.grant(api, "submission", ref, a.PERMIT | {"includeIn": [x]}, token="viewer")
    one = a.adopt(api, x, base, a.part(ref))
    supply.allow(api, ref, x)
    current = supply.publish(api, x, one["content"])
    line.authorize(api)
    life.officer(api)
    body = supply.request(api, x, repeat=True)
    scanned = []
    original = storage.open_relation

    def observe(tx, fixed, *args, **kwargs):
        scanned.append(fixed.content)
        return original(tx, fixed, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "open_relation", observe)
        result = request(api, body, token="owner", width=3)
    assert list(map(str, scanned)) == [one["content"]]
    assert result["outputs"][1]["result"] == [{"x1": "a"}]
    delivery = result["deliveryRef"]
    assert [len(p["result"]) for p in result["outputs"]] == [2, 1]
    trace = line.trace(api, delivery, "delivery")["items"][0]
    assert sorted(len(p["providedPositions"]) for p in trace["supplyInputs"]) == [1, 2]
    detail = get(api, "deliveries/" + delivery, token="owner")
    assert (
        detail["supplySelection"] == current["selection"]
        and detail["observation"] == "partial"
    )
    raw = next(row for row in life.locate(api, ref)["items"] if row.get("original"))
    copy = raw["representation"]
    life.dispose(api, copy, "release")
    tail = request(api, body, resume=resume(delivery, 1, 0), token="owner", width=3)
    assert [len(p["result"]) for p in tail["outputs"]] == [0, 1]
    switched = supply.publish(api, x, one["content"], current["selection"])
    request(
        api,
        supply.request(api, x, repeat=True),
        resume=resume(delivery, 0, 0, 1),
        token="owner",
        width=3,
        status=409,
    )
    stop.stop(api, switched["manifest"]["release"], switched["selection"])
    request(
        api, body, resume=resume(delivery, 0, 0, 1), token="owner", width=3, status=404
    )
    assert get(api, "deliveries/" + delivery, token="owner")["providedMembers"] == 4
    facts = line.trace(api, delivery, "delivery")["items"][0]["file"]["decisions"]
    assert len({a["disclosureDecision"] for a in facts}) == 4
    assert {(a["number"], a["role"]): a["providedMembers"] for a in facts} == {
        (0, "dataset"): 2,
        (0, "other"): 1,
        (1, "dataset"): 0,
        (1, "other"): 1,
    }
    order = line.stop(api, ref)
    assert line.inventory(api, order)["pendingExternal"] == 1
    proof = {
        "kind": "external",
        "holder": "owner",
        "delivery": delivery,
        "outcome": "erased",
        "evidence": "confirmed",
        "observedAt": datetime.now(UTC).isoformat(),
    }
    assert life.verify(api, order, proof)["verified"]
    assert line.inventory(api, order)["pendingExternal"] == 0


def test_f4_withdrawal_and_real_version_erasure(api, db, monkeypatch):
    sub, _ = upload(api, db)
    ref = sub["submission"]
    body = known(ref, ("v",))
    delivery = request(api, body)["deliveryRef"]
    line.authorize(api)
    life.officer(api)
    narrowed = line.stop(api, ref, {"position": 0})
    partial = next(
        row for row in life.copies(api, narrowed)["items"] if row.get("original")
    )
    assert "restricted_scope" in partial["holds"] and not partial["nextAction"]
    request(api, body, resume=resume(delivery, 1, 0), status=403)
    order = line.stop(api, ref)
    rows = life.copies(api, order)["items"]
    copies = [r for r in rows if r.get("original")]
    assert len(copies) == 2
    rid = partial["representation"]
    life.dispose(api, rid, "isolate", order)
    store = api.app.state.originals

    def unavailable(*args):
        raise ObjectUnavailable()

    with monkeypatch.context() as patch:
        patch.setattr(store, "remove", unavailable)
        life.dispose(api, rid, "erase", order, 503)
    pending = next(
        r for r in life.copies(api, order)["items"] if r["representation"] == rid
    )
    assert pending["original"]["removalPending"] and [
        z["action"] for z in pending["receipts"]
    ] == ["isolate"]
    erased = life.dispose(api, rid, "erase", order)
    assert life.verify(
        api, order, {"kind": "local", "holder": "A", "receipt": erased["receipt"]}
    )["verified"]
    assert not list(
        store.client.list_objects(
            store.bucket, prefix="originals/" + rid, include_version=True
        )
    )
    assert line.inventory(api, order)["pendingExternal"] == 1
    assert get(api, "deliveries/" + delivery)["file"]["confirmed"] == [0]
    assert line.trace(api, delivery, "delivery")["items"][0]["providedPositions"] == [0]


def test_isolation_cannot_overtake_pending_release(api, db, monkeypatch):
    sub, _ = upload(api, db)
    ref = sub["submission"]
    rid = receipt(api, sub, token="user")["originals"][0]["representation"]
    line.authorize(api)
    life.officer(api)
    ready, checked = Event(), Event()
    mark, dispose = storage.begin_removal, storage.dispose_representation

    def delayed_release(*args, **kwargs):
        ready.set()
        assert checked.wait(10)
        return mark(*args, **kwargs)

    def after_isolation_check(*args, **kwargs):
        checked.set()
        pending.result(timeout=10)
        return dispose(*args, **kwargs)

    def interrupt(*args):
        raise ObjectUnavailable()

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(storage, "begin_removal", delayed_release)
        patch.setattr(storage, "dispose_representation", after_isolation_check)
        patch.setattr(api.app.state.originals, "remove", interrupt)
        pending = pool.submit(life.dispose, api, rid, "release", None, 503)
        assert ready.wait(10)
        order = line.stop(api, ref)
        life.dispose(api, rid, "isolate", order, 409)
    copy = next(r for r in life.locate(api, ref)["items"] if r["representation"] == rid)
    assert copy["original"]["removalPending"] and not copy["isolated"]
    assert copy["nextAction"] == "release" and not copy["receipts"]
    life.dispose(api, rid, "release")


def test_original_binding_change_and_wrong_version(api, db):
    sub, _ = upload(api, db)
    ref = sub["submission"]
    line.authorize(api)
    life.officer(api)
    config = db.settings.files
    originals = receipt(api, sub, token="user")["originals"]
    rid = originals[0]["representation"]

    def configured(**overrides):
        changed = config.model_copy(update=overrides)
        return TestClient(
            service_app(db.settings.model_copy(update={"files": changed}))
        )

    with configured(store_id=config.binding[0] + "-other") as other:
        assert not any(
            r["available"] for r in receipt(other, sub, token="user")["originals"]
        )
        copy = next(
            r for r in life.locate(other, ref)["items"] if r["representation"] == rid
        )
        assert "store_unavailable" in copy["holds"] and copy["nextAction"] is None
        life.dispose(other, rid, "release", status=503)
        assert query(other, known(ref, ("v",)))["result"] == [
            {"c0": "甲"},
            {"c0": "乙"},
            {"c0": "丙"},
        ]
    order = line.stop(api, ref)
    with TestClient(
        service_app(db.settings.model_copy(update={"files": None}))
    ) as core:
        life.dispose(core, rid, "isolate", order)
        copy = next(
            r for r in life.copies(core, order)["items"] if r["representation"] == rid
        )
        assert copy["isolated"] == [0] and copy["nextAction"] is None
        life.dispose(core, rid, "erase", order, 503)
    with db.transaction() as tx:
        version, digest = tx.execute(
            """SELECT o.version,r.digest FROM storage.original o
               JOIN storage.representation r ON o.representation_id=r.id WHERE o.id=%s""",
            (rid,),
        ).fetchone()
        tx.execute(
            "UPDATE storage.representation SET digest=%s WHERE id=%s", (bytes(32), rid)
        )
    with configured(store_id=config.binding[0]) as bound:
        life.dispose(bound, rid, "erase", order, 503)
        with db.transaction() as tx:
            assert tx.execute(
                "SELECT removing_by,removed_by FROM storage.original WHERE id=%s",
                (rid,),
            ).fetchone() == (None, None)
            tx.execute(
                "UPDATE storage.representation SET digest=%s WHERE id=%s", (digest, rid)
            )
        store = bound.app.state.originals
        assert (
            store.client.stat_object(
                store.bucket, "originals/" + rid, version_id=version
            ).version_id
            == version
        )
        life.dispose(bound, rid, "erase", order)
        store.verify_absent(rid, version)


@pytest.mark.parametrize("action", ["release", "erase"])
def test_original_oversize_receipt_before_physical_removal(api, db, action):
    sub, _ = upload(api, db)
    ref = sub["submission"]
    line.authorize(api)
    life.officer(api)
    original = receipt(api, sub, token="user")["originals"][0]
    rid = original["representation"]
    order = None
    if action == "erase":
        order = line.stop(api, ref)
        life.dispose(api, rid, "isolate", order)
    small = db.settings.model_copy(update={"max_response_bytes": 120})
    with TestClient(service_app(small)) as limited:
        assert (
            life.dispose(limited, rid, action, order, 422)["reason"] == "response_limit"
        )
    with db.transaction() as tx:
        version, removing, removed = tx.execute(
            "SELECT version,removing_by,removed_by FROM storage.original WHERE id=%s",
            (rid,),
        ).fetchone()
    assert removing is removed is None
    api.app.state.originals.verify(rid, version, original["size"], original["sha256"])
    life.dispose(api, rid, action, order)
    copy = next(r for r in life.locate(api, ref)["items"] if r["representation"] == rid)
    assert copy["nextAction"] is None and not copy["present"]


def test_mounted_file_handoff_and_resume(api, db):
    from .test_postgres import mounted

    prefix = "/group/service"
    with TestClient(
        mounted(service_app(db.settings), prefix), base_url="http://testserver" + prefix
    ) as client:
        assert (
            client.post("/api/v1/deliveries", headers=AUTH, content="{}").status_code
            == 415
        )
        sub, _ = upload(client, db)
        body = known(sub["submission"], ("v",))
        delivery = request(client, body)["deliveryRef"]
        assert get(api, "deliveries/" + delivery)["file"]["confirmed"] == [0]
        result = request(client, body, resume=resume(delivery, 1, 0))
        assert result["deliveryRef"] == delivery
        assert get(client, "deliveries/" + delivery)["file"]["confirmed"] == [0, 1]


def test_f2_http_restart_precise_shape_and_delivery(api, db):
    from .test_postgres import running_server

    schema = {
        "grain": "element",
        "ordered": True,
        "fields": {
            "x": {"nullable": True, "required": False, "value": {"type": "text"}},
            "n": {"value": {"type": "decimal", "precision": 20, "scale": 2}},
            "list": {"value": {"type": "array", "items": {"type": "boolean"}}},
        },
    }
    fields = [["x"], ["n"], ["list"]]
    values = [
        {"n": "9007199254740993.00", "list": [True, False]},
        {"n": "0.01", "list": [], "x": None},
        {"n": "1.00", "list": [], "x": ""},
    ]
    with running_server(db.settings, service_app) as live:
        src = g.setup_source(live, descriptor=schema)["source"]
        g.grant(
            live, "source", src, {"actions": ["submit", "submit_file"]}, purpose="send"
        )
        sub = send(live, src, *encode([values[:1], values[1:]]))
        ref = sub["submission"]
        g.grant(
            live,
            "submission",
            ref,
            READ | dict.fromkeys(("read", "describe", "project", "disclose"), fields),
        )
        g.grant(live, "submission", ref, {"actions": ["receipt"]}, token="viewer")
        assert "originals" not in receipt(live, sub, token="viewer")
        body = known(ref, *fields)
        expected = query(live, body)
        result = request(live, body)
        delivery = result["deliveryRef"]
    with running_server(db.settings, service_app) as live:
        second = request(live, body, resume=resume(delivery, 1, 0))
        third = request(live, body, resume=resume(delivery, 2, 0, 1))
        actual = result["result"] + second["result"] + third["result"]
        assert actual == expected["result"]
        assert (
            "c0" not in actual[0] and actual[1]["c0"] is None and actual[2]["c0"] == ""
        )
        assert actual[0]["c1"] == "9007199254740993.00" and actual[0]["c2"] == [
            True,
            False,
        ]
        assert get(live, "deliveries/" + delivery)["file"]["confirmed"] == [0, 1, 2]


def test_f3_managed_access_and_origin_revocation(api, db):
    from . import test_managed as managed

    src, model = source(api, db)
    ref = send(api, src, *encode([[{"v": "m"}, {"v": "n"}]]))["submission"]
    x, base = a.create(api, model)
    a.permit(api, ref, x)
    one = a.adopt(api, x, base, a.part(ref))
    g.grant(
        api,
        "submission",
        ref,
        {
            "actions": ["process"],
            "includeIn": [x],
            "read": FIELDS,
            "disclose": FIELDS,
            "recipient": "viewer",
        },
        token="owner",
    )
    for kind, target in (("dataset", x), ("content", one["content"])):
        g.grant(
            api,
            kind,
            target,
            managed.TARGET | {"actions": ["export", "list", "verify_delivery"]},
            token="viewer",
        )
    line.authorize(api)
    body = managed.request(api, x)
    delivery = request(api, body, token="viewer")["deliveryRef"]
    exact = managed.request(api, one["content"], "content")
    request(api, exact, resume=resume(delivery, 1, 0), token="viewer", status=409)
    assert request(api, body, resume=resume(delivery, 1, 0), token="viewer")[
        "result"
    ] == [{"out": "n"}]
    line.stop(api, ref)
    request(api, body, resume=resume(delivery, 0, 0, 1), token="viewer", status=403)
    assert (
        get(api, "deliveries/" + delivery, token="viewer")["file"]["providedMembers"]
        == 2
    )


def test_contract_only_client_binds_the_original_and_each_download_volume(api, db):
    from .public_client import PublicClient, decode_rows

    ref, _ = source(api, db)
    consumer = PublicClient(api, domain="A", credentials={"sender": "user"})
    groups = [[{"v": "☀"}], [{"v": "1.2000"}]]
    manifest, files = encode(groups)
    reply = consumer.exchange(
        "submitBatch", route={"id": ref}, files=files, identity="sender", **manifest
    )
    assert reply.status_code == 201, reply.text
    submitted = consumer.remember("input", reply.json(), "submission")
    g.grant(api, "submission", submitted, READ)
    spec = consumer.call(
        "getCapabilities", identity="sender", target=submitted, operation="query"
    )
    with pytest.raises(ValueError, match="No unique binding"):
        consumer.binding(spec, "query")
    download = consumer.binding(spec, "query", "downloadFile")
    spec["operations"][0]["bindings"].reverse()
    assert consumer.binding(spec, "query", "query") == "query"
    assert consumer.binding(spec, "query", "downloadFile") == download
    take = consumer.exchange(
        download,
        identity="sender",
        query=known(submitted, ("v",)),
        mediaType="application/json",
        volumeMembers=1,
    )
    assert take.status_code == 200, take.text
    assert decode_rows(take.json()) == [{"c0": "☀"}]
    assert consumer.observations[-1]["sha256"] == take.headers["X-Volume-SHA256"]
    first = consumer.remember("take", take.json(), "deliveryRef")
    second = consumer.exchange(
        download,
        identity="sender",
        query=known(submitted, ("v",)),
        mediaType="application/json",
        volumeMembers=1,
        resume=resume(first, 1, 0),
    )
    assert second.status_code == 200, second.text
    assert second.headers["X-Delivery-Ref"] == first
    assert decode_rows(second.json()) == [{"c0": "1.2000"}]
    assert consumer.observations[-1]["sha256"] == second.headers["X-Volume-SHA256"]
    volumes = [
        item
        for item in json.loads(consumer.snapshot())["observations"]
        if item["operation"] == download
    ]
    assert len(volumes) == 2
    assert all(
        item["headers"]["x-delivery-ref"] == first
        and item["headers"]["x-volume-sha256"] == item["sha256"]
        for item in volumes
    )
