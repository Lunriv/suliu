"""U01 在外部登记依据限定的范围内发放、收缩和终止许可。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from . import ingestion, storage
from .context import RequestContext
from .database import Database, Session
from .governance.policy import Grant, Permissions, Use, validate_fields
from .governance.records import (
    Denied,
    GrantError,
    authorized_transaction,
    close_grant,
    get_grant,
    record_grant,
)
from .model.descriptor import DataDescriptor, MappingBody, leaf_paths
from .model.registry import (
    definition_exists,
    get_revision,
    interpret_revision,
    resolve_model,
)
from .service import products

# 只有外部已核的登记依据能决定谁可以管理哪个域。调用方可继续限定授权内容。
Authority = Callable[[Session, RequestContext, Grant | None, Grant | None], str | None]


@dataclass(frozen=True)
class GrantReceipt:
    grant: UUID
    previous: UUID | None
    closed: bool


def _validate_target(tx: Session, ctx: RequestContext, grant: Grant):
    target = grant.target
    domain = ingestion.domain_of(ctx)
    for term in grant.permissions.supply:
        descriptor = resolve_model(tx, domain, revision=term.revision).descriptor
        try:
            if any(
                tuple(leaf_paths(descriptor.field(path).value, path)) != (path,)
                for path in term.fields
            ):
                raise GrantError("invalid_field_scope")
        except KeyError:
            raise GrantError("invalid_field_scope") from None
    if target.kind in ("computation", "calculation"):
        row = tx.execute(
            """SELECT v.body FROM computation.definition c JOIN model.domain d ON d.id=c.domain_id
            JOIN computation.revision v ON v.definition_id=c.ref
            WHERE d.organization=%s AND d.domain_key=%s AND
                  CASE WHEN %s THEN c.ref ELSE v.ref END=%s LIMIT 1""",
            (
                ctx.identity.organization,
                ctx.domain,
                target.kind == "computation",
                target.ref,
            ),
        ).fetchone()
        if not row:
            raise GrantError("not_found")
        p = grant.permissions
        permitted = p.outputs or {out["key"] for out in row[0]["outputs"]}
        if not permitted <= {out["key"] for out in row[0]["outputs"]} or any(
            rule.output not in permitted for rule in p.exclusive
        ):
            raise GrantError("invalid_field_scope")
    elif target.kind == "result":
        row = tx.execute(
            """SELECT r.descriptor,r.member_count FROM computation.result r JOIN model.domain d ON d.id=r.domain_id
            WHERE d.organization=%s AND d.domain_key=%s AND r.ref=%s AND r.closed_by IS NULL
              AND r.expires_at>statement_timestamp()""",
            (ctx.identity.organization, ctx.domain, target.ref),
        ).fetchone()
        if not row:
            raise GrantError("not_found")
        try:
            validate_fields(
                grant.permissions, DataDescriptor.model_validate(row[0]), row[1]
            )
        except (ValueError, KeyError, TypeError):
            raise GrantError("invalid_field_scope") from None
    elif target.kind == "definition":
        if not definition_exists(tx, domain, target.ref):
            raise GrantError("not_found")
    elif target.kind == "revision":
        revision = get_revision(tx, domain, target.ref)
        if "use_mapping" in grant.permissions.actions and (
            not revision.issued or not isinstance(revision.draft.body, MappingBody)
        ):
            raise GrantError("invalid_field_scope")
        if grant.permissions.combinations:
            if not revision.issued:
                raise GrantError("unissued_revision")
            # 登记方只校验本域声明。对端另签，实际使用再核两份许可和映射。
            model = interpret_revision(tx, domain, revision)
            for term in grant.permissions.combinations:
                ends = [
                    e
                    for e in term.combination.inputs
                    if e.domain == ctx.domain and e.revision == target.ref
                ]
                if not ends:
                    raise GrantError("invalid_field_scope")
                for end in ends:
                    for path in (*end.keys, *end.projection):
                        try:
                            model.descriptor.field(path)
                        except KeyError:
                            raise GrantError("invalid_field_scope") from None
    elif target.kind == "asset":
        storage.asset(tx, domain, target.ref)
    elif target.kind == "product":
        products.product(tx, domain, target.ref)
    elif target.kind == "source":
        binding, _ = ingestion.current_binding(tx, domain, target.ref)
        if binding.revision != target.binding:
            raise GrantError("binding_conflict")
    elif target.kind == "submission":
        item = ingestion.get_submission(tx, domain, target.ref)
        if not item.records and (
            "list" in grant.permissions.actions
            or grant.permissions.project
            or grant.permissions.expression
        ):
            raise GrantError("invalid_field_scope")
        models = (ingestion.inspect_input(tx, domain, item.binding.contract),)
        for ref in grant.permissions.include_in:
            storage.dataset(tx, domain, ref)
        received = item.batch.received
    elif target.kind in {"dataset", "content"}:
        if target.kind == "dataset":
            dataset = storage.dataset(tx, domain, target.ref)
            revisions = storage.current_models(tx, dataset)
            received = 0
        else:
            _, revision, received, _ = storage.content_target(tx, domain, target.ref)
            revisions = (revision,)
        models = (resolve_model(tx, domain, revision=r) for r in revisions)
    if target.kind in {"dataset", "content", "submission"}:
        try:
            for model in models:
                validate_fields(grant.permissions, model.descriptor, received)
        except (TypeError, ValueError, KeyError):
            raise GrantError("invalid_field_scope") from None


class Grants:
    def __init__(
        self,
        db: Database,
        ctx: RequestContext,
        authority: Authority,
        confirm=lambda value: value,
    ):
        self.db = db
        self.ctx = ctx
        self.authority = authority
        self.confirm = confirm

    def _basis(self, tx: Session, old: Grant | None, new: Grant | None) -> str:
        principal = self.ctx.identity
        beneficiary = new or old
        if not (
            {principal.subject, principal.actor}
            & {beneficiary.subject, beneficiary.actor}
        ):
            basis = self.authority(tx, self.ctx, old, new)
            if basis:
                return basis
        raise Denied(
            Use("manage_grant", beneficiary.target),
            "missing_authority",
            visible=old is None,
        )

    def create(self, grant: Grant) -> GrantReceipt:
        with authorized_transaction(self.db, self.ctx) as tx:
            basis = self._basis(tx, None, grant)
            _validate_target(tx, self.ctx, grant)
            return self.confirm(
                GrantReceipt(record_grant(tx, self.ctx, grant, basis), None, False)
            )

    def change(
        self,
        ref: UUID,
        expected: UUID,
        permissions: Permissions | None,
        until: datetime | None,
    ) -> GrantReceipt:
        with authorized_transaction(self.db, self.ctx) as tx:
            if ref != expected:
                raise GrantError("grant_conflict")
            old = get_grant(tx, self.ctx, ref)
            replacement = None
            if permissions is not None:
                end = until or old.valid_until
                replacement = old.model_copy(
                    update={"permissions": permissions, "valid_until": end}
                )
            basis = self._basis(tx, old, replacement)
            if replacement and (
                not permissions.narrows(old.permissions)
                or not old.valid_from < replacement.valid_until <= old.valid_until
            ):
                raise GrantError("not_narrower")
            close_grant(tx, self.ctx, ref, old.target, basis)
            if replacement is None:
                return self.confirm(GrantReceipt(ref, None, True))
            return self.confirm(
                GrantReceipt(
                    record_grant(tx, self.ctx, replacement, basis, ref), ref, False
                )
            )
