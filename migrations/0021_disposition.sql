-- M03 按实际表示的物理位置留证。保留原映射，不把剩余行重新编号。
CREATE TABLE storage.disposal (
    decision_id uuid PRIMARY KEY REFERENCES governance.audit,
    representation_id uuid NOT NULL REFERENCES storage.representation,
    action text NOT NULL CHECK (action IN ('release','isolate','erase')),
    positions bigint[] NOT NULL,
    performed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX disposal_by_copy ON storage.disposal(representation_id,performed_at);
ALTER TABLE storage.member ADD COLUMN isolated_by uuid REFERENCES storage.disposal;

-- M06 责任项沿用 M03 的操作凭证或 M07 的实际交接。材料只能证明该次核验的范围。
CREATE TABLE governance.disposition (
    restriction_id uuid NOT NULL REFERENCES governance.restriction,
    disposal_id uuid REFERENCES storage.disposal,
    delivery_id uuid REFERENCES service.delivery,
    holder text NOT NULL,
    decision_id uuid PRIMARY KEY REFERENCES governance.audit,
    outcome text NOT NULL CHECK (outcome IN ('isolated','erased','partial','notified')),
    evidence text NOT NULL,
    observed_at timestamptz NOT NULL,
    outstanding text,
    CHECK (num_nonnulls(disposal_id,delivery_id)=1),
    CHECK (outcome NOT IN ('partial','notified') OR outstanding IS NOT NULL)
);
CREATE INDEX disposition_by_delivery ON governance.disposition(restriction_id,delivery_id,observed_at DESC);
CREATE INDEX disposition_by_copy ON governance.disposition(restriction_id,disposal_id);

-- 成员定位取自原布局和明确共享段。清除后仍能解释曾经存放的位置。
CREATE VIEW storage.local_position AS
SELECT r.id AS carrier,r.submission_id,r.content_id,p AS physical,
    coalesce(r.logical_positions[p+1],p) AS logical
FROM storage.representation r
LEFT JOIN ingestion.submission s ON s.id=r.submission_id
LEFT JOIN storage.revision c ON c.id=r.content_id
CROSS JOIN LATERAL generate_series(0,coalesce(cardinality(r.logical_positions),s.received,c.member_count)-1) p;

CREATE VIEW storage.origin_position AS
SELECT b.revision_id,b.submission_id,b.logical_start+i AS logical,
       coalesce(b.source_positions[i+1],b.source_start+i) AS source_position,b.field_paths
FROM storage.source_part b CROSS JOIN LATERAL generate_series(0,b.member_count-1) i;

-- 同一物理行可能被不同版本、不同逻辑位置引用。未物化的内容只依赖当前来源表示。
CREATE VIEW storage.content_location AS
SELECT carrier,physical,content_id,logical,carrier AS representation_id FROM storage.local_position
WHERE content_id IS NOT NULL
UNION ALL
SELECT p.carrier_id,p.physical_start+i,r.content_id,p.logical_start+i,r.id
FROM storage.part p JOIN storage.representation r ON r.id=p.representation_id
CROSS JOIN LATERAL generate_series(0,p.member_count-1) i
UNION ALL
SELECT l.carrier,l.physical,o.revision_id,o.logical,NULL::uuid
FROM storage.origin_position o
JOIN storage.local_position l ON l.submission_id=o.submission_id AND l.logical=o.source_position
JOIN storage.representation r ON r.id=l.carrier AND r.active
WHERE NOT EXISTS (SELECT FROM storage.representation m WHERE m.content_id=o.revision_id AND m.active);
