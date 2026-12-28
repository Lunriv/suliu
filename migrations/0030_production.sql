-- 独立保留的结果有自己的可读期限。直接写入目标版时仅保留生产对应。
CREATE TABLE computation.result (
    ref uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    shape text NOT NULL CHECK (shape IN ('scalar','collection','record')),
    descriptor jsonb NOT NULL,
    member_count bigint NOT NULL CHECK (member_count>=0 AND (shape='collection' OR member_count=1)),
    selection_ref uuid REFERENCES storage.adoption,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL CHECK (expires_at>created_at),
    closed_by uuid REFERENCES governance.audit
);

CREATE TABLE computation.production (
    ref uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    calculation_id uuid REFERENCES computation.revision,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    output_key text NOT NULL,
    result_id uuid UNIQUE REFERENCES computation.result,
    content_id uuid UNIQUE REFERENCES storage.revision,
    binding jsonb NOT NULL,
    evidence jsonb NOT NULL,
    CHECK (num_nonnulls(result_id,content_id)=1)
);
CREATE INDEX production_by_calculation ON computation.production(calculation_id) WHERE calculation_id IS NOT NULL;

CREATE TABLE computation.production_input (
    production_id uuid NOT NULL REFERENCES computation.production,
    role_key text NOT NULL,
    ordinal bigint NOT NULL CHECK (ordinal>=0),
    submission_id uuid REFERENCES ingestion.submission,
    content_id uuid REFERENCES storage.revision,
    result_id uuid REFERENCES computation.result,
    read_decision uuid NOT NULL REFERENCES governance.audit,
    input_scope jsonb NOT NULL,
    dependencies jsonb NOT NULL,
    PRIMARY KEY (production_id,role_key,ordinal),
    CHECK (num_nonnulls(submission_id,content_id,result_id)=1)
);
CREATE INDEX production_from_submission ON computation.production_input(submission_id) WHERE submission_id IS NOT NULL;
CREATE INDEX production_from_content ON computation.production_input(content_id) WHERE content_id IS NOT NULL;
CREATE INDEX production_from_result ON computation.production_input(result_id) WHERE result_id IS NOT NULL;

CREATE TABLE computation.production_combination (
    production_id uuid NOT NULL REFERENCES computation.production,
    decision_id uuid NOT NULL REFERENCES governance.combination_use,
    PRIMARY KEY (production_id,decision_id)
);

ALTER TABLE storage.representation
    DROP CONSTRAINT representation_check,
    ADD COLUMN result_id uuid REFERENCES computation.result,
    ADD CHECK (num_nonnulls(submission_id,content_id,result_id)=1),
    ADD CHECK (result_id IS NULL OR
        (decision_id IS NOT NULL AND valid_until IS NOT NULL AND (NOT active OR verified_at IS NOT NULL)));
CREATE UNIQUE INDEX selected_result ON storage.representation(result_id)
    WHERE active AND result_id IS NOT NULL;

-- 布局未显式重排时，物理行数由表示的实际所有者给出。即使关闭后仍可复核原坐标。
CREATE OR REPLACE VIEW storage.local_position AS
SELECT r.id AS carrier,r.submission_id,r.content_id,p AS physical,
    coalesce(r.logical_positions[p+1],p) AS logical,r.result_id
FROM storage.representation r
LEFT JOIN ingestion.submission s ON s.id=r.submission_id
LEFT JOIN storage.revision c ON c.id=r.content_id
LEFT JOIN computation.result x ON x.ref=r.result_id
CROSS JOIN LATERAL generate_series(0,coalesce(cardinality(r.logical_positions),s.received,c.member_count,x.member_count)-1) p;

ALTER TABLE governance.grant_record
    DROP CONSTRAINT grant_record_check,
    ADD COLUMN result_id uuid REFERENCES computation.result,
    ADD CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id,dataset_id,content_id,
                             asset_id,product_id,computation_id,calculation_id,result_id)<=1);

DROP INDEX governance.current_grant;
CREATE UNIQUE INDEX current_grant ON governance.grant_record
    (organization,domain_key,subject,purpose,actor,delegation,role_key,definition_id,revision_id,
     source_id,binding_revision,submission_id,dataset_id,content_id,asset_id,product_id,computation_id,calculation_id,result_id)
    NULLS NOT DISTINCT WHERE closed_at IS NULL;

ALTER TABLE governance.restriction
    DROP CONSTRAINT restriction_check,
    DROP CONSTRAINT restriction_check2,
    ADD COLUMN result_id uuid REFERENCES computation.result,
    ADD CONSTRAINT restricted_position CHECK (member_position IS NULL OR
        (member_position>=0 AND num_nonnulls(submission_id,content_id,result_id)=1)),
    ADD CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id,dataset_id,content_id,
                             computation_id,calculation_id,result_id)<=1);
