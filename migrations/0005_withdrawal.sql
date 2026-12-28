-- 供应禁令沿用 M06 原记录。来源可限定一版绑定，成员位置仅在原提交内解释。
ALTER TABLE governance.restriction
    ADD COLUMN binding_revision bigint,
    ADD COLUMN member_position bigint,
    ADD COLUMN instructed_at timestamptz,
    ADD CONSTRAINT restricted_binding FOREIGN KEY (source_id,binding_revision)
        REFERENCES ingestion.binding,
    ADD CHECK (binding_revision IS NULL OR source_id IS NOT NULL),
    ADD CHECK (member_position IS NULL OR (submission_id IS NOT NULL AND member_position >= 0));

-- 已放行到不可中止的正文发送边界，仍不能据此推定实发。
ALTER TABLE service.handoff ADD COLUMN sending_at timestamptz;
