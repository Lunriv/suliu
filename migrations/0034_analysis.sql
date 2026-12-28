CREATE SCHEMA analytics;

-- 固定问题与口径。展示文字和交付次数不决定问题或主张的身份。
CREATE TABLE analytics.question (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organization text NOT NULL,
    domain_key text NOT NULL,
    purpose text NOT NULL,
    model_revision uuid REFERENCES model.revision,
    result_id uuid REFERENCES computation.result(ref),
    signature text NOT NULL,
    definition jsonb NOT NULL,
    CHECK (num_nonnulls(model_revision,result_id)=1),
    UNIQUE (organization,domain_key,purpose,signature)
);

CREATE TABLE analytics.claim (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    question_id uuid NOT NULL REFERENCES analytics.question,
    signature text NOT NULL,
    criterion jsonb NOT NULL,
    confirmation jsonb,
    UNIQUE (question_id,signature)
);

CREATE TABLE analytics.assessment (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    claim_id uuid NOT NULL REFERENCES analytics.claim,
    previous uuid,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    method_version text NOT NULL,
    measured jsonb NOT NULL,
    verdict text NOT NULL CHECK (verdict IN ('supported','refuted','inconclusive')),
    independence text NOT NULL CHECK (independence IN
      ('not_required','awaiting','isolated','overlap','unproven','repeat')),
    assessed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (claim_id,id),
    UNIQUE NULLS NOT DISTINCT (claim_id,previous),
    FOREIGN KEY (claim_id,previous) REFERENCES analytics.assessment(claim_id,id)
);

-- 同一判断中的筛查和确认两臂不能换位，均绑定可重查的固定输入。
CREATE TABLE analytics.evidence (
    assessment_id uuid NOT NULL REFERENCES analytics.assessment,
    item integer NOT NULL CHECK (item>=0),
    role text NOT NULL CHECK (role IN ('observation','screening','confirmation','counter','replay')),
    read_decision uuid NOT NULL REFERENCES governance.audit,
    input_spec jsonb NOT NULL,
    scope_digest text NOT NULL,
    observed_digest text NOT NULL,
    PRIMARY KEY (assessment_id,item)
);

CREATE TABLE analytics.evidence_origin (
    assessment_id uuid NOT NULL,
    item integer NOT NULL,
    contributor integer NOT NULL CHECK (contributor>=0),
    submission_id uuid REFERENCES ingestion.submission,
    content_id uuid REFERENCES storage.revision,
    positions bigint[] NOT NULL,
    paths jsonb NOT NULL,
    CHECK (num_nonnulls(submission_id,content_id)=1),
    PRIMARY KEY (assessment_id,item,contributor),
    UNIQUE NULLS NOT DISTINCT (assessment_id,item,submission_id,content_id),
    FOREIGN KEY (assessment_id,item) REFERENCES analytics.evidence
);
CREATE INDEX assessments_from_source ON analytics.evidence_origin(submission_id,assessment_id);
CREATE INDEX assessments_from_content ON analytics.evidence_origin(content_id,assessment_id)
    WHERE content_id IS NOT NULL;

-- 同一来源和模型下，一个观察单位只能首次使用一次。未获准投影键时仅记
-- 整列的无序度量指纹，后续相同材料不能仅凭更换提交编号获得隔离资格。
CREATE TABLE analytics.exposure (
    source_id uuid NOT NULL REFERENCES ingestion.source,
    model_revision uuid NOT NULL REFERENCES model.revision,
    token text NOT NULL,
    first_read uuid NOT NULL REFERENCES governance.audit,
    PRIMARY KEY (source_id, model_revision, token)
);

CREATE TABLE analytics.finding (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organization text NOT NULL,
    domain_key text NOT NULL,
    purpose text NOT NULL,
    core_key text NOT NULL,
    UNIQUE (organization,domain_key,purpose,core_key)
);

CREATE TABLE analytics.finding_revision (
    finding_id uuid NOT NULL REFERENCES analytics.finding,
    revision bigint NOT NULL CHECK (revision>0),
    previous bigint,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    decision text NOT NULL CHECK (decision IN ('adopt','withdraw')),
    basis text NOT NULL,
    issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    valid_until timestamptz,
    PRIMARY KEY (finding_id,revision),
    CHECK ((revision=1 AND previous IS NULL AND decision='adopt')
        OR (revision>1 AND previous IS NOT NULL AND previous=revision-1)),
    CHECK (valid_until IS NULL OR valid_until>issued_at),
    FOREIGN KEY (finding_id,previous) REFERENCES analytics.finding_revision
);

CREATE TABLE analytics.finding_claim (
    finding_id uuid NOT NULL,
    revision bigint NOT NULL,
    claim_id uuid NOT NULL,
    assessment_id uuid NOT NULL,
    required boolean NOT NULL,
    PRIMARY KEY (finding_id,revision,claim_id),
    FOREIGN KEY (finding_id,revision) REFERENCES analytics.finding_revision,
    FOREIGN KEY (claim_id,assessment_id) REFERENCES analytics.assessment(claim_id,id)
);
CREATE INDEX findings_by_judgment ON analytics.finding_claim(assessment_id);

-- 同一轮候选共享观察与计量。未获得额度时没有实际求值或费用工作。
CREATE TABLE analytics.exploration (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    decision_id uuid NOT NULL REFERENCES governance.audit,
    question_key text NOT NULL,
    scope_key text NOT NULL,
    method_version text NOT NULL,
    work_id uuid UNIQUE REFERENCES runtime.meter,
    state text NOT NULL CHECK (state IN ('admitted','deferred','reserved','observed','interrupted','uncertain')),
    reason text NOT NULL,
    reopen text NOT NULL,
    observations jsonb NOT NULL,
    assessment_id uuid REFERENCES analytics.assessment,
    attempted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((state IN ('admitted','deferred'))=(work_id IS NULL))
);
CREATE UNIQUE INDEX explore_once ON analytics.exploration(question_key,scope_key)
    WHERE state IN ('admitted','reserved','observed','uncertain');
