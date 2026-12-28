CREATE SCHEMA service;

-- 交接和实发沿用同一标识。准备完成不代表已经发送。
CREATE TABLE service.handoff (
    id uuid PRIMARY KEY,
    authorized_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    disclosure_id uuid NOT NULL UNIQUE REFERENCES governance.audit,
    recipient text NOT NULL,
    purpose text NOT NULL,
    query_basis jsonb NOT NULL,
    output_basis jsonb NOT NULL,
    interruption text CHECK (interruption IN ('not_started','headers_only','body_unknown')),
    observed_bytes bigint CHECK (observed_bytes >= 0)
);

CREATE TABLE service.delivery_input (
    delivery_id uuid NOT NULL REFERENCES service.handoff,
    role_key text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    submission_id uuid NOT NULL REFERENCES ingestion.submission,
    contract_revision uuid NOT NULL REFERENCES model.revision,
    model_revision uuid NOT NULL REFERENCES model.revision,
    read_decision uuid NOT NULL REFERENCES governance.audit,
    input_scope jsonb NOT NULL,
    dependencies jsonb NOT NULL,
    PRIMARY KEY (delivery_id,role_key,ordinal)
);

CREATE INDEX delivery_by_submission ON service.delivery_input (submission_id,delivery_id);

-- 只有完整同步响应越过 ASGI 发送边界，才写入 L0。
CREATE TABLE service.delivery (
    id uuid PRIMARY KEY REFERENCES service.handoff,
    confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    body_bytes bigint NOT NULL CHECK (body_bytes > 0)
);
