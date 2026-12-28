CREATE SCHEMA runtime;

-- 周期与责任范围不变。调额追加决定，原承诺继续引用原准入时的版本。
CREATE TABLE runtime.budget (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organization text NOT NULL,
    domain_key text NOT NULL,
    purpose text NOT NULL,
    subject text,
    work_kind text NOT NULL CHECK (work_kind IN ('evaluation', 'exploration')),
    unit text NOT NULL,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
    UNIQUE NULLS NOT DISTINCT
        (organization,domain_key,purpose,work_kind,unit,subject,starts_at,ends_at)
);

CREATE TABLE runtime.budget_limit (
    budget_id uuid NOT NULL REFERENCES runtime.budget,
    revision bigint NOT NULL CHECK (revision > 0),
    ceiling numeric NOT NULL CHECK (ceiling >= 0 AND ceiling < 'Infinity'),
    max_concurrency integer CHECK (max_concurrency > 0),
    basis text NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    PRIMARY KEY (budget_id, revision)
);

-- 只有实际计量的工作才登记。一个工作单位只有一项实耗，可同时受多个预算限制。
CREATE TABLE runtime.meter (
    work_id uuid PRIMARY KEY,
    identity_context jsonb NOT NULL,
    domain_key text NOT NULL,
    purpose text NOT NULL,
    scope text[] NOT NULL,
    work_kind text NOT NULL,
    request_ref text NOT NULL,
    reserved_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX meters_by_request ON runtime.meter(request_ref);

CREATE TABLE runtime.usage (
    work_id uuid NOT NULL REFERENCES runtime.meter,
    unit text NOT NULL,
    reserved numeric NOT NULL CHECK (reserved >= 0 AND reserved < 'Infinity'),
    actual numeric CHECK (actual >= 0 AND actual < 'Infinity'),
    settled_at timestamptz,
    evidence text,
    decision_id uuid REFERENCES governance.audit,
    PRIMARY KEY (work_id,unit),
    CHECK (decision_id IS NULL OR actual IS NOT NULL),
    CHECK (num_nonnulls(actual,settled_at,evidence) IN (0,3))
);

CREATE TABLE runtime.charge (
    budget_id uuid NOT NULL,
    revision bigint NOT NULL,
    work_id uuid NOT NULL,
    unit text NOT NULL,
    PRIMARY KEY (budget_id,work_id,unit),
    FOREIGN KEY (budget_id,revision) REFERENCES runtime.budget_limit,
    FOREIGN KEY (work_id,unit) REFERENCES runtime.usage
);
CREATE INDEX charges_by_work ON runtime.charge(work_id,unit);

CREATE VIEW runtime.balance AS
SELECT b.*,l.revision,l.ceiling,l.max_concurrency,t.settled,t.pending,
       l.ceiling-t.settled-t.pending AS available
FROM runtime.budget b
CROSS JOIN LATERAL (
    SELECT revision,ceiling,max_concurrency FROM runtime.budget_limit
    WHERE budget_id=b.id ORDER BY revision DESC LIMIT 1
) l
CROSS JOIN LATERAL (
    SELECT coalesce(sum(u.actual),0) AS settled,
        coalesce(sum(u.reserved) FILTER (WHERE u.actual IS NULL),0) AS pending
    FROM runtime.charge c JOIN runtime.usage u USING (work_id,unit)
    WHERE c.budget_id=b.id
) t;

-- 委托键只在原主体、受托关系、域、用途和动作中有意义。后台凭已核身份恢复工作。
CREATE TABLE runtime.task (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    identity_context jsonb NOT NULL,
    domain_key text NOT NULL,
    purpose text NOT NULL,
    scope text[] NOT NULL,
    action text NOT NULL CHECK (action IN ('evaluate','maintain')),
    work_key text,
    intent_digest bytea,
    accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decision_id uuid NOT NULL REFERENCES governance.audit,
    CHECK ((work_key IS NULL)=(intent_digest IS NULL))
);
CREATE UNIQUE INDEX task_by_intent ON runtime.task
    (identity_context,domain_key,purpose,scope,action,work_key) WHERE work_key IS NOT NULL;

CREATE TABLE runtime.run (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id uuid NOT NULL REFERENCES runtime.task,
    number bigint NOT NULL CHECK (number > 0),
    specification jsonb NOT NULL,
    virtual_inputs jsonb NOT NULL,
    ports text[] NOT NULL CHECK (cardinality(ports)>0),
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    deadline timestamptz,
    expires_at timestamptz NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','deferred','completed','cancelled','failed','expired')),
    reason text,
    finished_at timestamptz,
    UNIQUE(task_id,number),
    CHECK (deadline IS NULL OR deadline<=expires_at),
    CHECK ((status IN ('queued','running','deferred'))=(finished_at IS NULL))
);
CREATE UNIQUE INDEX open_run ON runtime.run(task_id) WHERE finished_at IS NULL;
CREATE INDEX pending_work ON runtime.run(registered_at) WHERE finished_at IS NULL;

CREATE TABLE runtime.cancellation (
    run_id uuid PRIMARY KEY REFERENCES runtime.run,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    basis text NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit
);

-- 一个端一次只由一个工作进程执行。认领提交与实际计算分开，不在计算中占住预算行。
CREATE TABLE runtime.attempt (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES runtime.run,
    port text NOT NULL,
    number bigint NOT NULL CHECK (number > 0),
    claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    outcome text,
    UNIQUE(run_id,number),
    UNIQUE(run_id,port,id),
    CHECK ((outcome IS NULL)=(finished_at IS NULL))
);
CREATE UNIQUE INDEX claimed_attempt ON runtime.attempt(run_id) WHERE finished_at IS NULL;

-- 当前每端为一个不可拆分段。尝试号不进入输出身份，复用总是指向原生产端。
CREATE TABLE runtime.run_output (
    run_id uuid NOT NULL REFERENCES runtime.run,
    port text NOT NULL,
    result_ref uuid NOT NULL REFERENCES computation.result,
    attempt_id uuid NOT NULL,
    origin_run uuid,
    confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(run_id,port),
    UNIQUE(run_id,port,result_ref),
    FOREIGN KEY(run_id,port,attempt_id) REFERENCES runtime.attempt(run_id,port,id),
    FOREIGN KEY(origin_run,port,result_ref) REFERENCES runtime.run_output(run_id,port,result_ref),
    CHECK (origin_run IS NULL OR origin_run<>run_id)
);
CREATE UNIQUE INDEX producing_output ON runtime.run_output(result_ref) WHERE origin_run IS NULL;

-- 持续维护的截止由本次产出的确定输入给出，当前选择只经原采用关系解析。
CREATE TABLE computation.maintenance (
    result_ref uuid PRIMARY KEY REFERENCES computation.result,
    basis jsonb NOT NULL
);
