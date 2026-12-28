from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from suliu.api import create_app
from suliu.database import Database
from suliu.migrate import upgrade
from suliu.model.registry import DefinitionError, Domain, resolve_model
from suliu.model.validation import validate_shape

from .permissions import A, B, authority, grant, identify, post
from .test_postgres import db_settings, running_server

FLAT = {
    "grain": "row",
    "ordered": False,
    "key": [["id"]],
    "fields": {
        "id": {
            "value": {"type": "integer", "minimum": "0", "maximum": "9007199254740993"}
        },
        "n": {
            "label": "old",
            "value": {
                "type": "decimal",
                "precision": 8,
                "scale": 2,
                "dimension": "d",
                "unit": "u",
            },
        },
        "t": {"value": {"type": "instant", "precision": 3}},
        "tag": {
            "value": {"type": "enum", "vocabulary": "set-v1", "values": ["a", "b"]}
        },
    },
}
NESTED = {
    "grain": "row",
    "ordered": True,
    "fields": {
        "n": {
            "meaning": "text",
            "required": False,
            "nullable": True,
            "value": {"type": "text"},
        },
        "items": {
            "value": {
                "type": "array",
                "items": {
                    "type": "object",
                    "fields": {"n": {"value": {"type": "boolean"}}},
                },
            }
        },
    },
}
FLAT_ROW = {
    "id": "9007199254740993",
    "n": "20.00",
    "t": "2026-05-01T08:00:00+08:00",
    "tag": "a",
}


def model_app(settings):
    return create_app(settings, authenticate=identify, grant_authority=authority)


def allow_registration(client, domain=A):
    grant(
        client,
        "domain",
        None,
        {"actions": ["register", "register_source"], "trustedKeys": True},
        domain,
        token="owner",
        purpose="register",
    )


def allow_revision(client, result, domain=A):
    grant(
        client,
        "revision",
        result["revision"],
        {"actions": ["issue", "bind", "compare"]},
        domain,
        token="owner",
        purpose="register",
    )
    if result["number"] == 1:
        grant(
            client,
            "definition",
            result["definition"],
            {"actions": ["revise"]},
            domain,
            token="owner",
            purpose="register",
        )


def draft(descriptor, previous=None):
    return {
        **({"namespace": "shared", "shortKey": "entries"} if previous is None else {}),
        "expectedRevision": previous,
        "draft": {
            "label": "name",
            "structureVersion": "1",
            "semanticVersion": "2" if previous else "1",
            "body": {"kind": "model", "descriptor": descriptor},
        },
    }


def contract(revision, previous=None):
    body = draft({}, previous)
    body["draft"]["body"] = {
        "kind": "source_contract",
        "format": "json",
        "modelRevision": revision,
    }
    return body


def issue(client, ref, domain=A, previous=None, **kwargs):
    return post(
        client,
        f"revisions/{ref['revision']}/issuances",
        {"expectedRevision": previous, "review": "approved"},
        domain,
        **kwargs,
    )


@pytest.fixture
def environment(settings, postgres):
    upgrade(postgres)
    return db_settings(
        settings, postgres, max_request_bytes=8192, max_response_bytes=4096
    )


def test_denied_invalid_and_unissued(environment):
    with TestClient(model_app(environment)) as client:
        paths = client.get("/openapi.json").json()["paths"]
        assert {
            url: route["post"]["operationId"]
            for url, route in paths.items()
            if url.startswith(("/api/v1/definitions", "/api/v1/revisions/"))
            and "post" in route
        } == {
            "/api/v1/definitions": "registerDefinition",
            "/api/v1/definitions/{id}/revisions": "reviseDefinition",
            "/api/v1/revisions/{rev}/comparisons": "compareRevisions",
            "/api/v1/revisions/{rev}/issuances": "issueRevision",
            "/api/v1/revisions/{rev}/retirements": "retireRevision",
        }
        assert (
            post(
                client,
                "definitions",
                draft(FLAT),
                Domain("org", "unapproved"),
                status=403,
            )["reason"]
            == "forbidden"
        )
        allow_registration(client)
        allow_registration(client, B)
        malformed = draft(FLAT | {"fields": {"x": {"value": {"type": "opaque"}}}})
        error = post(client, "definitions", malformed, status=422)
        assert error["reason"] == "unsupported_type" and "x" in error["location"]
        model = post(client, "definitions", draft(FLAT), status=201)
        assert not model["issued"]
        assert (
            post(client, "definitions", draft(FLAT), status=409)["reason"]
            == "identity_conflict"
        )
        allow_revision(client, model)
        issue(client, model, token="viewer", status=404)
        source = post(client, "definitions", contract(model["revision"]), status=201)
        allow_revision(client, source)
        assert issue(client, source, status=409)["reason"] == "unissued_dependency"
        post(client, "definitions", contract(model["revision"]), domain=B, status=404)
        post(client, "definitions", contract(str(uuid4())), status=404)
    with Database(environment).transaction() as tx:
        assert tx.execute("SELECT domain_key FROM model.domain").fetchall() == [("A",)]
        assert tx.execute(
            "SELECT count(*) FROM model.revision WHERE issued_at IS NOT NULL"
        ).fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM model.binding").fetchone() == (0,)
        with pytest.raises(DefinitionError, match="unissued_revision"):
            resolve_model(tx, A, revision=UUID(source["revision"]))


