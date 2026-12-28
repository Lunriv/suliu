"""从原查询的依赖记录推导影响范围，无需数据正文或筛选参数值。"""

from collections import Counter
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictInt, model_validator

from ..model.descriptor import Name, Path, Spec


class Start(Spec):
    kind: Literal[
        "source",
        "submission",
        "result",
        "computation",
        "calculation",
        "dataset",
        "content",
        "delivery",
        "mapping",
        "release",
        "supply_selection",
    ]
    ref: UUID
    binding: StrictInt | None = Field(None, gt=0, le=2**63 - 1)


class Scope(Spec):
    path: Path | None = None
    position: StrictInt | None = Field(None, ge=0, le=2**63 - 1)
    subject: Name | None = None
    purpose: Name | None = None


class QualityTarget(Spec):
    binding: None = None
    kind: Literal["judgment", "selection", "content"]
    ref: UUID


class QualityScope(Spec):
    purpose: Name | None = None


class QualityStart(Spec):
    target: QualityTarget
    scope: QualityScope = QualityScope()


class Selection(Spec):
    target: Start
    scope: Scope = Scope()

    @model_validator(mode="after")
    def local_coordinates(self) -> Self:
        target, scope = self.target, self.scope
        if target.kind != "source" and target.binding is not None:
            raise ValueError("binding_requires_source")
        if (
            target.kind not in ("submission", "content", "result")
            and scope.position is not None
        ):
            raise ValueError("position_requires_submission")
        if target.kind == "source" and scope.path and target.binding is None:
            raise ValueError("field_requires_binding")
        if (
            target.kind
            in ("mapping", "release", "supply_selection", "computation", "calculation")
            and scope.path
        ):
            raise ValueError("mapping_has_no_field_scope")
        if target.kind == "delivery" and scope != Scope():
            raise ValueError("delivery_already_fixed")
        return self


class Instruction(Selection):
    action: Literal["stop_use"]
    instruction_ref: Name
    issued_at: AwareDatetime

    @model_validator(mode="after")
    def supply_only(self) -> Self:
        if self.target.kind in ("delivery", "release", "supply_selection"):
            raise ValueError("supply_target_required")
        return self


def affected_scope(scope: Scope, descriptor, received: int | None):
    """未知局部位置不能作为独立证明。保留仍可核准的其余界限。"""
    changes = {}
    path = scope.path
    while path:
        try:
            descriptor.field(path)
            break
        except KeyError:
            path = path[:-1] or None
            changes["path"] = path
    if scope.position is not None and (received is None or scope.position >= received):
        changes["position"] = None
    return scope.model_copy(update=changes), list(changes)


def dependencies(row, path: Path | None):
    """同一叶可通过多项输出和条件影响一次交付，按路径汇集理由。"""
    reasons = {tuple(p): [] for p in row["dependencies"]}
    plan = row["query_basis"]
    for output in plan["outputs"]:
        key = output["key"]
        op = "expression" if output["add"] else "projection"
        for leaf in row["origins"][key]:
            if tuple(leaf) not in reasons:
                continue
            entries = reasons[tuple(leaf)]
            entries.append({"operation": op, "output": key})
            if plan["distinct"]:
                entries.append({"operation": "distinct", "output": key})
    if (condition := plan["predicate"]) and tuple(condition["path"]) in reasons:
        reasons[tuple(condition["path"])].append(
            {"operation": "filter", "op": condition["op"]}
        )
    for condition in row["internal"]:
        if tuple(condition["path"]) not in reasons:
            continue
        reasons[tuple(condition["path"])].append(
            {"operation": "internal_filter", "op": condition["op"]}
        )
    return [
        {"path": leaf, "reasons": entries}
        for leaf, entries in reasons.items()
        if not path or leaf[: len(path)] == path
    ]


def _processed_dependencies(entry, leaves, path, internal=()):
    result = []
    for leaf in leaves:
        if path and tuple(leaf[: len(path)]) != path:
            continue
        reasons = [
            {"operation": "processing", "output": output["key"]}
            for output in entry["outputs"]
            if leaf in output["dependencies"]
        ]
        predicate = entry.get("predicate")
        if predicate and predicate["path"] == leaf:
            reasons.append({"operation": "filter", "op": predicate["op"]})
        for condition in (*entry["internal"], *internal):
            if condition["path"] == leaf:
                reasons.append({"operation": "internal_filter", "op": condition["op"]})
        if entry["outputs"] and not reasons:
            continue
        result.append({"path": leaf, "reasons": reasons})
    return result


