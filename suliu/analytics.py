"""解析获准分析的输入，核对独立证据并记录发现的采纳决定。"""

from uuid import UUID

from .analysis import records
from .analysis.judgments import assess
from .analysis.methods import METHOD_VERSION, Method, exact, measure, number
from .analytics_io import (
    Observation,
    Prepared,
    authorize,
    coverage_of,
    digest,
    document,
    note_exposure,
    prepare,
)
from .analytics_results import (
    AnalysisInput,
    PreparedResult,
    ResultRequest,
    RetainedObservation,
    analysis_input,
    prepare_result,
)
from .computation.plan import CalculationError, bind_slice
from .governance.policy import Target, Use
from .governance.records import Denied
from .lineage_records import RECORDED_INPUTS
from .model.targets import Reference
from .model.validation import Predicate
from .sources import Sources


def _actual(obs):
    return digest({"positions": obs.read.positions, "values": obs.read.members})


def _spec(prepared):
    predicate = prepared.plan.predicate
    return {
        "input": document(prepared.item),
        "filter": document(predicate) if predicate else None,
    }


def _fact(prepared, obs, role):
    spec = _spec(prepared)
    if isinstance(obs, RetainedObservation):
        spec["positions"] = list(obs.read.positions)
    evidence = records.Evidence(role, obs.prior.ref, spec, prepared.key, _actual(obs))
    if isinstance(obs, RetainedObservation):
        # 生产依据由计算端管理，留存结果的行号不能充当原始提交的位置。
        return evidence, []
    groups = {}
    for origins in obs.origins():
        for origin in origins:
            src = groups.setdefault(
                (origin.submission, origin.content),
                {
                    "contributor": len(groups),
                    **origin.coordinate,
                    "positions": [],
                    "paths": [],
                },
            )
            src["positions"].append(origin.position)
            src["paths"].append(sorted(origin.paths))
    return evidence, list(groups.values())


def _compatible(first, other):
    # 复验只对相同来源、相同解释版本的两个窗口开放，不进行成员匹配。
    if not (
        isinstance(first.item.target, Reference)
        and isinstance(other.item.target, Reference)
        and first.fixed.source == other.fixed.source
        and first.fixed.model.revision == other.fixed.model.revision
        and first.fixed.model.contract_revision == other.fixed.model.contract_revision
    ):
        raise CalculationError("incompatible_input")


def _unselected(prepared):
    return (
        prepared.plan.predicate is None
        and prepared.fixed.coverage == "complete"
        and prepared.prior.decision.permissions.positions is None
        and all(not part.scope.internal for part in prepared.fixed.parts)
    )


def _returned(tx, observation, measured):
    """回传材料中的实际取值不能仅凭另一批次和新的键成为独立观察。"""
    if not measured.ordinals:
        return False
    positions = [observation.read.positions[i] for i in measured.ordinals]
    fields = [output.path for output in observation.result.bound.plan.outputs]
    return any(
        path[: len(prefix)] == tuple(prefix)
        for (prefix,) in tx.execute(
            """SELECT DISTINCT path FROM ingestion.material
               WHERE submission_id=%s AND position=ANY(%s::bigint[])""",
            (observation.item.target.ref, positions),
        )
        for path in fields
    )


def _unseen(tx, ctx, submission):
    """曾作取证、已交付或已作为加工输入时，不再声称独立隔离。"""
    return not tx.execute(
        """WITH RECURSIVE contents AS (
            SELECT revision_id FROM storage.source_part WHERE submission_id=%(source)s
        )"""
        + RECORDED_INPUTS
        + """
        SELECT EXISTS(
             SELECT FROM analytics.evidence_origin WHERE submission_id=%(source)s
             UNION ALL SELECT FROM service.delivery_input WHERE submission_id=%(source)s
                OR content_id IN (SELECT revision_id FROM contents)
             UNION ALL SELECT FROM consumed WHERE submission_id=%(source)s
                OR content_id IN (SELECT revision_id FROM contents)
        )""",
        {
            "source": submission,
            "org": ctx.identity.organization,
            "include_results": False,
        },
    ).fetchone()[0]


