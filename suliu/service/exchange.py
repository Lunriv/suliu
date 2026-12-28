"""固定成员分卷。内容由原切面重建，禁止用另一批字节或未证范围续接。"""

import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from ..storage import ReadError


def _fixed(part):
    entry = {
        k: v for k, v in part.items() if k not in ("read_decision", "disclosure_id")
    }
    scope = entry["input_scope"]
    if actual := scope.get("evaluation"):
        entry["input_scope"] = scope | {
            "evaluation": actual | {"inputs": [_fixed(p) for p in actual["inputs"]]}
        }
    return entry


@dataclass
class Exchange:
    request_digest: str
    width: int | None
    number: int = 0
    original: UUID | None = None
    confirmed: tuple[int, ...] = ()
    previous: dict | None = None
    agreed: bool = False
    manifest: dict | None = None
    attempt: UUID | None = None
    digest: bytes | None = None

    resume_budget: int | None = None

    def partition(self, document, encoded, encode, cap):
        if self.original and self.previous is None:
            raise ReadError("exchange_boundary")
        groups = document.get("outputs") or [document]
        total = sum(len(group["result"]) for group in groups)
        width = self.width or max(1, total)
        count = max(1, (total + width - 1) // width)
        if self.number >= count:
            raise ReadError("unknown_volume")
        self.manifest = {
            "mediaType": "application/json",
            "membersPerVolume": width,
            "volumeCount": count,
            "members": total,
            "documentSha256": sha256(encoded).hexdigest(),
        }

        def header(n):
            start = n * width
            return self.manifest | {
                "number": n,
                "start": start,
                "length": min(width, total - start),
            }

        def checked(payload):
            if len(payload) > cap:
                raise ReadError("response_limit")
            return payload

        if count == 1:
            # 原响应已是确定的 UTF-8 JSON 对象。只追加卷描述，不重编码成员。
            return checked(encoded[:-1] + b',"volume":' + encode(header(0)) + b"}")

        arrays = [group["result"] for group in groups]

        def render(n):
            start = n * width
            for group, values in zip(groups, arrays, strict=True):
                group["result"] = values[max(0, start) : max(0, start + width)]
                start -= len(values)
            document["volume"] = header(n)
            return checked(encode(document))

        if self.resume_budget is not None:
            # 已证集合最长时仍能按原协议请求重传。
            boundary = {
                "deliveryRef": document["deliveryRef"],
                "number": count - 1,
                "confirmed": list(range(count)),
            }
            # 查证的续领视图只含 deliveryRef 与 confirmed，始终短于该请求片段。
            size = len(encode(boundary))
            if size > cap or len(b',"resume":') + size > self.resume_budget:
                raise ReadError("response_limit")
            # 取子数组只会缩短正文。只有整份响应逼近上限时才逐卷精确核算。
            largest = header(count - 1) | {"length": width}
            if len(encoded) + len(b',"volume":') + len(encode(largest)) > cap:
                for n in range(1, count):
                    render(n)
        return render(self.number)

    def bind(self, approval, selection, inputs):
        self.attempt = approval
        # 新请求有新的读取和披露决定。版本、字段依赖、位置和发布选择须与原卷一致。
        actual = [_fixed(p) for p in inputs]
        basis = json.dumps(
            [self.request_digest, str(selection), actual], sort_keys=True
        )
        self.manifest["basis"] = sha256(basis.encode()).hexdigest()
        if self.original and self.manifest != self.previous:
            raise ReadError("exchange_changed")


def progress(manifest, facts):
    confirmed = set(facts["confirmed"])
    width = manifest["membersPerVolume"]
    total = manifest["members"]
    gaps = [i for i in range(manifest["volumeCount"]) if i not in confirmed]
    return (
        {k: v for k, v in manifest.items() if k != "basis"}
        | facts
        | {
            "missing": gaps,
            "continuousMembers": gaps[0] * width if gaps else total,
            "providedMembers": sum(min(width, total - n * width) for n in confirmed),
        }
    )


def restrict_progress(row):
    """清查只对命中范围认定实发。整笔接收进度仍由交付查证提供。"""
    info = row["file"]
    volumes = set(row["volumes"])
    indexes = set(row["indexes"])
    width = info["membersPerVolume"]
    for key in ("confirmed", "pending", "missing"):
        info[key] = [n for n in info[key] if n in volumes]
    confirmed = set(info["confirmed"])
    row["indexes"] = indexes
    row["output_count"] = len(indexes)
    info["providedMembers"] = sum(i // width in confirmed for i in indexes)
    info["continuousMembers"] = sum(i < info["continuousMembers"] for i in indexes)
    if not row["confirmed_at"] and not row["pending"] and not row["interruption"]:
        row["interruption"] = "not_started"
    if len(indexes) != info["members"]:
        row["observed_bytes"] = None
        info["scopeVolumes"] = sorted(volumes)


def observe(tx, ref, attempt, interruption, sent):
    tx.execute(
        "SELECT service.observe_file(%s,%s,%s,%s)", (ref, attempt, interruption, sent)
    )
