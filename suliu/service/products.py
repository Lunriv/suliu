"""M07 定义长期服务承诺。目标与端口固定到版，内容和提供资格留给发布。"""

from typing import Annotated, Literal, Self
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import Field, StrictInt, field_validator, model_validator

from ..model.changes import TimePoint
from ..model.descriptor import Name, Spec
from ..storage import ReadError

Version = Annotated[StrictInt, Field(gt=0, le=2**63 - 1)]


class DatasetRef(Spec):
    kind: Literal["dataset"]
    ref: UUID


class AssetPort(Spec):
    kind: Literal["asset"]
    ref: UUID
    version: Version
    port: Name


class Binding(Spec):
    port: Name
    source: DatasetRef | AssetPort
    mapping: UUID | None = None


class ServiceScope(Spec):
    purpose: Name
    recipient: Name
    valid_from: TimePoint
    valid_until: TimePoint | None = None

    @model_validator(mode="after")
    def period(self) -> Self:
        if self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("empty service period")
        return self


class Commitment(Spec):
    responsible: Name
    contract_revision: UUID
    scopes: tuple[ServiceScope, ...] = Field(min_length=1)
    succession: Name
    exit_condition: Name
    bindings: tuple[Binding, ...] = Field(min_length=1)

    # 声明顺序不改变服务含义。公开端口的顺序由契约固定。
    @field_validator("bindings")
    @classmethod
    def by_port(cls, bindings):
        return tuple(sorted(bindings, key=lambda b: b.port))

    @field_validator("scopes")
    @classmethod
    def by_period(cls, scopes):
        return tuple(
            sorted(scopes, key=lambda s: (s.purpose, s.recipient, s.valid_from))
        )

    @model_validator(mode="after")
    def unambiguous(self) -> Self:
        if len({b.port for b in self.bindings}) != len(self.bindings):
            raise ValueError("duplicate binding")
        ends = {}
        for s in self.scopes:
            key = (s.purpose, s.recipient)
            if key in ends and (ends[key] is None or s.valid_from < ends[key]):
                raise ValueError("overlapping scopes")
            ends[key] = s.valid_until
        return self


def product(tx, domain, ref, *, change=False, bind=False):
    row = tx.execute(
        """SELECT p.exited_by FROM service.product p JOIN model.domain d ON p.domain_id=d.id
        WHERE p.id=%s AND d.organization=%s AND d.domain_key=%s"""
        + (" FOR NO KEY UPDATE OF p" if change else " FOR SHARE OF p" if bind else ""),
        (ref, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("not_found")
    if (change or bind) and row[0]:
        raise ReadError("target_stopped")


def register_product(tx, domain, key):
    row = tx.execute(
        """INSERT INTO service.product(domain_id,service_key)
        SELECT id,%s FROM model.domain WHERE organization=%s AND domain_key=%s
        ON CONFLICT DO NOTHING RETURNING id""",
        (key, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("identity_conflict")
    return row[0]


def service_version(tx, ref, version):
    """按产品和服务版还原当时承诺，退出不删除旧版。"""
    rows = tx.execute(
        """SELECT v.responsible,v.contract_revision,v.scopes,v.succession,v.exit_condition,
                     p.port,p.dataset_id,p.asset_id,p.asset_version,p.asset_port,p.mapping_revision
        FROM service.product_version v JOIN service.product_port p ON (p.product_id,p.version)=(v.product_id,v.number)
        WHERE v.product_id=%s AND v.number=%s ORDER BY p.port""",
        (ref, version),
    ).fetchall()
    if not rows:
        raise ReadError("version_conflict")
    responsible, contract, scopes, succession, exit_condition = rows[0][:5]
    return Commitment(
        responsible=responsible,
        contract_revision=contract,
        scopes=scopes,
        succession=succession,
        exit_condition=exit_condition,
        bindings=tuple(
            Binding(
                port=port,
                source=DatasetRef(kind="dataset", ref=dataset)
                if dataset
                else AssetPort(kind="asset", ref=asset, version=number, port=source),
                mapping=mapping,
            )
            for *_, port, dataset, asset, number, source, mapping in rows
        ),
    )


def change_product(tx, domain, ref, expected, value, decision, exit_basis=None):
    if expected:
        product(tx, domain, ref, change=True)
        current = tx.execute(
            "SELECT max(number) FROM service.product_version WHERE product_id=%s",
            (ref,),
        ).fetchone()[0]
        if current != expected:
            raise ReadError("version_conflict")
        if exit_basis:
            tx.execute(
                "UPDATE service.product SET exited_by=%s,exit_basis=%s WHERE id=%s",
                (decision, exit_basis, ref),
            )
            return current
        if service_version(tx, ref, current) == value:
            raise ReadError("unchanged_version")
    number = expected + 1
    data = value.model_dump(mode="json")
    tx.execute(
        """INSERT INTO service.product_version(product_id,number,responsible,contract_revision,scopes,succession,exit_condition,decision_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            ref,
            number,
            value.responsible,
            value.contract_revision,
            Jsonb(data["scopes"]),
            value.succession,
            value.exit_condition,
            decision,
        ),
    )
    tx.execute(
        """INSERT INTO service.product_port(product_id,version,port,dataset_id,asset_id,asset_version,asset_port,mapping_revision)
        SELECT %s,%s,port,CASE WHEN source->>'kind'='dataset' THEN (source->>'ref')::uuid END,
          CASE WHEN source->>'kind'='asset' THEN (source->>'ref')::uuid END,
          (source->>'version')::bigint,source->>'port',mapping
        FROM jsonb_to_recordset(%s) AS b(port text,source jsonb,mapping uuid)""",
        (ref, number, Jsonb(data["bindings"])),
    )
    return number