def _scope_changed(prepared):
    raise Denied(
        prepared.prior.use,
        "observation_scope_changed",
        prepared.prior.decision.grant_id,
    )


class Observations:
    """一次取证内同一固定投影只读一次。任何再次对外引用都重新核实原证据的全部输入。"""

    def __init__(self, tx, sources: Sources):
        self.tx = tx
        self.sources = sources
        self.ctx = sources.ctx
        self.used: dict[str, Observation | RetainedObservation] = {}
        self.fresh: set[str] = set()
        self.rows = 0
        self.read_pending = False

    def plan(
        self, item: AnalysisInput, method: Method, predicate=None
    ) -> Prepared | PreparedResult:
        if isinstance(item, ResultRequest):
            pending = prepare_result(self.tx, self.sources, item, method, predicate)
        else:
            pending = prepare(self.tx, self.sources, item, method.fields(), predicate)
            method.check(
                bind_slice(pending.plan, pending.fixed, item.role, 0).descriptor
            )
        if (
            method.method != "frequency"
            and method.measure in pending.fixed.descriptor.key
        ):
            raise CalculationError("measure_required")
        return pending

    def read(self, pending: Prepared | PreparedResult):
        key = pending.key
        if key not in self.used:
            capacity = self.sources.db.settings.max_members
            if self.rows + len(pending.fixed.positions) > capacity:
                raise CalculationError("input_limit")
            self.read_pending = True
            actual = pending.evaluate(self.tx, self.sources)
            self.used[key] = actual
            self.read_pending = False
            self.rows += len(actual.read.slice.positions)
            if self.rows > capacity:
                raise CalculationError("input_limit")
            if note_exposure(self.tx, pending, actual):
                self.fresh.add(key)
        return self.used[key]

    def restore_plan(self, method, fact):
        spec = fact.input_spec
        item = analysis_input.validate_python(spec["input"])
        predicate = Predicate.model_validate(spec["filter"]) if spec["filter"] else None
        pending = self.plan(item, method, predicate)
        if pending.key != fact.scope_digest:
            _scope_changed(pending)
        return pending

    def restore(self, method, fact):
        pending = self.restore_plan(method, fact)
        observed = self.read(pending)
        if _actual(observed) != fact.observed_digest:
            _scope_changed(pending)
        return pending, observed

    def verify(self, claim, judgment):
        return [
            self.restore(claim.method, fact)
            for fact in records.evidence(self.tx, judgment.id)
        ]

    @property
    def inputs(self):
        return list(self.used.values())


def _register(tx, ctx, prepared, method, holdout):
    retained = isinstance(prepared, PreparedResult)
    definition = {
        "method": document(method.model_copy(update={"criterion": None})),
        "grain": prepared.fixed.descriptor.grain,
        "population": "authorized_slice",
        "input": _spec(prepared),
        "scope": prepared.key,
    }
    criterion = document(method.criterion)
    criterion["threshold"] = number(exact(criterion["threshold"]))
    confirmation = None
    if holdout:
        _compatible(prepared, holdout)
        confirmation = {"input": document(holdout.item), "scope": holdout.key}
    claim = records.resolve(
        tx,
        ctx,
        None if retained else prepared.item.revision,
        definition,
        digest(definition),
        criterion,
        digest(criterion),
        confirmation,
        result_id=prepared.item.target.ref if retained else None,
    )
    if claim.confirmation != confirmation:
        raise CalculationError("version_conflict")
    return claim


def _measure(method, obs):
    return measure(
        method, obs.descriptor, obs.read.members, truncated=obs.read.truncated
    )


def _measurement(method, obs, measured):
    value = obs.descriptor.fields["measure"].value
    return {
        "method": method.method,
        "methodVersion": METHOD_VERSION,
        "definition": document(method),
        "measure": list(method.measure),
        "grain": obs.descriptor.grain,
        "unit": getattr(value, "unit", None),
        "population": "authorized_slice",
        "counts": measured.counts,
        "result": measured.result,
        "limitations": list(measured.limitations),
        "coverage": obs.descriptor.coverage,
    }


