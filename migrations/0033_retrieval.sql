-- 索引只保存解析位置与版本。受控原件上的向量在检索事务中转成 vector，
-- 无持久化向量副本，不要求普通数据库安装扩展。
CREATE TABLE storage.search_space (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    model_revision uuid NOT NULL REFERENCES model.revision,
    purpose text NOT NULL,
    space_key text NOT NULL,
    definition jsonb NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    UNIQUE (domain_id, space_key),
    UNIQUE (id, model_revision)
);

CREATE TABLE storage.search_build (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    fingerprint text NOT NULL UNIQUE,
    model_revision uuid NOT NULL REFERENCES model.revision,
    space_id uuid,
    scheme jsonb NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    built_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (space_id, model_revision) REFERENCES storage.search_space(id, model_revision)
);

-- 每个单元只在一个固定的获准集合内有意义。区间是解码后字段内的左闭右开字符区间。
CREATE TABLE storage.search_unit (
    build_id uuid NOT NULL REFERENCES storage.search_build,
    unit_no bigint NOT NULL CHECK (unit_no >= 0),
    record_no bigint NOT NULL CHECK (record_no >= 0),
    start_char bigint,
    end_char bigint,
    PRIMARY KEY (build_id, unit_no),
    CHECK ((start_char IS NULL) = (end_char IS NULL)),
    CHECK (start_char >= 0 AND end_char >= start_char)
);
CREATE INDEX units_by_record ON storage.search_unit(build_id,record_no);

-- 同一成员的字段可以由原始提交和后续补丁分别贡献。
CREATE TABLE storage.search_origin (
    build_id uuid NOT NULL REFERENCES storage.search_build,
    record_no bigint NOT NULL CHECK (record_no >= 0),
    contributor bigint NOT NULL CHECK (contributor >= 0),
    submission_id uuid REFERENCES ingestion.submission,
    content_id uuid REFERENCES storage.revision,
    source_position bigint NOT NULL CHECK (source_position >= 0),
    paths jsonb NOT NULL,
    CHECK (num_nonnulls(submission_id,content_id)=1),
    PRIMARY KEY (build_id, record_no, contributor)
);
CREATE INDEX search_from_source ON storage.search_origin(submission_id,source_position);
CREATE INDEX search_from_content ON storage.search_origin(content_id,source_position)
    WHERE content_id IS NOT NULL;
