"""逐轮迁移及回滚。用真实可读取对象核实数据库拒绝错误归属和冲突引用。"""

from shutil import copyfile

import psycopg
import pytest
from psycopg import errors

from suliu.migrate import MIGRATIONS, upgrade

from . import test_adoption as a
from . import test_governance as g
from .test_calculations import post
from .test_materializations import later
from .test_virtual import start

base_db = a.base_db
db = a.db
client = g.client


def test_upgrade_each_computation_step_and_rollback(postgres, tmp_path):
    scripts = sorted(MIGRATIONS.glob("*.sql"))
    for script in scripts[:24]:
        copyfile(script, tmp_path / script.name)
    assert upgrade(postgres, tmp_path) == [s.name for s in scripts[:24]]
    for script in scripts[24:31]:
        copyfile(script, tmp_path / script.name)
        assert upgrade(postgres, tmp_path) == [script.name]
        assert upgrade(postgres, tmp_path) == []
    failed = tmp_path / "0032_failure.sql"
    failed.write_text(
        "CREATE TABLE computation.abort_test(i integer); SELECT 1/0;", encoding="utf-8"
    )
    with pytest.raises(errors.DivisionByZero):
        upgrade(postgres, tmp_path)
    with psycopg.connect(postgres) as tx:
        assert tx.execute(
            "SELECT to_regclass('computation.abort_test'),count(*) FROM platform_migration"
        ).fetchone() == (None, 31)
    assert upgrade(postgres) == [s.name for s in scripts[31:]]
    assert not upgrade(postgres)


def test_reject_wrong_parent_mixed_inputs_and_duplicate_grants(client, db):
    _, model, req, target, _, doc = start(client, db)
    req["outputs"] = [{"key": "port", "mode": "reference", "expiresAt": later()}]
    ref = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    sent = post(client, "deliveries", {"kind": "result", "resultRef": ref})
    candidate = {
        "requirement": target["requirement"],
        "expectedSelection": None,
        "modelRevision": model,
        "basis": "verified",
        "resultRef": ref,
    }
    content = a.adopt(client, target["dataset"], candidate)["content"]
    dsn = db.settings.database_url.get_secret_value()
    with psycopg.connect(dsn) as tx:
        revision = doc["revision"]
        (other,) = (
            tx.execute("""INSERT INTO computation.definition(domain_id,namespace,short_key)
          SELECT domain_id,namespace,'other' FROM computation.definition RETURNING ref""").fetchone()
        )
        with pytest.raises(errors.ForeignKeyViolation), tx.transaction():
            tx.execute(
                """INSERT INTO computation.revision(definition_id,previous_id,number,body,decision_id)
                SELECT %s,ref,2,body,decision_id FROM computation.revision WHERE ref=%s""",
                (other, revision),
            )
        with pytest.raises(errors.UniqueViolation), tx.transaction():
            tx.execute(
                """INSERT INTO governance.grant_record
                (organization,domain_key,subject,actor,delegation,role_key,purpose,calculation_id,
                 permissions,valid_from,valid_until,basis)
                SELECT organization,domain_key,subject,actor,delegation,role_key,purpose,calculation_id,
                 permissions,valid_from,valid_until,basis FROM governance.grant_record
                 WHERE calculation_id=%s AND closed_at IS NULL""",
                (revision,),
            )
        for statement, params in [
            (
                "UPDATE governance.grant_record SET computation_id=%s WHERE calculation_id=%s",
                (other, revision),
            ),
            (
                "UPDATE computation.production SET result_id=%s WHERE content_id=%s",
                (ref, content),
            ),
            (
                "UPDATE computation.production_input SET content_id=%s WHERE result_id=%s",
                (content, ref),
            ),
            (
                "UPDATE storage.revision SET virtual_calculation=%s WHERE id=%s",
                (revision, content),
            ),
            (
                "UPDATE storage.representation SET submission_id=(SELECT id FROM ingestion.submission LIMIT 1) WHERE result_id=%s",
                (ref,),
            ),
            (
                "UPDATE service.delivery_input SET model_revision=%s WHERE result_id=%s",
                (model, ref),
            ),
        ]:
            with pytest.raises(errors.CheckViolation), tx.transaction():
                tx.execute(statement, params)
        with pytest.raises(errors.ForeignKeyViolation), tx.transaction():
            tx.execute(
                """UPDATE service.output_input SET output_key='wrong'
                WHERE delivery_id=%s""",
                (sent["deliveryRef"],),
            )