def _response(observations, data, kind, *, claim=None, judgment_id=None):
    body = data | {
        "kind": kind,
        "resolvedInputs": [obs.item for obs in observations.inputs],
        "coverage": coverage_of(observations.inputs),
    }
    evidence = {
        "actions": ["analyze"],
        "members": 1,
        "method": data["method"],
        "methodVersion": data["methodVersion"],
        "outputs": [{"summaryDigest": digest(data), "counts": data["counts"]}],
    }
    if claim:
        refs = {
            "questionRef": str(claim.question),
            "claimRef": str(claim.id),
            "assessmentRef": str(judgment_id),
        }
        body.update(refs)
        evidence.update(refs)
    return body, evidence


def _record(observations, claim, decision, measurements, facts, judgment):
    tx = observations.tx
    prior = records.assessment(tx, claim.id)
    data = measurements | judgment.public()
    result = records.assess(
        tx,
        claim.id,
        prior.id if prior else None,
        decision,
        data,
        judgment.verdict,
        judgment.independence,
        facts,
    )
    return data, result


def analyze(observations: Observations, request):
    tx, ctx = observations.tx, observations.ctx
    decision = authorize(tx, ctx, "analyze")
    method = Method.model_validate(request.model_dump(include=set(Method.model_fields)))
    pending = observations.plan(request.inputs[0], method, request.filter)
    holdout = (
        observations.plan(request.confirmation, method)
        if request.confirmation
        else None
    )
    claim = _register(tx, ctx, pending, method, holdout) if method.criterion else None
    obs = observations.read(pending)
    measured = _measure(method, obs)
    data = _measurement(method, obs, measured)
    ref = None
    if claim:
        judgment = assess(method.criterion, measured)
        data, ref = _record(
            observations,
            claim,
            decision,
            data,
            [_fact(pending, obs, judgment.role)],
            judgment,
        )
    return _response(observations, data, "analysis", claim=claim, judgment_id=ref)


def reassess(observations: Observations, claim_id, request):
    tx, ctx = observations.tx, observations.ctx
    decision = authorize(tx, ctx, "analyze")
    claim = records.claim(tx, ctx, claim_id, change=True)
    prior = records.assessment(tx, claim_id)
    checked = observations.verify(claim, prior)
    if request.previous != prior.id:
        raise CalculationError("version_conflict")
    method = claim.method
    pending, original = checked[0]
    additional = (
        observations.plan(request.inputs[0], method) if request.inputs else None
    )
    if not additional or any(additional.key == p.key for p, _ in checked):
        # 复核原材料只增加一次判断。既有独立复验保留，不累计。
        if prior.method_version != METHOD_VERSION:
            raise CalculationError("incompatible_input")
        repeated = _measure(method, checked[-1][1])
        data = prior.measured | _measurement(method, checked[-1][1], repeated)
        data.update(independence="repeat", evidenceRole="replay")
        ref = records.assess(
            tx,
            claim.id,
            prior.id,
            decision,
            data,
            prior.verdict,
            "repeat",
            [_fact(p, obs, "replay") for p, obs in checked],
        )
    else:
        if not method.criterion.independent_by:
            raise CalculationError("incompatible_input")
        _compatible(pending, additional)
        fresh = additional.key not in observations.used and _unseen(
            tx, ctx, additional.item.target.ref
        )
        confirmation = observations.read(additional)
        first = _measure(method, original)
        other = _measure(method, confirmation)
        committed = claim.confirmation["scope"] == additional.key
        judgment = assess(
            method.criterion,
            first,
            other,
            duplicate=pending.key == additional.key,
            committed=committed,
            fresh=fresh and additional.key in observations.fresh,
            full_selection=(
                _unselected(pending)
                and _unselected(additional)
                and not _returned(tx, original, first)
                and not _returned(tx, confirmation, other)
            ),
        )
        facts = [
            _fact(pending, original, "screening"),
            _fact(additional, confirmation, judgment.role),
        ]
        data, ref = _record(
            observations,
            claim,
            decision,
            _measurement(method, confirmation, other),
            facts,
            judgment,
        )
    return _response(observations, data, "assessment", claim=claim, judgment_id=ref)


