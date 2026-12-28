-- U06 清单只写一次。是否已签发由实际选择证明，候选本身不供数。
CREATE TABLE service.release (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset_id uuid REFERENCES storage.dataset,
    asset_id uuid,
    asset_version bigint,
    product_id uuid,
    service_version bigint,
    FOREIGN KEY(asset_id,asset_version) REFERENCES storage.asset_version MATCH FULL,
    FOREIGN KEY(product_id,service_version) REFERENCES service.product_version MATCH FULL,
    CHECK (num_nonnulls(dataset_id,asset_id,product_id)=1),
    target_kind text GENERATED ALWAYS AS
        (CASE WHEN dataset_id IS NOT NULL THEN 'dataset'
              WHEN asset_id IS NOT NULL THEN 'asset' ELSE 'product' END) STORED,
    target_id uuid GENERATED ALWAYS AS (coalesce(dataset_id,asset_id,product_id)) STORED,
    purpose text NOT NULL,
    recipient text NOT NULL,
    scope_key text NOT NULL,
    valid_until timestamptz,
    expected_selection uuid,
    prepared_by uuid NOT NULL REFERENCES governance.audit,
    UNIQUE (id,target_kind,target_id,purpose,recipient,scope_key)
);

CREATE TABLE service.release_item (
    release_id uuid NOT NULL REFERENCES service.release,
    item integer NOT NULL,
    port text NOT NULL,
    role_key text NOT NULL,
    ordinal bigint NOT NULL,
    dataset_id uuid NOT NULL,
    partition_key text NOT NULL,
    content_id uuid NOT NULL,
    model_revision uuid NOT NULL,
    requirement_id uuid NOT NULL,
    representation_id uuid REFERENCES storage.representation,
    retain_until timestamptz,
    PRIMARY KEY (release_id,item),
    UNIQUE (release_id,port),
    UNIQUE (release_id,role_key,ordinal),
    FOREIGN KEY(dataset_id,partition_key,content_id) REFERENCES storage.revision(dataset_id,scope_key,id),
    FOREIGN KEY(content_id,model_revision) REFERENCES storage.revision(id,model_revision),
    FOREIGN KEY(dataset_id,requirement_id) REFERENCES storage.requirement(dataset_id,id),
    CHECK (representation_id IS NULL OR retain_until IS NOT NULL)
);
CREATE INDEX releases_by_content ON service.release_item(content_id,release_id);

-- 当前接受明确接收方和立即生效。真实范围相同的选择共用次序，改名或服务换版不能另起一条链。
CREATE TABLE service.selection (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    release_id uuid NOT NULL,
    target_kind text NOT NULL,
    target_id uuid NOT NULL,
    purpose text NOT NULL,
    recipient text NOT NULL,
    scope_key text NOT NULL,
    number bigint NOT NULL,
    previous_id uuid,
    approval text NOT NULL,
    effective_at timestamptz NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    evidence jsonb NOT NULL,
    FOREIGN KEY(release_id,target_kind,target_id,purpose,recipient,scope_key)
        REFERENCES service.release(id,target_kind,target_id,purpose,recipient,scope_key),
    UNIQUE (target_kind,target_id,purpose,recipient,number),
    UNIQUE (id,target_kind,target_id,purpose,recipient,scope_key),
    FOREIGN KEY(previous_id,target_kind,target_id,purpose,recipient,scope_key)
        REFERENCES service.selection(id,target_kind,target_id,purpose,recipient,scope_key)
);
CREATE INDEX selections_by_release ON service.selection(release_id,previous_id);
ALTER TABLE service.release ADD FOREIGN KEY(expected_selection,target_kind,target_id,purpose,recipient,scope_key)
    REFERENCES service.selection(id,target_kind,target_id,purpose,recipient,scope_key);

-- 先按真实范围取最后一次选择，再判断是否到期。失效不回落到更早的版本。
CREATE VIEW service.supply_head AS
SELECT h.*, r.valid_until IS NULL OR statement_timestamp()<r.valid_until AS active
FROM (
    SELECT DISTINCT ON (target_kind,target_id,purpose,recipient)
        target_kind,target_id,purpose,recipient,number,id,release_id,scope_key
    FROM service.selection
    ORDER BY target_kind,target_id,purpose,recipient,number DESC
) h JOIN service.release r ON r.id=h.release_id;
