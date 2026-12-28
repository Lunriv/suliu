"""07.3 同版 PostgreSQL 离线恢复核对。只在隔离副本执行，不对外开放或启动服务。"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg import sql
from psycopg.types.json import Jsonb

from .database import Database
from .objects import ObjectUnavailable, Originals


@dataclass(frozen=True)
class RecoveryCheck:
    authority: str | None
    cutoff: datetime | None
    pending: str | None


def _rows(tx, table, where="true"):
    # 恢复范围只含控制事实，不从当前库覆盖旧库成员正文。
    name = sql.Identifier(*table.split("."))
    return [
        r[0]
        for r in tx.execute(
            sql.SQL("SELECT to_jsonb(t) FROM {} t WHERE {}").format(
                name, sql.SQL(where)
            )
        )
    ]


def _append(tx, table, rows):
    if rows:
        name = sql.Identifier(*table.split("."))
        tx.execute(
            sql.SQL(
                "INSERT INTO {} SELECT * FROM jsonb_populate_recordset(NULL::{},%s)"
            ).format(name, name),
            (Jsonb(rows),),
        )


def _originals(tx):
    rows = tx.execute(
        """SELECT o.id, to_jsonb(o), r.payload_bytes, encode(r.digest,'hex')
           FROM storage.original o LEFT JOIN storage.representation r ON r.id=o.representation_id"""
    )
    return {key: (data, size, digest) for key, data, size, digest in rows}


def _verify_versions(originals, stores):
    for ref, (data, size, digest) in originals.items():
        if not data["version"] or data["removing_by"]:
            return "pending_original"
        binding = (data["endpoint"], data["bucket"])
        store = stores.get(binding) if isinstance(stores, Mapping) else stores
        if not store or store.binding != binding:
            return "missing_store"
        try:
            if data["removed_by"]:
                store.verify_absent(ref, data["version"])
            else:
                store.verify(ref, data["version"], size, digest)
        except (*store.transport_errors, ObjectUnavailable, OSError):
            return "unverified_version"


def _control_scope(tx):
    """比较不可从旧副本重新推断的控制事实。授权缩减、禁令、停供及处置另行重施。"""
    tables = (
        "model.domain",
        "model.revision",
        "model.retirement",
        "model.binding",
        "ingestion.binding",
        "ingestion.recognition",
        "ingestion.source_period",
        "storage.requirement",
        "storage.representation",
        "storage.part",
        "storage.revision",
        "storage.source_part",
        "storage.adoption",
        "storage.asset",
        "storage.asset_version",
        "storage.asset_member",
        "governance.identity_link",
        "governance.judgment",
        "governance.combination_use",
        "service.release",
        "service.release_item",
        "service.selection",
        "service.product",
        "service.product_version",
        "service.product_port",
        "service.handoff",
        "service.file_attempt",
        "service.attempt_port",
        "service.delivery_input",
        "service.delivery",
        "service.disclosure_scope",
        "service.output_scope",
        "service.output_input",
        "service.output_combination",
        "service.volume_scope",
        "computation.definition",
        "computation.revision",
        "computation.result",
        "computation.production",
        "computation.production_input",
        "computation.production_combination",
        "computation.maintenance",
        "runtime.budget",
        "runtime.budget_limit",
        "runtime.meter",
        "runtime.usage",
        "runtime.charge",
        "runtime.task",
        "runtime.run",
        "runtime.cancellation",
        "runtime.attempt",
        "runtime.run_output",
        "storage.search_space",
        "storage.search_build",
        "analytics.question",
        "analytics.claim",
        "analytics.assessment",
        "analytics.exposure",
        "analytics.finding",
        "analytics.finding_revision",
        "analytics.finding_claim",
        "analytics.exploration",
        "ingestion.material",
        "ingestion.material_review",
        "ingestion.correction_review",
        "ingestion.correction_adoption",
        "service.feedback_contract",
        "service.receipt",
        "service.subscription",
        "service.subscription_base",
        "service.subscription_change",
        "service.subscription_batch",
        "service.notification_ack",
        "runtime.change_review",
        "runtime.change_sample",
        "runtime.change_decision",
    )
    # 每库一次查询。保留表归属和重复次数，库外只比较摘要，不拉取计算正文和逐端证据。
    parts = [
        sql.SQL(
            "SELECT {}, sha256(convert_to(to_jsonb(t)::text, 'UTF8')) FROM {} t{}"
        ).format(
            sql.Literal(i),
            sql.Identifier(*table.split(".")),
            sql.SQL(
                " WHERE issued_at IS NOT NULL" if table == "model.revision" else ""
            ),
        )
        for i, table in enumerate(tables)
    ]
    return tx.execute(
        sql.SQL(" UNION ALL ").join(parts) + sql.SQL(" ORDER BY 1,2")
    ).fetchall()


def reconcile_restored(
    restored: Database,
    authority: Database | None,
    through: datetime,
    *,
    store: Originals | Mapping[tuple[str, str], Originals] | None = None,
    authority_ref: str | None = None,
) -> RecoveryCheck:
    """权威库给出当前一致快照。只接受相同载体布局、交接与发布基线，差异留在隔离区复核。"""
    if authority is None:
        return RecoveryCheck(None, None, "missing_authority")
    # 对象检查在控制事务外进行。随后核对权威快照仍指向相同版本和处置事实。
    with authority.transaction() as tx:
        versions = _originals(tx)
    if problem := _verify_versions(versions, store):
        return RecoveryCheck(None, None, problem)
    with authority.transaction() as live, restored.transaction() as old:
        live.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        name, started, cutoff = live.execute(
            "SELECT current_database(),pg_postmaster_start_time(),transaction_timestamp()"
        ).fetchone()
        source = authority_ref or name
        # 只在两条同时在用的连接间排除自证。权威来源与隔离由调用方确认。
        destination = old.execute(
            "SELECT current_database(),pg_postmaster_start_time()"
        ).fetchone()
        if (name, started) == destination:
            return RecoveryCheck(source, cutoff, "same_database")
        if cutoff < through:
            return RecoveryCheck(source, cutoff, "unproven_cutoff")
        baseline = _originals(old)
        if versions != _originals(live) or baseline.keys() != versions.keys():
            return RecoveryCheck(source, cutoff, "different_scope")
        for key, (record, size, digest) in baseline.items():
            current = versions[key][0]
            if record["removing_by"]:
                return RecoveryCheck(source, cutoff, "pending_original")
            # 原件身份不可变。隔离、移除只能沿随后取得的处置凭证向前重施。
            updated = {
                k: current[k] for k in ("isolated_by", "removed_by") if not record[k]
            }
            if (record | updated, size, digest) != versions[key]:
                return RecoveryCheck(source, cutoff, "different_scope")
        if _control_scope(old) != _control_scope(live):
            return RecoveryCheck(source, cutoff, "different_scope")
        # 只接替原授权链上的缩权，不引入备份之后新授予的权限。
        previous = {r["id"]: r for r in _rows(old, "governance.grant_record")}
        grants = {r["id"]: r for r in _rows(live, "governance.grant_record")}
        for key, row in previous.items():
            if (
                key not in grants
                or (row | {"closed_at": grants[key]["closed_at"]}) != grants[key]
                or row["closed_at"]
                and row != grants[key]
            ):
                return RecoveryCheck(source, cutoff, "different_grants")
        successors = {r["previous"]: r for r in grants.values() if r["previous"]}
        narrowed = []
        for key in previous:
            if key in successors and successors[key]["id"] not in previous:
                while key in successors:
                    narrowed.append(successors[key])
                    key = successors[key]["id"]
        additions = {}
        for table, key, where in (
            ("governance.restriction", "id", "true"),
            (
                "governance.audit",
                "id",
                "action IN ('withdraw','restrict','close','narrow','dispose_representation','verify_disposition','withdraw_release') AND result='allowed'",
            ),
            ("storage.disposal", "decision_id", "true"),
            ("governance.disposition", "decision_id", "true"),
            ("service.supply_stop", "selection_id", "true"),
        ):

            def index(rows, key=key):
                return {(r[key], r.get("release_id")): r for r in rows}

            current = index(_rows(live, table, where))
            known = index(_rows(old, table, where))
            if any(current.get(k) != r for k, r in known.items()):
                return RecoveryCheck(source, cutoff, "different_history")
            additions[table] = [row for k, row in current.items() if k not in known]
        linked = previous.keys() | {row["id"] for row in narrowed}
        if any(
            a["grant_id"] and a["grant_id"] not in linked
            for a in additions["governance.audit"]
        ):
            return RecoveryCheck(source, cutoff, "different_grants")
        for key, row in previous.items():
            if row != grants[key]:
                old.execute(
                    "UPDATE governance.grant_record SET closed_at=%s WHERE id=%s",
                    (grants[key]["closed_at"], key),
                )
        _append(old, "governance.grant_record", narrowed)
        for table, rows in additions.items():
            _append(old, table, rows)
        for proof in sorted(
            additions["storage.disposal"], key=lambda p: p["performed_at"]
        ):
            params = (proof["representation_id"], proof["positions"])
            if UUID(proof["representation_id"]) in versions:
                if proof["positions"] != [0]:
                    raise ValueError("unresolved_original_scope")
                column = "isolated_by" if proof["action"] == "isolate" else "removed_by"
                old.execute(
                    sql.SQL("UPDATE storage.original SET {}=%s WHERE id=%s").format(
                        sql.Identifier(column)
                    ),
                    (proof["decision_id"], proof["representation_id"]),
                )
            elif proof["action"] == "isolate":
                old.execute(
                    "UPDATE storage.member SET isolated_by=%s WHERE representation_id=%s AND position=ANY(%s::bigint[])",
                    (proof["decision_id"], *params),
                )
            else:
                old.execute(
                    "DELETE FROM storage.member WHERE representation_id=%s AND position=ANY(%s::bigint[])",
                    params,
                )
        positions = "SELECT representation_id,position,isolated_by FROM storage.member ORDER BY 1,2"
        if (
            _originals(old) != versions
            or old.execute(positions).fetchall() != live.execute(positions).fetchall()
        ):
            raise ValueError("unresolved_restored_positions")
        return RecoveryCheck(source, cutoff, None)
