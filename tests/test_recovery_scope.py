"""在隔离副本验证备份之后发生的、不能用旧控制事实替代的变化。"""

from datetime import UTC, datetime

from suliu.recovery import reconcile_restored

from . import test_governance as g
from . import test_runtime_budget as budget
from .test_calculations import post
from .test_service import service_app

db = g.db


def test_restored_definition_cannot_resume_after_stop(db, copy_database):
    with g.TestClient(service_app(db.settings)) as api:
        g.grant(api, "domain", None, {"actions": ["register_computation"]})
        saved = post(
            api,
            "computations",
            {
                "namespace": "control",
                "shortKey": "v",
                "definition": {
                    "nodes": [
                        {
                            "key": "literal",
                            "ports": [{"key": "v", "expr": {"literal": True}}],
                        }
                    ],
                    "outputs": [
                        {"key": "v", "source": {"node": "literal", "port": "v"}}
                    ],
                },
            },
            201,
        )
        g.grant(
            api,
            "calculation",
            saved["revision"],
            {"actions": ["call", "stop_calculation"]},
        )

    with copy_database(db) as restored:
        assert reconcile_restored(restored, db, datetime.now(UTC)).pending is None
        with g.TestClient(service_app(db.settings)) as api:
            post(
                api,
                f"computations/{saved['definition']}/stops",
                {"expectedRevision": saved["revision"], "basis": "stop"},
            )
        assert (
            reconcile_restored(restored, db, datetime.now(UTC)).pending
            == "different_scope"
        )


def test_restored_budget_cannot_reopen_higher_limit(db, copy_database):
    with g.TestClient(service_app(db.settings)) as api:
        g.grant(api, "domain", None, {"actions": ["manage_budget"]})
        ref = budget.create_budget(api)
    with copy_database(db) as restored:
        assert reconcile_restored(restored, db, datetime.now(UTC)).pending is None
        with g.TestClient(service_app(db.settings)) as api:
            post(
                api,
                f"budgets/{ref}/changes",
                {
                    "expectedRevision": 1,
                    "ceiling": "1",
                    "basis": "adjusted",
                    "maxConcurrency": 1,
                },
            )
        assert (
            reconcile_restored(restored, db, datetime.now(UTC)).pending
            == "different_scope"
        )
