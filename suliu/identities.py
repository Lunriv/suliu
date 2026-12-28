"""U04 判定、U07 追溯共用两端定位与当前授权。"""

from dataclasses import replace
from uuid import UUID

from . import ingestion
from .governance.identity import IdentityChange, record_identity, resolve_identity
from .governance.policy import IdentityScope, Target, Use
from .governance.records import GrantError, authorized_transaction, require
from .model.changes import Index
from .model.descriptor import Name, Spec


class IdentityEnd(Spec):
    domain: Name
    submission: UUID
    position: Index


class IdentityPair(Spec):
    left: IdentityEnd
    right: IdentityEnd
    scope_key: Name


def evaluate(
    db,
    ctx,
    pair: IdentityPair,
    confirm,
    *,
    command: IdentityChange | None = None,
    valid_at=None,
    known_at=None,
):
    """身份是对称关系。两端各自允许本次对照，按源修订定序，交换左右不创造另一条关系。"""
    ends = (pair.left, pair.right)
    with authorized_transaction(db, ctx) as tx:
        if ctx.domain not in (pair.left.domain, pair.right.domain):
            raise GrantError("not_found")
        if not command:
            for domain in dict.fromkeys(e.domain for e in ends):
                require(
                    tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain"))
                )
        return confirm(
            resolve_in(
                tx, ctx, pair, command=command, valid_at=valid_at, known_at=known_at
            )
        )


def resolve_in(
    tx, ctx, pair: IdentityPair, *, command=None, valid_at=None, known_at=None
):
    """U03 只查当前认知。U07 查回原依据还需域追溯权。"""
    ends = (pair.left, pair.right)
    audits = {}
    for end, peer in (ends, ends[::-1]):
        local = replace(ctx, domain=end.domain)
        origins = ingestion.submission_origins(
            tx, ingestion.domain_of(local), [end.submission]
        )
        if end.submission not in origins:
            raise GrantError("not_found")
        ancestors, binding = origins[end.submission]
        use = Use(
            "resolve_identity" if command else "verify_identity",
            Target(kind="submission", ref=end.submission),
            positions=(end.position,),
            input_positions=(end.position,),
            binding_revision=binding,
            identity_scope=IdentityScope(
                peer=peer.submission, scope_key=pair.scope_key
            ),
        )
        audits[end.submission, end.position] = require(
            tx, local, use, ancestors=ancestors
        )
    if len(audits) != 2:
        raise ingestion.IntakeError("source_pair_required")
    facts = ingestion.source_facts(
        tx,
        audits,
        command.valid_from if command else valid_at,
        command.valid_until if command else None,
        at_point=command is None,
        known_at=known_at,
    )
    if len({source for _, source, _ in facts.values()}) != 2:
        raise ingestion.IntakeError("source_pair_required")
    ordered = sorted((rev, audits[key]) for key, (rev, _, _) in facts.items())
    revisions, proof = zip(*ordered, strict=True)
    identity = (*revisions, ctx.purpose, pair.scope_key)
    established = all(ok for _, _, ok in facts.values())
    if command:
        return record_identity(tx, identity, command, proof, established)
    return resolve_identity(tx, identity, valid_at, known_at, established)
