"""U01 固定资产组成与产品承诺。登记资格不授予读取、组合或发布权。"""

from dataclasses import replace
from uuid import UUID

from . import ingestion, storage
from .governance.policy import Target, Use
from .governance.records import authorized_transaction, require
from .model.descriptor import MappingBody, ServiceContract, Spec
from .model.mapping import covers_projection, projection_source
from .model.registry import admit_new_use, get_revision, mapping_endpoints
from .service import products
from .storage import ReadError


class AssetReceipt(Spec):
    asset: UUID
    version: int
    stopped: bool
    decision: UUID


class ProductReceipt(Spec):
    product: UUID
    version: int
    exited: bool
    decision: UUID


def define_asset(
    db, ctx, confirm, *, key=None, ref=None, expected=0, value=None, stop=None
):
    domain = ingestion.domain_of(ctx)
    with authorized_transaction(db, ctx) as tx:
        action = (
            Use("manage_asset", Target(kind="asset", ref=ref))
            if ref
            else Use("register_asset", Target(kind="domain"))
        )
        decision = UUID(require(tx, ctx, action))
        if value:
            for dataset in dict.fromkeys(m.dataset for m in value.members):
                require(tx, ctx, Use("bind_asset", Target(kind="dataset", ref=dataset)))
        if ref is None:
            ref = storage.register_asset(tx, domain, key)
        version = storage.change_asset(tx, domain, ref, expected, value, decision, stop)
        return confirm(
            AssetReceipt(
                asset=ref, version=version, stopped=stop is not None, decision=decision
            )
        )


def _mapped_source(mapping, port, domain, scopes):
    body, models = mapping
    source = projection_source(body, models, domain, port)
    if not source:
        raise ReadError("incompatible_input")
    for scope in scopes:
        if not covers_projection(
            body, scope.purpose, scope.valid_from, until=scope.valid_until
        ):
            raise ReadError("scope_conflict")
    return source.domain.key, source.revision


def _bind_product(tx, ctx, value):
    domain = ingestion.domain_of(ctx)
    contract = value.contract_revision
    require(tx, ctx, Use("bind", Target(kind="revision", ref=contract)))
    rev = get_revision(tx, domain, contract)
    body = rev.draft.body
    if not rev.issued or not isinstance(body, ServiceContract):
        raise ReadError("service_contract_required")
    ports = {p.port: p for p in body.ports}
    if ports.keys() != {b.port for b in value.bindings}:
        raise ReadError("port_mismatch")
    mappings = {}
    for ref in dict.fromkeys(b.mapping for b in value.bindings if b.mapping):
        require(tx, ctx, Use("bind", Target(kind="revision", ref=ref), combine=True))
        revision = get_revision(tx, domain, ref)
        if not revision.issued or not isinstance(revision.draft.body, MappingBody):
            raise ReadError("invalid_mapping")
        mappings[ref] = (
            revision.draft.body,
            mapping_endpoints(tx, domain, revision.draft.body),
        )

    checked = set()
    models = set()
    members = {}
    for binding in value.bindings:
        port = ports[binding.port]
        key, model = (
            _mapped_source(mappings[binding.mapping], port, ctx.domain, value.scopes)
            if binding.mapping
            else (ctx.domain, port.model_revision)
        )
        local = replace(ctx, domain=key)
        source = binding.source
        target = Target(kind=source.kind, ref=source.ref)
        if (key, target) not in checked:
            require(tx, local, Use("bind_asset", target))
            if source.kind == "asset":
                storage.asset(tx, ingestion.domain_of(local), source.ref, bind=True)
            checked.add((key, target))
        if source.kind == "asset":
            version = source.ref, source.version
            if version not in members:
                composition = storage.composition_version(tx, *version)
                members[version] = {m.port: m.dataset for m in composition.members}
            dataset = members[version].get(source.port)
            if dataset is None:
                raise ReadError("port_mismatch")
        else:
            dataset = source.ref
        # 只核对确定修订能否定位于该数据集，发布不得因此跳过对实际内容版的定向比较。
        models.add((dataset, model))
    storage.check_models(tx, models)
    admit_new_use(tx, "binding", contract, *body.models, *mappings)


def define_product(
    db, ctx, confirm, *, key=None, ref=None, expected=0, value=None, exit_basis=None
):
    domain = ingestion.domain_of(ctx)
    with authorized_transaction(db, ctx) as tx:
        action = (
            Use("manage_product", Target(kind="product", ref=ref))
            if ref
            else Use("register_product", Target(kind="domain"))
        )
        decision = UUID(require(tx, ctx, action))
        if value:
            _bind_product(tx, ctx, value)
        if ref is None:
            ref = products.register_product(tx, domain, key)
        version = products.change_product(
            tx, domain, ref, expected, value, decision, exit_basis
        )
        return confirm(
            ProductReceipt(
                product=ref,
                version=version,
                exited=exit_basis is not None,
                decision=decision,
            )
        )
