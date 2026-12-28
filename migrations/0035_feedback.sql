-- 反馈只引用已按原绑定接收的成员。复核重走当前读权，不复制或改写原材料。
CREATE TABLE ingestion.material (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    submission_id uuid NOT NULL REFERENCES ingestion.submission,
    position bigint NOT NULL CHECK (position>=0),
    path text[] NOT NULL CHECK (cardinality(path)>0),
    purpose text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('receipt','use','outcome','correction')),
    submitted_by uuid NOT NULL REFERENCES governance.audit,
    UNIQUE (submission_id,position,path,purpose)
);

CREATE TABLE ingestion.material_review (
    material_id uuid PRIMARY KEY REFERENCES ingestion.material,
    accepted boolean NOT NULL,
    basis text NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    read_grant uuid NOT NULL REFERENCES governance.grant_record,
    reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- 订阅在交接事务内固定回传条款。到达 ASGI 传输边界前没有可核的实发。
CREATE TABLE service.feedback_contract (
    delivery_id uuid PRIMARY KEY REFERENCES service.handoff,
    level text NOT NULL CHECK (level IN ('L0','L1','L2','L3')),
    source_id uuid NOT NULL,
    binding_revision bigint NOT NULL,
    issuer text NOT NULL,
    path text[] NOT NULL CHECK (cardinality(path)>0),
    versions uuid[] NOT NULL CHECK (cardinality(versions)>0),
    members bigint NOT NULL CHECK (members>=0),
    basis text NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    window_start timestamptz,
    window_end timestamptz,
    CHECK (num_nonnulls(window_start,window_end)=0 OR
           (level='L3' AND num_nonnulls(window_start,window_end)=2 AND window_start<window_end)),
    FOREIGN KEY (source_id,binding_revision) REFERENCES ingestion.binding
);

CREATE TABLE service.receipt (
    material_id uuid PRIMARY KEY REFERENCES ingestion.material_review(material_id),
    delivery_id uuid NOT NULL REFERENCES service.delivery,
    kind text NOT NULL CHECK (kind IN ('receipt','use','outcome')),
    observed_at timestamptz NOT NULL,
    confirmed int8range NOT NULL,
    used_material uuid,
    window_start timestamptz,
    window_end timestamptz,
    FOREIGN KEY (delivery_id) REFERENCES service.feedback_contract,
    UNIQUE (delivery_id,material_id),
    FOREIGN KEY (delivery_id,used_material) REFERENCES service.receipt(delivery_id,material_id),
    CHECK ((kind='outcome' AND num_nonnulls(used_material,window_start,window_end)=3
           AND window_start<window_end AND window_end<=observed_at)
        OR (kind<>'outcome' AND num_nonnulls(used_material,window_start,window_end)=0))
);

-- B 可单独存在。核实差异不改变受管数据，真正采用仍须经过原要求与质量裁定。
CREATE TABLE ingestion.correction_review (
    material_id uuid PRIMARY KEY REFERENCES ingestion.material_review(material_id),
    correction_id uuid NOT NULL REFERENCES ingestion.submission,
    previous_id uuid NOT NULL REFERENCES storage.adoption,
    assessment_id uuid NOT NULL REFERENCES governance.audit
);
CREATE INDEX corrections_by_revision ON ingestion.correction_review(previous_id);

CREATE TABLE ingestion.correction_adoption (
    material_id uuid PRIMARY KEY REFERENCES ingestion.correction_review(material_id),
    adoption_id uuid NOT NULL UNIQUE REFERENCES storage.adoption,
    decision_id uuid NOT NULL REFERENCES governance.audit
);

-- 无键集合也可订阅。一个公开端口是一个独立分区，只承诺已核清单的完整替换。
CREATE TABLE service.subscription (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    identity_context jsonb NOT NULL,
    domain_key text NOT NULL,
    purpose text NOT NULL,
    scope text[] NOT NULL,
    recipient text NOT NULL,
    terms jsonb,
    terms_decision uuid REFERENCES governance.audit,
    ends_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','ended')),
    decision_id uuid NOT NULL REFERENCES governance.audit,
    CHECK ((terms IS NULL)=(terms_decision IS NULL))
);

CREATE TABLE service.subscription_base (
    subscription_id uuid NOT NULL REFERENCES service.subscription,
    generation bigint NOT NULL CHECK (generation>0),
    selection_id uuid NOT NULL REFERENCES service.selection,
    plan jsonb NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(subscription_id,generation)
);

CREATE TABLE service.subscription_change (
    decision_id uuid PRIMARY KEY REFERENCES governance.audit,
    subscription_id uuid NOT NULL,
    generation bigint NOT NULL,
    action text NOT NULL CHECK (action IN ('pause','resume','end','rebase')),
    basis text NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (subscription_id,generation) REFERENCES service.subscription_base
);

CREATE TABLE service.subscription_batch (
    delivery_id uuid PRIMARY KEY REFERENCES service.handoff,
    subscription_id uuid NOT NULL,
    generation bigint NOT NULL,
    partition_key text NOT NULL,
    FOREIGN KEY (subscription_id,generation) REFERENCES service.subscription_base
);
CREATE INDEX batches_by_partition ON service.subscription_batch
    (subscription_id,generation,partition_key);

-- 位置由实际选择链推导。签收与使用另按当前可核查的原件计算。
CREATE VIEW service.exchange_progress AS
SELECT b.subscription_id,b.generation,b.partition_key,b.delivery_id,
       s.number-base.number AS position,s.id AS selection_id
FROM service.subscription_batch b
JOIN service.subscription_base g USING(subscription_id,generation)
JOIN service.selection base ON base.id=g.selection_id
JOIN service.delivery d ON d.id=b.delivery_id
JOIN service.handoff h ON h.id=d.id
JOIN service.selection s ON s.id=h.selection_id;

-- 自助查阅通知时事件身份直接沿用原发布选择，不创建数据交付。
CREATE TABLE service.notification_ack (
    selection_id uuid NOT NULL REFERENCES service.selection,
    identity_context jsonb NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    basis text NOT NULL,
    acknowledged_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(selection_id,identity_context)
);

-- C 可直接用两组已证同口径的提供作对照，独立于 A 和 B。
CREATE TABLE runtime.change_review (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    objective text NOT NULL CHECK (objective IN ('handoff_us','response_bytes')),
    ceiling bigint NOT NULL CHECK (ceiling>0),
    observation_ms bigint NOT NULL CHECK (observation_ms>0),
    basis text NOT NULL,
    limitations text[] NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE runtime.change_sample (
    change_id uuid NOT NULL REFERENCES runtime.change_review,
    phase text NOT NULL CHECK (phase IN ('baseline','candidate','observation')),
    ordinal bigint NOT NULL CHECK (ordinal>=0),
    delivery_id uuid NOT NULL REFERENCES service.delivery,
    PRIMARY KEY (change_id,phase,ordinal),
    UNIQUE (change_id,delivery_id)
);
CREATE TABLE runtime.change_decision (
    change_id uuid NOT NULL REFERENCES runtime.change_review,
    action text NOT NULL CHECK (action IN ('adopt','observe','exit')),
    selection_id uuid NOT NULL REFERENCES service.selection,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    basis text NOT NULL,
    reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(change_id,action)
);
