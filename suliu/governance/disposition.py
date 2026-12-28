"""M06 只核定具体责任项。未决由原禁令下的实物位置和实际发放反查。"""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, model_validator

from ..model.descriptor import Name, Spec
from .records import GrantError


class LocalProof(Spec):
    kind: Literal["local"]
    receipt: UUID
    holder: Name


class ExternalProof(Spec):
    kind: Literal["external"]
    delivery: UUID
    holder: Name
    evidence: Name
    observed_at: AwareDatetime
    outcome: Literal["notified", "partial", "isolated", "erased"]
    outstanding: Name | None = None

    @model_validator(mode="after")
    def scope(self) -> Self:
        if (
            not self.evidence.strip()
            or self.outcome in ("partial", "notified")
            and not (self.outstanding or "").strip()
        ):
            raise ValueError("material or outstanding scope required")
        return self


class Verification(Spec):
    withdrawal_ref: UUID
    item: UUID
    holder: str
    decision: UUID
    observed_at: datetime
    outcome: str
    outstanding: str | None
    verified: bool


def record(tx, order, decision, proof, effective, *, local=None, delivery=None):
    if isinstance(proof, LocalProof):
        if not local or local["holder"] != proof.holder:
            raise GrantError("not_found")
        receipt, item = proof.receipt, None
        at = local["at"]
        outcome = "erased" if local["action"] == "erase" else "isolated"
        evidence = str(receipt)
        remaining = None if outcome == "erased" else "local_erasure"
    else:
        if not delivery or delivery["recipient"] != proof.holder:
            raise GrantError("not_found")
        if not delivery["confirmedAt"] or (
            proof.outcome == "erased"
            and (
                delivery.get("file", {}).get("pending")
                or "member_correspondence" in delivery["missing"]
            )
        ):
            raise GrantError("unconfirmed_delivery")
        receipt, item = None, proof.delivery
        at, outcome, evidence, remaining = (
            proof.observed_at,
            proof.outcome,
            proof.evidence,
            proof.outstanding,
        )
        if (
            at
            < max(
                effective,
                delivery["confirmedAt"],
                delivery.get("observedAt", effective),
            )
            or at > tx.execute("SELECT clock_timestamp()").fetchone()[0]
        ):
            raise GrantError("evidence_time")
        if outcome == "isolated" and not remaining:
            remaining = "external_erasure"
    tx.execute(
        """INSERT INTO governance.disposition
        (restriction_id,disposal_id,delivery_id,holder,decision_id,outcome,evidence,observed_at,outstanding)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            order,
            receipt,
            item,
            proof.holder,
            decision,
            outcome,
            evidence,
            at,
            remaining,
        ),
    )
    return Verification(
        withdrawal_ref=order,
        item=receipt or item,
        holder=proof.holder,
        decision=decision,
        observed_at=at,
        outcome=outcome,
        outstanding=remaining,
        verified=remaining is None,
    )
