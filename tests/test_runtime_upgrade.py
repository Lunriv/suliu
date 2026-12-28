"""旧交付保持原依据。升级不推定存在任务、回传、订阅或费用。"""

from decimal import Decimal
from shutil import copyfile

import psycopg

from suliu.database import Database
from suliu.migrate import MIGRATIONS, upgrade
from suliu.operations import reserve

from . import conftest
from . import test_governance as g
from . import test_runtime as work
from . import test_runtime_budget as budgets
from .test_adoption_upgrade import copy_history
from .test_feedback import put
from .test_postgres import db_settings
from .test_service import get, known, permissions, query, service_app

client = g.client
db = g.db
legacy_db = conftest.postgres


def test_old_delivery_survives_upgrade_without_manufacturing_evidence(
    client, db, legacy_db, tmp_path
):
    ref = str(g.load_batch(client))
    g.grant(client, "submission", ref, permissions())
    delivery = query(client, known(ref, ("name",)))["deliveryRef"]
    before = get(client, "deliveries/" + delivery)
    for script in sorted(MIGRATIONS.glob("*.sql"))[:24]:
        copyfile(script, tmp_path / script.name)
    assert len(upgrade(legacy_db, directory=tmp_path)) == 24
    copy_history(db, legacy_db)
    added = upgrade(legacy_db)
    assert "0032_runtime.sql" in added and "0035_feedback.sql" in added
    assert upgrade(legacy_db) == []
    with psycopg.connect(legacy_db) as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM runtime.task),
                      (SELECT count(*) FROM runtime.meter),
                      (SELECT count(*) FROM service.subscription),
                      (SELECT count(*) FROM service.feedback_contract),
                      (SELECT count(*) FROM service.receipt)"""
        ).fetchone() == (0, 0, 0, 0, 0)
    settings = db.settings.model_copy(
        update={"database_url": type(db.settings.database_url)(legacy_db)}
    )
    with g.TestClient(service_app(settings)) as api:
        assert get(api, "deliveries/" + delivery) == before
        g.grant(api, "domain", None, {"actions": work.RIGHTS})
        ticket = work.submit(api, work.scheduled("first"))
    with g.TestClient(service_app(settings)) as api:
        assert get(api, "runs/" + ticket["runRef"])["status"] == "completed"
        assert get(api, "deliveries/" + delivery) == before


def test_upgrade_keeps_unsettled_claim_and_charges_resumed_attempt_separately(
    settings, legacy_db, tmp_path
):
    for script in sorted(MIGRATIONS.glob("*.sql"))[:35]:
        copyfile(script, tmp_path / script.name)
    assert upgrade(legacy_db, tmp_path)[-1] == "0035_feedback.sql"
    legacy = Database(
        db_settings(
            settings, legacy_db, max_request_bytes=24000, max_response_bytes=8192
        )
    )
    with g.TestClient(service_app(legacy.settings)) as api:
        work.enable(api)
        account = budgets.create_budget(
            api, amount="2", kind="evaluation", maxConcurrency=None
        )
        owner = g.ctx()
        request = work.WorkRequest.model_validate(budgets.CONTEXT | work.scheduled("v"))
        ticket, _ = work.Operations(legacy).register(
            owner, request, work.Ticket.model_validate
        )
        run = ticket.runRef
        # 0035 只记录已认领和预留，无法证明执行是否开始。
        with legacy.transaction() as tx:
            (attempt,) = tx.execute(
                """INSERT INTO runtime.attempt (run_id,port,number)
                   VALUES (%s,'v',1) RETURNING id""",
                (run,),
            ).fetchone()
            reserve(
                tx,
                owner,
                attempt,
                {"evaluations": Decimal(1)},
                purpose_kind="evaluation",
            )
            tx.execute("UPDATE runtime.run SET status='running' WHERE id=%s", (run,))
        assert budgets.balance(api, account)["pending"] == "1"

    assert upgrade(legacy_db)[0] == "0036_metered_execution.sql"
    with g.TestClient(service_app(legacy.settings)) as api:
        before = get(api, f"runs/{run}")
        (old,) = before["attempts"]
        assert old["attemptRef"] == str(attempt) and old["outcome"] == "interrupted"
        assert old["finishedAt"] and old["actual"] is None
        assert before["remaining"] == ["v"] and not before["outputs"]
        assert budgets.balance(api, account)["pending"] == "1"
        put(api, f"tasks/{ticket.taskRef}/attempts", {"runRef": str(run)}, status=202)
        after = get(api, f"runs/{run}")
        assert after["status"] == "completed" and after["remaining"] == []
        assert [item["port"] for item in after["outputs"]] == ["v"]
        prior, fresh = after["attempts"]
        assert prior == old and fresh["attemptRef"] != str(attempt)
        assert fresh["outcome"] == "produced" and fresh["actual"] == "1"
        balance = budgets.balance(api, account)
        assert balance["pending"] == balance["settled"] == "1"
        assert balance["available"] == "0"