def _core(members):
    return digest(sorted(str(c) for c, (_, required) in members.items() if required))


def revise_finding(observations: Observations, body, finding=None):
    tx, ctx = observations.tx, observations.ctx
    decision = authorize(tx, ctx, "adopt_finding")
    previous = None
    prior = None
    if finding:
        core = records.find(tx, ctx, finding, change=True)
        prior = records.revision(tx, finding)
        if prior.revision != body.previous or prior.decision == "withdraw":
            raise CalculationError("version_conflict")
        previous = prior.revision
    if body.decision == "withdraw":
        # 停供无需重新扩大对旧材料的读取。
        members = prior.members
    else:
        authorize(tx, ctx, "analyze")
        members = {
            item.claim_ref: (item.assessment_ref, item.required) for item in body.claims
        }
        if prior and _core(members) != core:
            raise CalculationError("judgment_inapplicable")
        if prior and members == prior.members and body.valid_until == prior.valid_until:
            raise CalculationError("unchanged_version")
        for ref in sorted(members):
            assessment_id, required = members[ref]
            claim = records.claim(tx, ctx, ref, change=True)
            selected = records.assessment(tx, ref, assessment_id)
            observations.verify(claim, selected)
            if required and (
                selected.verdict == "refuted" or records.challenged(tx, ref)
            ):
                raise CalculationError("judgment_inapplicable")
        if not finding:
            finding = records.create(tx, ctx, _core(members))
    return records.revise(
        tx,
        finding,
        previous,
        body.decision,
        decision,
        body.basis,
        body.valid_until,
        members,
    )


def _status(tx, selection, current):
    if current.decision == "withdraw":
        return "withdrawn"
    if selection.expired:
        return "expired"
    if any(
        required and records.challenged(tx, claim_id)
        for claim_id, (_, required) in selection.members.items()
    ):
        return "review_required"
    if current.revision != selection.revision:
        return "historical"
    if any(
        required and records.assessment(tx, claim, ref).verdict != "supported"
        for claim, (ref, required) in selection.members.items()
    ):
        return "pending"
    return "active"


def _finding_revision(observations, finding, revision):
    tx, ctx = observations.tx, observations.ctx
    authorize(tx, ctx, "analyze")
    records.find(tx, ctx, finding)
    selected, current = records.versions(tx, finding, revision)
    return selected, current, _status(tx, selected, current)


def finding_value(observations, finding, revision, delivery):
    """查核特定修订和一次实发。查证本身不交付判断，不将不同重发的回执拼在一起。"""
    from . import feedback, queries

    tx, ctx = observations.tx, observations.ctx
    selected, current, status = _finding_revision(observations, finding, revision)
    for ref, (assessment, _) in selected.members.items():
        claim = records.claim(tx, ctx, ref)
        for fact in records.evidence(tx, assessment):
            observations.restore_plan(claim.method, fact)

    levels = set()
    limitations = ["no_causal_inference"]
    if delivery is None:
        limitations.append("no_delivery_selected")
    else:
        detail = queries.verify_in(tx, ctx, delivery)
        if detail.get("processing") != "finding":
            raise CalculationError("not_found")
        basis = tx.execute(
            "SELECT query_basis->'basis' FROM service.handoff WHERE id=%s", (delivery,)
        ).fetchone()[0]
        if (
            basis["findingRef"] != str(finding)
            or basis["revision"] != revision
            or basis["method"] != "finding_revision"
        ):
            raise CalculationError("not_found")
        supplied = {o["claim"] for o in basis["outputs"] if o["supplied"]}
        if not all(
            str(k) in supplied
            for k, (_, required) in selected.members.items()
            if required
        ):
            limitations.append("judgment_not_supplied")
        elif detail["evidence"] == "L0":
            levels.add("L0")
            proof = feedback.evidence(tx, ctx, delivery, complete=True)
            levels.update(proof.get("verified", ()))
        else:
            limitations.append("delivery_unconfirmed")
        if not levels - {"L0"}:
            limitations.append("no_verified_feedback")
    return {
        "findingRef": finding,
        "revision": revision,
        "currentRevision": current.revision,
        "status": status,
        "adopted": selected.decision == "adopt",
        "deliveryRef": delivery,
        "limitations": limitations,
        **{
            key: "verified" if level in levels else "unknown"
            for key, level in (
                ("delivered", "L0"),
                ("received", "L1"),
                ("used", "L2"),
                ("outcome", "L3"),
            )
        },
    }


