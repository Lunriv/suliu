CREATE TABLE governance.judgment (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    content_id uuid NOT NULL REFERENCES storage.revision,
    requirement_id uuid NOT NULL REFERENCES storage.requirement,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    observation jsonb NOT NULL,
    assessed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (content_id,requirement_id,decision_id,id)
);
ALTER TABLE storage.adoption ADD COLUMN judgment_id uuid,
    ADD FOREIGN KEY (revision_id,requirement_id,decision_id,judgment_id)
        REFERENCES governance.judgment(content_id,requirement_id,decision_id,id);
