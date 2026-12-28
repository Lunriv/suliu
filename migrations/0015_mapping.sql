-- 映射与模型、契约共用定义身份。两个端点在签发事务中写入现有绑定表。
ALTER TABLE model.definition
    DROP CONSTRAINT definition_kind_check,
    ADD CONSTRAINT definition_kind_check CHECK (kind IN ('model','source_contract','mapping'));