def describe_finding(observations: Observations, finding, revision, *, for_claim=None):
    from .analytics_calculation import FindingRef, may_evaluate, structured

    tx, ctx = observations.tx, observations.ctx
    selected, current, status = _finding_revision(observations, finding, revision)
    if for_claim and for_claim not in selected.members:
        raise CalculationError("not_found")
    computable = status == "active" and (for_claim is not None or may_evaluate(tx, ctx))
    entries = []
    for ref, (assessment_id, required) in selected.members.items():
        if for_claim and not required and ref != for_claim:
            continue
        claim = records.claim(tx, ctx, ref)
        judgment = records.assessment(tx, ref, assessment_id)
        verified = observations.verify(claim, judgment)
        entry = {
            "claimRef": str(ref),
            "assessmentRef": str(assessment_id),
            "required": required,
        }
        if status in ("active", "historical", "pending") and not records.challenged(
            tx, ref
        ):
            entry.update(
                judgment=judgment.measured,
                criterion=document(claim.method.criterion),
                assessedAt=judgment.assessed_at,
            )
            if (
                computable
                and judgment.verdict == "supported"
                and (not for_claim or ref == for_claim)
            ):
                descriptor, row = structured(
                    judgment.measured,
                    entry["criterion"],
                    verified[-1][1].descriptor.fields["measure"].value,
                )
                target = FindingRef(
                    kind="finding", ref=finding, revision=revision, claim_ref=ref
                )
                entry["calculationInput"] = (
                    {"descriptor": descriptor, "row": row}
                    if for_claim
                    else {
                        "descriptor": document(descriptor),
                        "target": document(target),
                    }
                )
        if ref == for_claim and "calculationInput" not in entry:
            raise CalculationError("judgment_inapplicable")
        entries.append(entry)
    version = {
        "findingRef": str(finding),
        "revision": revision,
        "currentRevision": current.revision,
        "status": status,
    }
    return (
        version
        | {
            "claims": entries,
            "issuedAt": selected.issued_at,
            "validUntil": selected.valid_until,
        },
        version
        | {
            "actions": ["analyze", "evaluate"]
            if any("calculationInput" in e for e in entries)
            else ["analyze"],
            "method": "finding_revision",
            "members": len(entries),
            "outputs": [
                {
                    "claim": e["claimRef"],
                    "assessment": e["assessmentRef"],
                    "supplied": "judgment" in e,
                }
                for e in entries
            ],
        },
    )


def review_finding(tx, ctx, evidence):
    """服务边界再核正式版本、适用期和新反证，不能发送交接之后已停用的判断。"""
    ref = UUID(evidence["findingRef"])
    if not records.guard_delivery(tx, ctx, ref, evidence["revision"]):
        raise Denied(Use("analyze", Target(kind="domain")), "finding_changed")
    selected, current = records.versions(tx, ref, evidence["revision"])
    if (
        evidence["currentRevision"] != current.revision
        or evidence["status"] != _status(tx, selected, current)
        or any(
            row["supplied"] and records.challenged(tx, UUID(row["claim"]))
            for row in evidence["outputs"]
        )
    ):
        raise Denied(Use("analyze", Target(kind="domain")), "finding_changed")
