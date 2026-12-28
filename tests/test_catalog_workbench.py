"""目录搜索和结构观察沿用公开协议。所有浏览器步骤均在隔离的真实服务中完成。"""

import json
import subprocess
from pathlib import Path

import pytest

from . import test_adoption as adoption
from . import test_governance as g
from . import test_supply as supply
from .test_postgres import running_server
from .test_registry import contract, draft, issue
from .test_service import service_app

base_db = g.db
db = adoption.db


def browser(api, mode, **options):
    root = Path(__file__).resolve().parents[1] / "workbench"
    if not (root / "dist/index.html").is_file():
        pytest.skip("build workbench before running browser checks")
    proc = subprocess.run(
        ["node", str(root / "tests/catalog.cjs")],
        input=json.dumps(
            dict(base=str(api.base_url).rstrip("/"), mode=mode, **options)
        ),
        text=True,
        encoding="utf8",
        capture_output=True,
        check=False,
        timeout=100,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_catalog_search_to_query_and_reset(db):
    nested = {
        "label": "外层",
        "value": {
            "type": "array",
            "items": {
                "type": "object",
                "fields": {
                    "m": {
                        "meaning": "interval",
                        "value": {
                            "type": "decimal",
                            "precision": 7,
                            "scale": 2,
                            "unit": "ms",
                            "dimension": "duration",
                        },
                    },
                    "private": {"value": {"type": "text"}},
                },
            },
        },
    }
    extra = {f"k{i}": {"value": {"type": "text"}} for i in range(9)}
    model = {
        "grain": "segment",
        "ordered": True,
        "fields": {"axis.name": nested, **extra},
    }
    row = {
        "axis.name": [{"m": "20.00", "private": "not-for-search"}],
        **dict.fromkeys(extra, "visible"),
    }
    with running_server(db.settings, service_app, prefix="/test/suliu") as api:
        binding = g.setup_source(api, descriptor=model)
        rights = {
            "actions": ["list", "verify_delivery"],
            "describe": [["axis.name", "m"], *([name] for name in extra)],
            "read": [["k0"]],
            "project": [["k0"]],
            "disclose": [["k0"]],
            "recipient": "user",
        }
        for i in range(9):
            item = g.submit(api, binding, [row], count=1)
            g.grant(api, "submission", item["submission"], rights)
        receipt = browser(api, "direct")
        assert receipt["result"] == [{"k0": "visible"}]


def test_published_search_keeps_selection_and_port(db):
    with running_server(db.settings, service_app) as api:
        _, _, dataset, _, original, _ = supply.setup(api, db)
        supply.publish(api, dataset, original["content"])
        receipt = browser(api, "supply", token="owner")
        assert receipt["deliveryRef"] and receipt["port"] == "dataset"


def test_observe_compare_bind_and_return_to_history(db):
    with running_server(db.settings, service_app) as api:

        def allow(kind, ref, *actions):
            g.grant(
                api, kind, ref, {"actions": actions}, token="owner", purpose="register"
            )

        def sign(body):
            entry = g.post(api, "definitions", body, status=201)
            allow("revision", entry["revision"], "bind", "issue", "describe_revision")
            issue(api, entry)
            return entry["revision"]

        allow("domain", None, "register", "register_source", "manage_source_metadata")
        model = sign(draft(adoption.MODEL))
        agreement = sign(contract(model))
        before = {
            "namespace": "sensors",
            "objectKey": "archive",
            "kind": "table",
            "coverage": "complete",
            "observedAt": "2025-05-01T00:00:00Z",
            "fields": [
                {
                    "path": ["v"],
                    "nativeType": "text",
                    "type": "text",
                    "nullable": False,
                },
                {"path": ["original.key"], "nativeType": "raw"},
            ],
        }
        previous = g.post(
            api, "schema-observations", {"observation": before}, status=201
        )
        observation = before | {
            "observedAt": "2025-05-02T00:00:00Z",
            "coverage": "partial",
            "fields": before["fields"][:1],
        }
        receipt = browser(
            api,
            "metadata",
            token="owner",
            purpose="register",
            observation=observation,
            previous=previous["observationRef"],
            model=model,
            agreement=agreement,
        )
        assert receipt["prior"] == "unobserved"
        assert receipt["binding"]["contractRevision"] == agreement
