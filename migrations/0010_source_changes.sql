-- 只有协议明确重置可信编号时才在新代次内查重。历史提交仍以空作用域查回。
ALTER TABLE ingestion.submission
    ADD COLUMN change jsonb,
    ADD COLUMN intent_generation text NOT NULL DEFAULT '';
DROP INDEX ingestion.trusted_submission;
CREATE UNIQUE INDEX trusted_submission ON ingestion.submission
    (source_id,subject,intent_generation,submission_key) WHERE submission_key IS NOT NULL;

-- 核权只需要通过结构检查的修改路径，不提前读取变化值。
ALTER TABLE ingestion.reconciliation ADD COLUMN patch_paths jsonb;

-- 同一源修订只有一个身份。原声明（含有效时间）及原件各自沿送达位置取得。
CREATE TABLE ingestion.source_revision (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id uuid NOT NULL REFERENCES ingestion.source,
    generation text NOT NULL,
    object_key text NOT NULL,
    revision bigint NOT NULL CHECK (revision >= 0),
    UNIQUE (source_id,generation,object_key,revision)
);
CREATE TABLE ingestion.revision_occurrence (
    submission_id uuid NOT NULL REFERENCES ingestion.submission,
    position bigint NOT NULL CHECK (position >= 0),
    revision_id bigint NOT NULL REFERENCES ingestion.source_revision,
    claim_digest bytea NOT NULL,
    PRIMARY KEY (submission_id,position)
);
CREATE INDEX occurrences_by_revision ON ingestion.revision_occurrence(revision_id,claim_digest);