def _processed_item(row, item, path, granularity):
    """加工端只有实际输出依赖。不可将完整加工依据、筛选值或排名原文当查询公开。"""
    query = row["query_basis"]
    basis = query.get("basis", {})
    summary = {"processing": query.get("processing", "content")}
    for key in (
        "method",
        "methodVersion",
        "build",
        "questionRef",
        "claimRef",
        "assessmentRef",
        "nature",
        "evidenceRole",
        "independence",
        "newObservation",
        "findingRef",
        "revision",
        "explorationRef",
        "workRef",
    ):
        if key in basis and basis[key] is not None:
            summary[key] = basis[key]
    if row["calculation_id"]:
        summary["calculation"] = row["calculation_id"]
    if row.get("retrieval"):
        summary["retrieval"] = row["retrieval"]
    entries = row["processed_inputs"] or []
    inputs = {(e["role"], e["ordinal"]): e for e in entries}
    outputs = row["processed_outputs"] or []
    supplied = {output["key"] for output in outputs}
    for entry in entries:
        entry["outputs"] = [o for o in entry["outputs"] if o["key"] in supplied]
    for part in row["parts"] or ():
        entry = inputs[part["inputRole"], part["inputOrdinal"]]
        part["dependencies"] = _processed_dependencies(
            entry, part["dependencies"], path, part.pop("internal")
        )
        if granularity != "member":
            for key in ("positions", "logical", "slicePositions"):
                part.pop(key, None)
    for entry in entries:
        entry["dependencies"] = _processed_dependencies(
            entry, entry["dependencies"], None if entry["inherited"] else path
        )
        entry.pop("predicate", None)
        entry.pop("internal")
        for output in entry["outputs"]:
            output.pop("dependencies")
    item.update(
        query=summary,
        processingInputs=entries,
        processedOutputs=outputs,
        disclosureDecision=row["disclosure_id"],
        truncated=row["truncated"],
        coverage=row["coverage"],
    )
    if row["parts"]:
        item["contributions"] = row["parts"]
    if row["search_hits"] is not None:
        item["searchHits"] = row["search_hits"]
    return item


