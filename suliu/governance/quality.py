"""按阶段和用途选择已签发的质量规则。分母按候选中的逻辑出现次数计算，来源差额单列。"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from ..database import Session
from ..model.comparison import compare_contract, predicate_operation
from ..model.descriptor import DataDescriptor, Name, Path, Spec
from ..model.validation import Predicate

Stage = Literal["adoption", "publication"]


class QualityRule(Spec):
    stage: Stage = "adoption"
    require_approval: StrictBool = False
    purpose: Name
    expected: StrictInt | None = Field(default=None, ge=0)
    eligibility: Predicate | None = None
    predicate: Predicate | None = None
    minimum_percent: StrictInt = Field(default=100, ge=0, le=100)
    accept_lower_bound: StrictBool = False
    allow_empty: StrictBool = False
    valid_until: AwareDatetime | None = None


class QualityPolicy(Spec):
    quality: QualityRule | tuple[QualityRule, ...] | None = Field(
        None,
        description="单条规则或按阶段、用途唯一的规则列表。同一阶段有要求时，只能使用匹配本次用途的规则。",
    )

    @property
    def checks(self):
        return (
            (self.quality,)
            if isinstance(self.quality, QualityRule)
            else self.quality or ()
        )

    @model_validator(mode="after")
    def distinct_rules(self) -> Self:
        if self.quality == () or len(
            {(r.stage, r.purpose) for r in self.checks}
        ) != len(self.checks):
            raise ValueError("expected distinct stage and purpose")
        return self

    def requires(self, stage: Stage):
        return any(r.stage == stage for r in self.checks)

    def rule_for(self, stage: Stage, purpose: str):
        return next(
            (r for r in self.checks if r.stage == stage and r.purpose == purpose), None
        )


class Observation(Spec):
    total: int | None
    passed: int
    failed: int
    unknown: int
    unchecked: int
    excluded: int = 0
    undetermined: int = 0

    def gaps(self):
        gaps = [
            key
            for key in ("unknown", "unchecked", "undetermined")
            if getattr(self, key)
        ]
        if self.total is None:
            gaps.append("unknown_total")
        return gaps

    def rates(self):
        """只展示已证界限，正式判断使用整数运算。"""
        if not self.total:
            return None
        decided = self.passed + self.failed
        return {
            "checked": (decided + self.unknown) / self.total,
            "decidable": decided / self.total,
            "lower": self.passed / self.total,
            "upper": (self.total - self.failed) / self.total,
        }

    def verdict(self, rule: QualityRule, purpose: str, at: datetime) -> str:
        if rule.purpose != purpose or (rule.valid_until and at >= rule.valid_until):
            return "rule_inapplicable"
        if self.total is None:
            return "insufficient_evidence"
        if rule.expected is not None and self.total != rule.expected:
            return "control_count_mismatch"
        if not self.total:
            if self.excluded:
                return "no_applicable_members"
            return "passed" if rule.allow_empty else "empty_not_allowed"
        threshold = self.total * rule.minimum_percent
        if (self.total - self.failed) * 100 < threshold:
            return "quality_failed"
        if self.passed * 100 >= threshold and (
            rule.accept_lower_bound or not (self.unchecked or self.unknown)
        ):
            return "passed"
        return "insufficient_evidence"


class QualitySummary(Spec):
    purpose: Name
    unit: Literal["occurrence"] = "occurrence"
    observation: Observation
    rates: dict[str, float] | None
    inherited: int | None
    rechecked: int | None
    evidence_until: AwareDatetime | None

    @classmethod
    def summarize(cls, purpose, obs, rechecked, until):
        # 计量单位是逻辑出现，沿用数包括已证排除项。旧记录没有重核数时不推定。
        count = (
            obs.passed
            + obs.failed
            + obs.unknown
            + obs.unchecked
            + obs.excluded
            + obs.undetermined
        )
        return cls(
            purpose=purpose,
            unit="occurrence",
            observation=obs,
            rates=obs.rates(),
            inherited=count - rechecked if rechecked is not None else None,
            rechecked=rechecked,
            evidence_until=until,
        )


def quality_item(row):
    """按原要求解释当时的判断。永不返回规则正文、隐藏条件、逐项例外或来源差额。"""
    row.pop("cutoff")
    rules = row.pop("rules")
    observation = row.pop("observation")
    if rules is None:
        del row["verdict"]
        return row
    rule = QualityPolicy(quality=rules).rule_for(row["stage"], row["purpose"])
    row.update(
        minimumPercent=rule.minimum_percent,
        expected=rule.expected,
        acceptLowerBound=rule.accept_lower_bound,
        allowEmpty=rule.allow_empty,
        requireApproval=rule.require_approval,
    )
    if observation is not None:
        obs = Observation(
            **{k: observation[k] for k in Observation.model_fields if k in observation}
        )
        row["quality"] = QualitySummary.summarize(
            row["purpose"],
            obs,
            observation.get("rechecked"),
            observation.get("evidence_until") or rule.valid_until,
        )
    return row


@dataclass(frozen=True)
class Evidence:
    judgment: UUID
    content: UUID
    rule: QualityRule
    descriptor: DataDescriptor
    count: int
    observation: dict
    sources: dict
    expires: datetime | None
    origin_content: UUID | None = None


def prior_evidence(tx, dataset, scope, *, selection=None, content=None, judgment=None):
    """只沿确定选择或指定内容版找前次依据，不能按阈值挑选历史成功记录。"""
    if not selection and not content:
        return None
    row = tx.execute(
        """
        SELECT j.id,j.content_id,q.rules->'quality',m.body->'descriptor',r.member_count,
               j.observation,a.details->'sources',origin.observation->'exceptions',j.stage,a.purpose,origin.content_id
        FROM governance.judgment j
        JOIN storage.requirement q ON q.id=j.requirement_id
        JOIN storage.revision r ON r.id=j.content_id
        JOIN model.revision m ON m.id=r.model_revision
        JOIN governance.audit a ON a.id=j.decision_id
        LEFT JOIN governance.judgment origin ON origin.id=(j.observation->>'evidence_ref')::uuid
        WHERE r.dataset_id=%s AND r.scope_key=%s AND j.kind='assessment'
          AND j.content_id=coalesce(%s::uuid,(SELECT revision_id FROM storage.adoption WHERE id=%s))
          AND (%s::uuid IS NULL OR j.id=%s)
        ORDER BY j.assessed_at DESC LIMIT 1
    """,
        (dataset, scope, content, selection, judgment, judgment),
    ).fetchone()
    if not row:
        return None
    (
        ref,
        version,
        raw,
        descriptor,
        count,
        obs,
        sources,
        original,
        stage,
        purpose,
        origin_content,
    ) = row
    if original is not None:
        obs["exceptions"] = original
    rule = QualityPolicy(quality=raw).rule_for(stage, purpose)
    expires = (
        datetime.fromisoformat(obs["evidence_until"])
        if obs.get("evidence_until")
        else rule.valid_until
    )
    return Evidence(
        ref,
        version,
        rule,
        DataDescriptor.model_validate(descriptor),
        count,
        obs,
        sources,
        expires,
        origin_content,
    )


@dataclass(frozen=True)
class Change:
    """prior 为可证明对应的旧版位置。fields 为 None 时无逐字段继承依据。"""

    prior: int | None
    fields: tuple[Path, ...] | None = ()


@dataclass(frozen=True)
class Recheck:
    prior: Evidence | None
    inherited: dict[int, str]
    inspect: dict[int, str]
    removed: tuple[int, ...]
    same_scope: bool
    aggregate: Observation | None = None

    @property
    def inherited_count(self):
        return self.prior.count if self.aggregate else len(self.inherited)

    def outstanding(self, rule: QualityRule) -> Observation:
        """尚未补查时，能确认入选的记未检，其余待定资格不补进分母。"""
        return self.finish(
            "undetermined"
            if rule.eligibility and reason != "predicate"
            else "unchecked"
            for reason in self.inspect.values()
        ).observation

    def finish(self, results, *, complete=True):
        if self.aggregate:
            old = self.aggregate
            total = old.passed + old.failed + old.unknown + old.unchecked
            obs = old.model_copy(
                update={"total": total if complete and not old.undetermined else None}
            )
            return QualityAssessment(self, obs, {})
        marks = self.inherited | dict(zip(self.inspect, results, strict=True))
        counts = Counter(marks.values())
        total = (
            None
            if not complete or counts["undetermined"]
            else len(marks) - counts["excluded"]
        )
        observation = Observation(
            total=total,
            passed=counts["passed"],
            failed=counts["failed"],
            unknown=counts["unknown"],
            unchecked=counts["unchecked"],
            excluded=counts["excluded"],
            undetermined=counts["undetermined"],
        )
        return QualityAssessment(self, observation, marks)


@dataclass(frozen=True)
class QualityAssessment:
    plan: Recheck
    observation: Observation
    marks: dict[int, str]

    @property
    def reference(self):
        old = self.plan.prior
        if (
            old
            and self.plan.same_scope
            and not self.plan.inspect
            and self.plan.inherited_count
        ):
            return old.observation.get("evidence_ref", str(old.judgment))
        return None

    def verdict(self, rule, purpose, at):
        prior = self.plan.prior
        if self.plan.inherited_count and prior.expires and at >= prior.expires:
            return "insufficient_evidence"
        return self.observation.verdict(rule, purpose, at)

    def expires_at(self, rule):
        expires = rule.valid_until
        old = self.plan.prior
        if self.plan.inherited_count and old.expires:
            return min(expires, old.expires) if expires else old.expires
        return expires

    def evidence(self, rule):
        # 通过是完整观测中的补集。例外按判断的逻辑位置成组，不为成员维护状态。
        groups = {}
        for i, mark in sorted(self.marks.items()):
            if mark != "passed":
                groups.setdefault(mark, []).append(i)
        old = self.plan.prior
        expires = self.expires_at(rule)
        return {
            "evidence_until": expires.isoformat() if expires else None,
            "prior": str(old.judgment) if self.plan.inherited_count else None,
            "rechecked": len(self.plan.inspect),
            **(
                {"evidence_ref": self.reference}
                if self.reference
                else {"exceptions": groups}
            ),
        }


def _method(old, new, before, after):
    if not old or not new:
        return old is new
    if old.key != new.key:
        return False
    return not compare_contract(before, after, (predicate_operation(old.path, old.op),))


def _touches(paths, condition):
    if not condition:
        return False
    field = condition.path
    return any(
        field[: len(path)] == path or path[: len(field)] == field for path in paths
    )


def assess_quality(
    prior: Evidence | None,
    rule: QualityRule,
    descriptor: DataDescriptor,
    changes: list[Change],
    at: datetime,
) -> Recheck:
    """按对应和真实依赖求观察范围，阈值、用途、控制数始终由当前规则重新裁定。"""
    inspect = {}
    inherited = {}
    before = {}
    expired = prior and prior.expires and at >= prior.expires
    original = range(prior.count if prior else 0)
    same_scope = len(original) == len(changes) and all(
        c.prior == i for i, c in enumerate(changes)
    )
    if prior:
        old = prior.rule
        selection_ok = _method(
            old.eligibility, rule.eligibility, prior.descriptor, descriptor
        )
        method_ok = _method(old.predicate, rule.predicate, prior.descriptor, descriptor)
        obs = prior.observation
        # 整体证明可直接引用，包括只有汇总而没有逐项依据的旧判断。
        if (
            same_scope
            and not expired
            and selection_ok
            and method_ok
            and all(c.fields == () for c in changes)
        ):
            aggregate = Observation(
                **{k: obs[k] for k in Observation.model_fields if k in obs}
            )
            return Recheck(prior, {}, {}, (), True, aggregate)
        if "exceptions" in obs:
            before = dict.fromkeys(range(prior.count), "passed")
            for mark, indices in obs["exceptions"].items():
                before.update(dict.fromkeys(indices, mark))
        else:
            # 仅当所有成员的判定相同时，才能从汇总还原逐项结果。
            for mark in ("passed", "failed", "unknown"):
                if obs[mark] == prior.count:
                    before = dict.fromkeys(range(prior.count), mark)
    for i, change in enumerate(changes):
        pos = change.prior
        if not prior or pos is None:
            inspect[i] = "new_occurrence"
        elif expired:
            inspect[i] = "expired"
        elif change.fields is None:
            inspect[i] = "replacement"
        elif pos not in before:
            inspect[i] = "missing_evidence"
        elif not selection_ok or _touches(change.fields, rule.eligibility):
            inspect[i] = "eligibility"
        elif before[pos] != "excluded" and (
            not method_ok or _touches(change.fields, rule.predicate)
        ):
            inspect[i] = "predicate"
        else:
            inherited[i] = before[pos]
    related = {c.prior for c in changes}
    return Recheck(
        prior,
        inherited,
        inspect,
        tuple(i for i in original if i not in related),
        same_scope,
    )


def record_judgment(
    tx: Session,
    content: UUID,
    requirements: UUID,
    decision: UUID,
    assessment: QualityAssessment,
    rule: QualityRule,
    gaps: list[dict],
    verdict: str,
    approval: UUID | None = None,
) -> UUID:
    return tx.execute(
        """
        INSERT INTO governance.judgment(content_id,requirement_id,decision_id,stage,verdict,basis_id,observation)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """,
        (
            content,
            requirements,
            decision,
            rule.stage,
            verdict,
            approval,
            Jsonb(
                {
                    "unit": "occurrence",
                    "gaps": gaps,
                    **assessment.observation.model_dump(),
                    **assessment.evidence(rule),
                }
            ),
        ),
    ).fetchone()[0]


def record_approval(tx, content, requirement, decision, stage, assessment):
    """批准只引用同范围的正式判断，不另造一份观察。"""
    return tx.execute(
        """INSERT INTO governance.judgment(content_id,requirement_id,decision_id,stage,kind,basis_id,verdict)
        VALUES (%s,%s,%s,%s,'approval',%s,'passed') RETURNING id""",
        (content, requirement, decision, stage, assessment),
    ).fetchone()[0]


def decision_basis(tx, ref, content, requirement, rule, kind):
    """选择批准或原判时固定全部适用条件。时效与当前取证权在使用时核定。"""
    row = tx.execute(
        """SELECT CASE WHEN j.kind='approval' THEN j.basis_id ELSE j.id END
           FROM governance.judgment j JOIN governance.audit a ON a.id=j.decision_id
           WHERE j.id=%s AND j.kind=%s AND j.content_id=%s AND j.requirement_id=%s
             AND j.stage=%s AND a.purpose=%s AND j.verdict='passed'""",
        (ref, kind, content, requirement, rule.stage, rule.purpose),
    ).fetchone()
    return row[0] if row else None
