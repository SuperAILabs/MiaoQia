-- +goose Up
-- 判断记录与追加式决策记录（AF-TENDER-SUPPLY；租户私有数据，行级安全按 app.tenant_id 隔离）。
CREATE TABLE asm_assessments (
    id                 text PRIMARY KEY CHECK (id ~ '^asm_[0-9A-HJKMNP-TV-Z]{26}$'),
    tenant_id          text NOT NULL CHECK (tenant_id ~ '^tnt_[0-9A-HJKMNP-TV-Z]{26}$'),
    org_unit_id        text NOT NULL CHECK (org_unit_id = 'root' OR org_unit_id ~ '^unt_[0-9A-HJKMNP-TV-Z]{26}$'),
    subject_id         text NOT NULL CHECK (subject_id <> ''),
    signal_id          text CHECK (signal_id IS NULL OR signal_id ~ '^sig_[0-9A-HJKMNP-TV-Z]{26}$'),
    research_case_id   text CHECK (research_case_id IS NULL OR research_case_id ~ '^rsc_[0-9A-HJKMNP-TV-Z]{26}$'),
    framework_id       text NOT NULL CHECK (framework_id = 'AF-TENDER-SUPPLY'),
    framework_version  text NOT NULL CHECK (framework_version <> ''),
    hard_gates_json    jsonb NOT NULL,
    rule_features_json jsonb NOT NULL,
    unknown_dimensions text[] NOT NULL DEFAULT '{}',
    hard_gate_status   text NOT NULL CHECK (hard_gate_status IN ('pass', 'fail', 'unknown')),
    recommendation     text NOT NULL CHECK (recommendation IN ('pursue', 'review', 'hold', 'drop')),
    status             text NOT NULL CHECK (status IN ('open', 'decided')),
    created_by         text NOT NULL CHECK (created_by <> ''),
    created_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE asm_decisions (
    id                    text PRIMARY KEY CHECK (id ~ '^dec_[0-9A-HJKMNP-TV-Z]{26}$'),
    assessment_id         text NOT NULL REFERENCES asm_assessments(id),
    tenant_id             text NOT NULL CHECK (tenant_id ~ '^tnt_[0-9A-HJKMNP-TV-Z]{26}$'),
    org_unit_id           text NOT NULL CHECK (org_unit_id = 'root' OR org_unit_id ~ '^unt_[0-9A-HJKMNP-TV-Z]{26}$'),
    action                text NOT NULL CHECK (action IN ('pursue', 'hold', 'drop')),
    rationale             text NOT NULL CHECK (rationale <> ''),
    overrides_failed_gate boolean NOT NULL DEFAULT false,
    approval_id           text CHECK (approval_id IS NULL OR approval_id ~ '^apr_[0-9A-HJKMNP-TV-Z]{26}$'),
    state                 text NOT NULL CHECK (state IN ('draft', 'pending_approval', 'recorded')),
    decided_by            text NOT NULL CHECK (decided_by <> ''),
    created_at            timestamptz NOT NULL DEFAULT now(),
    CHECK (NOT overrides_failed_gate OR (state IN ('pending_approval', 'draft') AND rationale <> ''))
);

CREATE INDEX asm_assessments_tenant_created ON asm_assessments (tenant_id, created_at DESC);
CREATE INDEX asm_decisions_assessment_created ON asm_decisions (assessment_id, created_at DESC);

ALTER TABLE asm_assessments ENABLE ROW LEVEL SECURITY;
ALTER TABLE asm_decisions ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON asm_assessments
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

CREATE POLICY tenant_isolation ON asm_decisions
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- +goose ENVSUB ON
REVOKE UPDATE, DELETE, TRUNCATE ON asm_decisions FROM ${MIAOQIA_DB_APP_ROLE};
REVOKE DELETE, TRUNCATE ON asm_assessments FROM ${MIAOQIA_DB_APP_ROLE};
-- +goose ENVSUB OFF

-- +goose Down
DROP TABLE asm_decisions;
DROP TABLE asm_assessments;
