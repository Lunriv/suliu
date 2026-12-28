import logging

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from suliu.api import UseRequest, check_member_count, create_app
from suliu.config import FileSettings, Settings
from suliu.context import Identity
from suliu.migrate import upgrade

AUTH = {"Authorization": "Bearer test-delegated"}
BODY = {"domain": "alpha", "purpose": "read", "scope": ["a"], "items": [1, 2]}


class Probe(UseRequest):
    items: list[int]


def test_environment_requires_positive_limits(monkeypatch):
    monkeypatch.setenv(
        "SULIU_DATABASE_URL",
        "host=example.invalid dbname=test password=synthetic-secret",
    )
    monkeypatch.setenv("SULIU_MAX_REQUEST_BYTES", "1024")
    monkeypatch.setenv("SULIU_MAX_RESPONSE_BYTES", "512")
    monkeypatch.setenv("SULIU_MAX_MEMBERS", "3")
    monkeypatch.setenv("SULIU_STATEMENT_TIMEOUT_MS", "100")
    config = Settings.from_env()
    assert "secret" not in repr(config)
    assert config.max_members == 3
    assert (
        config.pool_min_size,
        config.pool_max_size,
        config.pool_timeout_seconds,
    ) == (1, 4, 30)
    monkeypatch.setenv("SULIU_POOL_MIN_SIZE", "2")
    monkeypatch.setenv("SULIU_POOL_MAX_SIZE", "6")
    monkeypatch.setenv("SULIU_POOL_TIMEOUT_SECONDS", "0.5")
    monkeypatch.setenv(
        "SULIU_FILES",
        '{"endpoint":"objects.invalid","bucket":"vault",'
        '"access_key":"private-id","secret_key":"sensitive","read_timeout_seconds":5,'
        '"connect_timeout_seconds":1.5}',
    )
    configured = Settings.from_env()
    assert (
        configured.pool_min_size,
        configured.pool_max_size,
        configured.pool_timeout_seconds,
    ) == (2, 6, 0.5)
    assert configured.files.connect_timeout_seconds == 1.5
    assert configured.files.read_timeout_seconds == 5
    assert "sensitive" not in repr(configured) and "private-id" not in repr(configured)
    monkeypatch.setenv("SULIU_POOL_MAX_SIZE", "1")
    with pytest.raises(ValidationError):
        Settings.from_env()
    monkeypatch.delenv("SULIU_POOL_MAX_SIZE")
    monkeypatch.setenv("SULIU_STATEMENT_TIMEOUT_MS", "0")
    with pytest.raises(ValidationError):
        Settings.from_env()


def test_empty_config_cannot_select_an_implicit_database_or_anonymous_store(settings):
    with pytest.raises(ValidationError):
        Settings(**(settings.model_dump() | {"database_url": " "}))
    with pytest.raises(ValueError, match="不能为空"):
        upgrade("")
    options = {
        "endpoint": "objects.invalid",
        "bucket": "vault",
        "access_key": "id",
        "secret_key": " value ",
    }
    assert FileSettings(**options).secret_key.get_secret_value() == " value "
    for name in (*options, "store_id"):
        with pytest.raises(ValidationError):
            FileSettings(**(options | {name: "  "}))


@pytest.fixture
def client(settings):
    router = APIRouter()
    identities = {
        "test-delegated": Identity("org", "owner", "agent", "grant"),
        "direct": Identity("org", "reader", "reader"),
    }

    @router.post("/probe")
    def probe(request: Request, body: Probe):
        check_member_count(request, body.items)
        return body.context(request)

    @router.get("/oversize")
    def oversize():
        return "sensitive" * 200

    @router.get("/failure")
    def failure():
        raise RuntimeError("sensitive")

    # 不进入数据库 lifespan。真实启动和 SQL 另由集成测试验证。
    return TestClient(
        create_app(settings, authenticate=identities.get, routes=[router])
    )


def test_default_app_has_no_probe(settings):
    client = TestClient(create_app(settings))
    assert "/api/v1/probe" not in client.get("/openapi.json").json()["paths"]
    assert client.post("/api/v1/probe", headers=AUTH, json=BODY).status_code == 404