def test_issued_revisions_across_processes(environment):
    with running_server(environment, model_app) as client:
        models = []
        contracts = []
        for domain, descriptor in [(A, FLAT), (B, NESTED)]:
            allow_registration(client, domain)
            model = post(client, "definitions", draft(descriptor), domain, status=201)
            allow_revision(client, model, domain)
            assert issue(client, model, domain) == model | {"issued": True}
            source = post(
                client, "definitions", contract(model["revision"]), domain, status=201
            )
            allow_revision(client, source, domain)
            assert issue(client, source, domain)["issued"]
            models.append(model)
            contracts.append(source)
        old, other = models
        assert old["definition"] != other["definition"]
        revised = FLAT | {
            "fields": FLAT["fields"]
            | {
                "n": {
                    "label": "new",
                    "value": {
                        "type": "decimal",
                        "precision": 8,
                        "scale": 2,
                        "dimension": "d",
                        "unit": "v",
                    },
                }
            }
        }
        revisions = f"definitions/{old['definition']}/revisions"
        post(
            client,
            revisions,
            draft(revised, old["revision"]) | {"shortKey": "other"},
            status=422,
        )
        post(client, revisions, contract(old["revision"], old["revision"]), status=422)
        post(client, revisions, draft(revised, other["revision"]), status=409)
        new = post(client, revisions, draft(revised, old["revision"]), status=201)
        sibling = post(client, revisions, draft(FLAT, old["revision"]), status=201)
        allow_revision(client, new)
        allow_revision(client, sibling)
        comparison = {
            "readerRevision": new["revision"],
            "operations": [{"action": "equality", "path": ["n"]}],
        }
        differences = post(
            client, f"revisions/{old['revision']}/comparisons", comparison
        )
        assert [(x["path"], x["reason"], x["status"]) for x in differences] == [
            (["n"], "unit", "conflict")
        ]
        issue(client, new, status=409)
        assert issue(client, new, previous=old["revision"])["issued"]
        assert (
            issue(client, sibling, previous=old["revision"], status=409)["reason"]
            == "revision_conflict"
        )
        first = contracts[0]
        next_source = post(
            client,
            f"definitions/{first['definition']}/revisions",
            contract(new["revision"], first["revision"]),
            status=201,
        )
        allow_revision(client, next_source)
        grant(
            client,
            "revision",
            next_source["revision"],
            {"actions": ["issue"]},
            token="agent",
            purpose="register",
        )
        grant(
            client,
            "revision",
            new["revision"],
            {"actions": ["bind"]},
            token="agent",
            purpose="register",
        )
        issue(client, next_source, previous=first["revision"], token="agent")

    with running_server(environment, model_app) as client:
        comparison["readerRevision"] = next_source["revision"]
        assert (
            post(client, f"revisions/{first['revision']}/comparisons", comparison)
            == differences
        )

    with Database(environment).transaction() as tx:
        old_model = resolve_model(tx, A, revision=UUID(first["revision"]))
        new_model = resolve_model(tx, A, revision=UUID(next_source["revision"]))
        assert old_model.contract_revision == UUID(first["revision"])
        assert old_model.revision == UUID(old["revision"])
        assert new_model.revision == UUID(new["revision"])
        assert old_model.descriptor.field(("n",)).label == "old"
        assert new_model.descriptor.field(("n",)).label == "new"
        assert old_model.semantic_version == "1" and new_model.semantic_version == "2"
        assert validate_shape(old_model.descriptor, [FLAT_ROW]).valid == [0]
        nested = resolve_model(tx, B, revision=UUID(contracts[1]["revision"]))
        assert nested.descriptor.field(("n",)).value.type == "text"
        assert validate_shape(
            nested.descriptor,
            [
                {"items": []},
                {"n": None, "items": []},
                {"n": "", "items": [{"n": True}, {"n": True}]},
            ],
        ).valid == [0, 1, 2]
        selected = resolve_model(
            tx, A, definition_id=old_model.definition_id, number=old["number"]
        )
        assert selected.revision == old_model.revision
        with pytest.raises(DefinitionError, match="ambiguous_revision"):
            resolve_model(tx, A, definition_id=old_model.definition_id)
        with pytest.raises(DefinitionError, match="reference_conflict"):
            resolve_model(
                tx, A, definition_id=nested.definition_id, revision=old_model.revision
            )
        for domain in (B, Domain("another", "A")):
            with pytest.raises(DefinitionError, match="not_found"):
                resolve_model(tx, domain, revision=old_model.revision)
        assert tx.execute(
            "SELECT target_revision FROM model.binding WHERE revision_id=%s",
            (old_model.contract_revision,),
        ).fetchone() == (old_model.revision,)
        evidence = tx.execute(
            "SELECT issuance FROM model.revision WHERE id=%s",
            (old_model.contract_revision,),
        ).fetchone()[0]
        assert evidence["identity"]["actor"] == "owner"
        assert evidence["review"] == "approved"
        assert tx.execute(
            """SELECT a.action, a.result, a.target->>'ref', g.subject
               FROM governance.audit a JOIN governance.grant_record g ON g.id=a.grant_id
               WHERE a.id=%s""",
            (evidence["basis"],),
        ).fetchone() == ("issue", "allowed", first["revision"], "owner")
        assert tx.execute(
            "SELECT issuance->'identity'->>'actor' FROM model.revision WHERE id=%s",
            (new_model.contract_revision,),
        ).fetchone() == ("bot",)
