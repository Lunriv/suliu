-- 原有记录均是随采用成立的通过判断。主体、用途和权限沿 decision_id 取审计。
ALTER TABLE governance.judgment
    ADD COLUMN stage text NOT NULL DEFAULT 'adoption' CHECK (stage IN ('adoption','publication')),
    ADD COLUMN kind text NOT NULL DEFAULT 'assessment' CHECK (kind IN ('assessment','approval')),
    ADD COLUMN verdict text NOT NULL DEFAULT 'passed',
    ADD COLUMN basis_id uuid REFERENCES governance.judgment,
    ALTER COLUMN observation DROP NOT NULL,
    ADD CHECK ((kind='assessment' AND observation IS NOT NULL)
            OR (kind='approval' AND observation IS NULL AND basis_id IS NOT NULL AND verdict='passed'));

CREATE INDEX judgment_content_assessment ON governance.judgment(content_id, assessed_at DESC)
    WHERE kind='assessment';