def trace_item(row, path, granularity):
    confirmed = row["confirmed_at"] is not None
    observed = row["interruption"]
    missing = []
    if confirmed:
        observed = "complete"
        missing.append("external_receipt")
    elif row.get("unknown_position"):
        observed = "unconfirmed"
    elif observed not in ("not_started", "headers_only"):
        observed = observed or (
            "in_flight_or_unconfirmed" if row["sending_at"] else "unconfirmed"
        )
        missing.append("transmission_extent")
    if row.get("unknown_position"):
        missing.append("member_correspondence")
    item = {
        "deliveryRef": row["id"],
        "recipient": row["recipient"],
        "purpose": row["purpose"],
        "subject": row["subject"],
        "submission": row["submission_id"],
        "authorizedAt": row["authorized_at"],
        "sendingAt": row["sending_at"],
        "observation": observed,
        "confirmedAt": row["confirmed_at"],
        "observedBytes": row["observed_bytes"],
        "evidence": "L0" if confirmed else None,
        "providedMembers": row["output_count"] if confirmed else None,
        "authorizedMembers": None
        if row.get("unknown_position")
        else row["output_count"],
        "missing": missing,
    }
    file = row.get("file")
    if file:
        item["file"] = file
        if not confirmed and not row["pending"]:
            item["providedMembers"] = 0
        if confirmed:
            item["providedMembers"] = file["providedMembers"]
            if file["missing"]:
                item["observation"] = "partial"
                missing.append("volumes")
        if file["pending"]:
            missing.append("transmission_confirmation")

    def provided(positions, start=0):
        if row.get("unknown_position") and not confirmed:
            return None
        if not file or not positions:
            return positions
        volumes = set(file["confirmed"])
        return [
            p
            for n, p in enumerate(positions, start)
            if n // file["membersPerVolume"] in volumes
            and (row["indexes"] is None or n in row["indexes"])
        ]

    processing = row["query_basis"].get("processing") or row.get("processed_inputs")
    if processing:
        item["subject"] = row["issuing_subject"]
        if row["processed_outputs"] and not file:
            # 同次交接中的其他端不计入本次查询的授权、实发或截断范围。
            outputs = row["processed_outputs"]
            count = sum(out["members"] for out in outputs)
            item["authorizedMembers"] = count
            item["providedMembers"] = count if confirmed else None
            row["truncated"] = any(out["truncated"] for out in outputs)
            coverage = {out["coverage"] for out in outputs}
            row["coverage"] = next(
                c for c in ("partial", "unknown", "complete") if c in coverage
            )
        entries = row["processed_inputs"] or []
        if len(entries) == 1:
            item["submission"] = entries[0].get("submission")
            if "dataset" in entries[0]:
                item.update(dataset=entries[0]["dataset"], contents=row["contents"])
    if row["selection_id"]:
        item.update(
            supplySelection=row["selection_id"],
            release=row["release_id"],
            targetKind=row["target_kind"],
            targetRef=row["target_id"],
            scopeKey=row["scope_key"],
            effectiveAt=row["effective_at"],
            version=row["service_version"] or row["asset_version"],
            selectionDecision=row["decision_id"],
        )
        if row["stop_decision"]:
            item.update(
                stoppedAt=row["stopped_at"],
                stopDecision=row["stop_decision"],
                allowPrepared=row["allow_prepared"],
                withdrawalRef=row["stop_restriction"],
            )
    elif row["dataset_id"]:
        item["dataset"] = row["dataset_id"]
        item["contents"] = row["contents"]
    if granularity == "inventory":
        item["pending"] = (
            "external_disposition"
            if confirmed
            else ("verify_transmission" if missing else None)
        )
        if row["verification"]:
            item.update(
                verification=row["verification"],
                outcome=row["outcome"],
                material=row["material"],
                outstanding=row["outstanding"],
                observedAt=row["observed_at"],
            )
            if row["outcome"] == "erased" and not row["outstanding"]:
                item["pending"] = None
        return item
    if row["query_basis"].get("processing"):
        return _processed_item(row, item, path, granularity)
    if row.get("processed_inputs"):
        # 正式供应或普通受管读取仍按自己的端口和位置解释，同时携带加工来源。
        _processed_item(row | {"parts": None}, item, path, granularity)
    if row["ports"]:
        ports = {}
        offsets = {}
        start = 0
        counts = {}
        for entry in row["port_counts"]:
            key = entry["role"], entry["ordinal"]
            offsets[key] = start
            end = start + entry["members"]
            if file and row["decisions"]:
                counts[key] = Counter(
                    n // file["membersPerVolume"]
                    for n in range(start, end)
                    if row["indexes"] is None or n in row["indexes"]
                )
            start = end
        if counts:
            for attempt in row["decisions"]:
                key = attempt["role"], attempt["ordinal"]
                attempt["providedMembers"] = (
                    counts[key][attempt["number"]] if attempt["confirmedAt"] else None
                )
        for port in row["ports"]:
            out = port.pop("output")
            port["coverage"] = out["descriptor"]["coverage"]
            if granularity == "member" and (confirmed or file):
                port["providedPositions"] = provided(
                    out["positions"], offsets[port["role"], port["ordinal"]]
                )
            ports[port["role"], port["ordinal"]] = (port["query"], out["origins"])
        for part in row["parts"] or ():
            plan, origins = ports[part["inputRole"], part["inputOrdinal"]]
            part["dependencies"] = dependencies(
                {
                    "query_basis": plan,
                    "origins": origins,
                    "dependencies": part["dependencies"],
                    "internal": row["internal"] + part.pop("internal"),
                },
                path,
            )
            if granularity != "member":
                for k in ("positions", "logical", "slicePositions"):
                    part.pop(k, None)
        item.update(
            supplyInputs=row["ports"],
            contributions=row["parts"] or [],
            query=row["query_basis"],
            processor=row["processor"],
            grant=row["grant_id"],
            truncated=False,
            coverage=row["coverage"],
        )
        return item
    if row["dataset_id"]:
        reasons = {}
        contributions = []
        for part in row["parts"] or ():
            details = dependencies(
                row
                | {
                    "dependencies": part["dependencies"],
                    "internal": row["internal"] + part.pop("internal"),
                },
                path,
            )
            part["dependencies"] = details
            for dep in details:
                reasons[dep["path"]] = dep
            if granularity != "member":
                for key in ("positions", "logical", "slicePositions"):
                    part.pop(key, None)
            contributions.append(part)
        item["contributions"] = contributions
        item["processor"] = row["processor"]
    item.update(
        source=row["source_id"],
        binding=row["binding_revision"],
        contractRevision=row["contract_revision"],
        modelRevision=row["model_revision"],
        role=row["role_key"],
        ordinal=row["ordinal"],
        readDecision=row["read_decision"],
        disclosureDecision=row["disclosure_id"],
        grant=row["grant_id"],
        predicateIndex=row["predicate_index"],
        query=row["query_basis"],
        dependencies=list(reasons.values())
        if row["dataset_id"]
        else dependencies(row, path),
        truncated=row["truncated"],
        coverage=row["coverage"],
    )
    if granularity != "query" and not row["dataset_id"]:
        item["inputScope"] = row["input_scope"]
    if granularity == "member":
        # 位置来自交接时固定的输出。无序前缀无法靠重跑恢复，但已有实发定位仍是证据。
        item["providedPositions"] = (
            provided(row["positions"]) if confirmed or file else None
        )
        if row["duplicates"]:
            item["duplicateGroups"] = row["duplicates"]
        if confirmed and row["positions"] is None:
            missing.append("output_positions")
        if row["truncated"] and not row["ordered"]:
            missing.append("repeatable_prefix")
    return item