def test_service_contract_matches_public_errors(settings):
    client = TestClient(
        create_app(settings, authenticate=lambda _: Identity("o", "u", "u"))
    )
    api = client.get("/openapi.json").json()
    path = "/api/v1/queries"
    responses = api["paths"][path]["post"]["responses"]
    assert "X-Delivery-Ref" in responses["200"]["headers"]
    ref = responses["422"]["content"]["application/json"]["schema"]["$ref"]
    required = api["components"]["schemas"][ref.split("/")[-1]]["required"]
    error = client.post(path, headers=AUTH, json={"inputs": []})
    assert error.status_code == 422
    assert set(required) == {"reason", "requestRef"} <= error.json().keys()


def test_mounted_protocol_controls(settings, client):
    host = FastAPI()
    host.mount("/tenant/probe", client.app)
    host.mount(
        "/tenant/platform",
        create_app(settings, authenticate=lambda _: Identity("o", "u", "u")),
    )
    api = TestClient(host, headers=AUTH)
    query = "/tenant/platform/api/v1/queries"
    assert api.post(query, content=b"{}").status_code == 415
    error = api.post(query, json={"inputs": []})
    assert error.status_code == 422 and error.json()["reason"] == "invalid_query"
    response = api.get("/tenant/probe/api/v1/oversize")
    assert response.status_code == 422 and response.json()["reason"] == "response_limit"
    assert response.headers["Cache-Control"] == "no-store"


def test_delegation_uses_verified_identity_only(client):
    response = client.post(
        "/api/v1/probe", json=BODY, headers=AUTH | {"X-Subject": "fake"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "identity": {
            "organization": "org",
            "subject": "owner",
            "actor": "agent",
            "delegation": "grant",
            "role": None,
            "recipient": None,
        },
        "request_ref": response.headers["X-Request-Ref"],
        "purpose": "read",
        "scope": ["a"],
        "domain": "alpha",
    }
    direct = client.post(
        "/api/v1/probe", json=BODY, headers={"Authorization": "Bearer direct"}
    )
    assert direct.json()["identity"]["actor"] == "reader"
    assert direct.json()["identity"]["delegation"] is None
    assert direct.headers["X-Request-Ref"] != response.headers["X-Request-Ref"]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer unknown"}])
def test_unauthenticated(client, headers):
    res = client.post("/api/v1/probe", json=BODY, headers=headers)
    assert res.status_code == 401
    assert res.headers["WWW-Authenticate"] == "Bearer"
    assert res.json() == {
        "reason": "unauthenticated",
        "requestRef": res.headers["X-Request-Ref"],
    }


def test_no_provider_does_not_trust_bearer(settings):
    router = APIRouter()

    @router.get("/closed")
    def closed():
        pytest.fail("unauthenticated request reached the use case")

    app = create_app(settings, routes=[router])
    assert TestClient(app).get("/api/v1/closed", headers=AUTH).status_code == 401


def test_invalid_input_and_malformed_json(client):
    spoof = client.post(
        "/api/v1/probe", headers=AUTH, json=BODY | {"subject": "sensitive"}
    )
    assert spoof.status_code == 422
    assert "sensitive" not in spoof.text
    bad = client.post(
        "/api/v1/probe",
        headers=AUTH | {"Content-Type": "application/json"},
        content=b'{"domain":',
    )
    assert bad.status_code == 400


def test_limits(client):
    allowed = client.post(
        "/api/v1/probe", headers=AUTH, json=BODY | {"items": [1, 2, 3]}
    )
    assert allowed.status_code == 200
    rows = client.post(
        "/api/v1/probe", headers=AUTH, json=BODY | {"items": [1, 2, 3, 4]}
    )
    assert (rows.status_code, rows.json()["reason"]) == (413, "member_limit")
    for payload in (b"x" * 1025, iter([b"x" * 600, b"y" * 600])):
        large = client.post("/api/v1/probe", headers=AUTH, content=payload)
        assert (large.status_code, large.json()["reason"]) == (413, "request_limit")
    oversized = client.get("/api/v1/oversize", headers=AUTH)
    assert (oversized.status_code, oversized.json()["reason"]) == (
        422,
        "response_limit",
    )
    assert "sensitive" not in oversized.text


def test_unexpected_error_has_safe_observations(client, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    result = client.get("/api/v1/failure", headers=AUTH)
    assert result.status_code == 500
    assert result.json() == {
        "reason": "internal_error",
        "requestRef": result.headers["X-Request-Ref"],
    }
    assert result.headers["X-Request-Ref"] in caplog.text
    assert "elapsed_ms=" in caplog.text and "statements=0" in caplog.text
    assert "complete=True" in caplog.text
    assert "sensitive" not in caplog.text
    assert "test-delegated" not in caplog.text
