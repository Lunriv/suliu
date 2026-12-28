-- 0007 已允许位置属于提交或内容版。移除仍在生效的旧提交限制，恢复来源绑定约束。
ALTER TABLE governance.restriction
    DROP CONSTRAINT restriction_check3,
    ADD CONSTRAINT restriction_binding_requires_source
        CHECK (binding_revision IS NULL OR source_id IS NOT NULL);
