-- 签发正文不变。停用按作出决定的时点和生效时点分别记录。
CREATE TABLE model.retirement (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    revision_id uuid NOT NULL REFERENCES model.revision,
    action text NOT NULL CHECK (action IN ('stop_adoption','retire')),
    applies_to text NOT NULL CHECK (applies_to IN ('binding','adoption','all')),
    reason text NOT NULL,
    decided_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    effective_at timestamptz NOT NULL,
    evidence jsonb NOT NULL,
    UNIQUE (revision_id,action,applies_to),
    CHECK (effective_at >= decided_at),
    CHECK (action <> 'retire' OR applies_to = 'all')
);
