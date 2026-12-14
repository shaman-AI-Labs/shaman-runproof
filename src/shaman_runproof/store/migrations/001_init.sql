-- Shaman RunProof schema v1 (PostgreSQL 17). Applied inside one transaction by shaman_runproof.store.pg.Store.migrate().

CREATE TABLE IF NOT EXISTS rp_task_runs (
    run_id        uuid PRIMARY KEY,
    instance_id   text NOT NULL,
    scope         text NOT NULL,
    task_id       text NOT NULL,
    task_version  text NOT NULL,
    params        jsonb NOT NULL,
    state         text NOT NULL CHECK (state IN ('PENDING','RUNNING','SUCCEEDED','FAILED')),
    result_code   text,
    steps_used    int  NOT NULL DEFAULT 0,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz
);
CREATE INDEX IF NOT EXISTS rp_task_runs_scope ON rp_task_runs (instance_id, scope, created_at DESC);

CREATE TABLE IF NOT EXISTS rp_attempts (
    attempt_id        uuid PRIMARY KEY,
    run_id            uuid NOT NULL REFERENCES rp_task_runs(run_id),
    step_no           int  NOT NULL CHECK (step_no >= 1),
    attempt_no        int  NOT NULL CHECK (attempt_no >= 1),
    owner             text NOT NULL,
    lease_until       timestamptz NOT NULL,
    state             text NOT NULL CHECK (state IN ('RESERVED','RUNNING','PASS','FAIL','ROLLBACK','ABANDONED')),
    action_key        text NOT NULL,
    error_code        text,
    container_name    text,
    cleanup_confirmed boolean,
    diagnostics       jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, step_no, attempt_no)
);
CREATE INDEX IF NOT EXISTS rp_attempts_live ON rp_attempts (state, lease_until) WHERE state IN ('RESERVED','RUNNING');

CREATE TABLE IF NOT EXISTS rp_evidence (
    evidence_id  uuid PRIMARY KEY,
    attempt_id   uuid NOT NULL UNIQUE REFERENCES rp_attempts(attempt_id),
    run_id       uuid NOT NULL REFERENCES rp_task_runs(run_id),
    scope        text NOT NULL,
    body         jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rp_facts (
    fact_id          bigserial PRIMARY KEY,
    run_id           uuid NOT NULL REFERENCES rp_task_runs(run_id),
    attempt_id       uuid NOT NULL REFERENCES rp_attempts(attempt_id),
    evidence_id      uuid NOT NULL REFERENCES rp_evidence(evidence_id),
    scope            text NOT NULL,
    fact_key         text NOT NULL,
    fact             jsonb NOT NULL,
    status           text NOT NULL DEFAULT 'VERIFIED' CHECK (status IN ('VERIFIED','RETRACTED')),
    verifier_id      text NOT NULL,
    verifier_version text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    retracted_at     timestamptz,
    UNIQUE (evidence_id, fact_key)
);

CREATE TABLE IF NOT EXISTS rp_execution_log (
    id          bigserial PRIMARY KEY,
    run_id      uuid REFERENCES rp_task_runs(run_id),
    attempt_id  uuid,
    ts          timestamptz NOT NULL DEFAULT now(),
    level       text NOT NULL,
    event       text NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS rp_execution_log_run ON rp_execution_log (run_id, id);

CREATE TABLE IF NOT EXISTS rp_guard_rules (
    rule_id          bigserial PRIMARY KEY,
    dedup_key        text NOT NULL UNIQUE,
    scope            text NOT NULL,
    tool             text NOT NULL,
    verifier_version text NOT NULL,
    error_code       text NOT NULL,
    condition        jsonb NOT NULL,
    hint             text NOT NULL,
    status           text NOT NULL DEFAULT 'CANDIDATE' CHECK (status IN ('CANDIDATE','ACTIVE','EXPIRED','REJECTED')),
    hard             boolean NOT NULL DEFAULT false,
    evidence_id      uuid NOT NULL REFERENCES rp_evidence(evidence_id),
    embedding        real[],
    seen_count       int NOT NULL DEFAULT 1,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    expires_at       timestamptz
);

CREATE TABLE IF NOT EXISTS rp_guard_rule_history (
    id          bigserial PRIMARY KEY,
    rule_id     bigint NOT NULL REFERENCES rp_guard_rules(rule_id),
    changed_at  timestamptz NOT NULL DEFAULT now(),
    old_status  text,
    new_status  text NOT NULL,
    actor       text NOT NULL,
    note        text
);
