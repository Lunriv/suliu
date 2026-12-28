-- 虚拟版只固定规则，不声称已观察成员数、完整性或质量。
ALTER TABLE storage.revision
    ALTER COLUMN member_count DROP NOT NULL,
    ADD COLUMN virtual_calculation uuid REFERENCES computation.revision,
    ADD COLUMN virtual_port text,
    ADD COLUMN virtual_binding jsonb,
    ADD CHECK ((virtual_calculation IS NULL)=(member_count IS NOT NULL)
        AND (virtual_calculation IS NULL)=(virtual_port IS NULL)
        AND (virtual_calculation IS NULL)=(virtual_binding IS NULL)
        AND (virtual_calculation IS NULL OR coverage='unknown'));
CREATE INDEX virtual_revision ON storage.revision(virtual_calculation) WHERE virtual_calculation IS NOT NULL;
