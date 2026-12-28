"""交付时投影已求得的端。只返回获准的说明、实际给出的成员和可公开计数。"""

from ..computation.refs import LogicError
from ..model.descriptor import Array, Record, leaf_paths
from .description import encode_rows, published


def fields_of(descriptor, selected=()):
    try:
        return frozenset(
            leaf
            for path in selected or tuple((k,) for k in descriptor.fields)
            for leaf in leaf_paths(descriptor.field(path).value, path)
        )
    except KeyError:
        raise LogicError("unknown_field", ("fields",)) from None


def _without_notes(descriptor):
    def strip(value):
        if isinstance(value, Array):
            return value.model_copy(update={"items": strip(value.items)})
        if isinstance(value, Record):
            return value.model_copy(update={"fields": fields(value.fields)})
        return value

    def fields(nodes):
        return {
            key: item.model_copy(
                update={"label": None, "meaning": None, "value": strip(item.value)}
            )
            for key, item in nodes.items()
        }

    return descriptor.model_copy(update={"fields": fields(descriptor.fields)})


def present(take, value, *, explain, inputs=(), reused=False, statistics=False):
    """字段、条数限制只用于此次正文，不更改产物，也不放大输出变化承诺。"""
    descriptor = value.descriptor
    if take.fields:
        descriptor = published(
            descriptor, fields_of(descriptor, take.fields)
        ).model_copy(update={"coverage": descriptor.coverage})
    rows = value.members if take.limit is None else value.members[: take.limit]
    truncated = len(rows) != len(value.members) or value.evidence.get(
        "truncated", False
    )
    coverage = "partial" if truncated else descriptor.coverage
    if not explain:
        descriptor = _without_notes(descriptor)
    if value.shape != "collection" and not rows:
        raise LogicError("scalar_required", (take.key, "limit"))
    changes = value.evidence["changes"]
    if truncated or changes.get("key") and not descriptor.key:
        changes = {"form": "snapshot", "appendOnly": False}
    if not explain and changes.get("parentKey"):
        changes = {**changes, "parentKey": ()}
    info = {
        "key": take.key,
        "mode": take.mode,
        "shape": value.shape,
        "changes": changes,
        "coverage": coverage,
        "members": len(rows),
        "truncated": truncated,
        "reused": reused,
        "descriptor": descriptor.model_copy(update={"coverage": coverage}),
        "resolvedInputs": list(inputs),
    }
    if take.mode == "inline":
        info["rows"] = encode_rows(descriptor, rows)
    if explain and statistics:
        details = info["evidence"] = {
            k: v
            for k, v in value.evidence.items()
            if k
            in (
                "parents",
                "candidates",
                "input",
                "selected",
                "beforeLimit",
                "output",
                "events",
                "population",
                "work",
            )
        }
        if matching := value.evidence.get("matching"):
            details["matching"] = {
                "matchedPairs": matching["matchedPairs"],
                "maxFanout": max(matching["left"]["observed"], default=0),
                "unmatched": len(matching["unmatched"]),
                "padded": len(matching["padded"]),
            }
        if "groups" in value.evidence:
            details["groups"] = [
                {
                    "members": len(group["members"]),
                    "measures": {
                        name: {
                            "valid": m["valid"],
                            **{k: m[k] for k in ("status", "denominator") if k in m},
                            **{
                                status: len(m.get(status, ()))
                                for status in ("eligible", "missing", "null", "unknown")
                            },
                        }
                        for name, m in group["measures"].items()
                        if name in descriptor.fields
                    },
                }
                for group in value.evidence["groups"][: len(rows)]
            ]
        if windows := value.evidence.get("windows"):
            details["partitions"] = [
                {
                    "candidates": len(p["candidates"]),
                    "selected": p["selected"],
                    "totalOrder": p["totalOrder"],
                    "ties": sum(hi - lo > 1 for lo, hi in p["peers"]),
                }
                for p in windows["partitions"]
            ]
    return info


def offered(info):
    supplied = {k: info[k] for k in ("key", "members", "truncated", "coverage", "mode")}
    supplied["fields"] = sorted(fields_of(info["descriptor"]))
    return supplied


def summary(ports):
    supplied = [port["supplied"] for port in ports]
    return {
        "members": sum(row["members"] for row in supplied),
        "coverage": next(
            (
                c
                for c in ("partial", "unknown")
                if any(s["coverage"] == c for s in supplied)
            ),
            "complete",
        ),
        "truncated": any(row["truncated"] for row in supplied),
        "provided": supplied,
    }
