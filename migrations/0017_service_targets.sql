-- U01 管理可发布的目标。内容选择、正式供应和交接均不随登记产生。
ALTER TABLE model.definition
    DROP CONSTRAINT definition_kind_check,
    ADD CONSTRAINT definition_kind_check CHECK (kind IN ('model','source_contract','mapping','service_contract'));

CREATE TABLE storage.asset (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    asset_key text NOT NULL,
    stopped_by uuid REFERENCES governance.audit,
    stop_basis text,
    CHECK ((stopped_by IS NULL) = (stop_basis IS NULL)),
    UNIQUE(domain_id,asset_key)
);

CREATE TABLE storage.asset_version (
    asset_id uuid NOT NULL REFERENCES storage.asset,
    number bigint NOT NULL,
    responsible text NOT NULL,
    maintenance_basis text NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    PRIMARY KEY(asset_id,number)
);

CREATE TABLE storage.asset_member (
    asset_id uuid NOT NULL,
    version bigint NOT NULL,
    item integer NOT NULL,
    port text NOT NULL,
    role_key text NOT NULL,
    ordinal bigint NOT NULL,
    dataset_id uuid NOT NULL REFERENCES storage.dataset,
    PRIMARY KEY(asset_id,version,item),
    FOREIGN KEY(asset_id,version) REFERENCES storage.asset_version,
    UNIQUE(asset_id,version,port),
    UNIQUE(asset_id,version,role_key,ordinal)
);

CREATE TABLE service.product (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    service_key text NOT NULL,
    exited_by uuid REFERENCES governance.audit,
    exit_basis text,
    CHECK ((exited_by IS NULL) = (exit_basis IS NULL)),
    UNIQUE(domain_id,service_key)
);

CREATE TABLE service.product_version (
    product_id uuid NOT NULL REFERENCES service.product,
    number bigint NOT NULL,
    responsible text NOT NULL,
    contract_revision uuid NOT NULL REFERENCES model.revision,
    scopes jsonb NOT NULL,
    succession text NOT NULL,
    exit_condition text NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    PRIMARY KEY(product_id,number)
);

-- 端口名在契约版内定位。独立资产永久引用明确的组成版和端口。
CREATE TABLE service.product_port (
    product_id uuid NOT NULL,
    version bigint NOT NULL,
    port text NOT NULL,
    dataset_id uuid REFERENCES storage.dataset,
    asset_id uuid,
    asset_version bigint,
    asset_port text,
    mapping_revision uuid REFERENCES model.revision,
    PRIMARY KEY(product_id,version,port),
    FOREIGN KEY(product_id,version) REFERENCES service.product_version,
    FOREIGN KEY(asset_id,asset_version,asset_port)
        REFERENCES storage.asset_member(asset_id,version,port) MATCH FULL,
    CHECK (num_nonnulls(dataset_id,asset_id)=1)
);

ALTER TABLE governance.grant_record
    DROP CONSTRAINT grant_record_check,
    ADD COLUMN asset_id uuid REFERENCES storage.asset,
    ADD COLUMN product_id uuid REFERENCES service.product,
    ADD CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id,dataset_id,content_id,asset_id,product_id)<=1);

DROP INDEX governance.current_grant;
CREATE UNIQUE INDEX current_grant ON governance.grant_record
    (organization,domain_key,subject,purpose,actor,delegation,role_key,
     definition_id,revision_id,source_id,binding_revision,submission_id,dataset_id,content_id,asset_id,product_id)
    NULLS NOT DISTINCT WHERE closed_at IS NULL;
