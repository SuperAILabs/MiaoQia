-- +goose Up
-- 研究案例与不可变报告快照（租户私有数据，行级安全按 app.tenant_id 隔离）。
CREATE TABLE res_cases (
    id             text PRIMARY KEY CHECK (id ~ '^rsc_[0-9A-HJKMNP-TV-Z]{26}$'),
    tenant_id      text NOT NULL CHECK (tenant_id ~ '^tnt_[0-9A-HJKMNP-TV-Z]{26}$'),
    org_unit_id    text NOT NULL CHECK (org_unit_id = 'root' OR org_unit_id ~ '^unt_[0-9A-HJKMNP-TV-Z]{26}$'),
    template       text NOT NULL CHECK (template <> ''),
    notice_id      text NOT NULL CHECK (notice_id ~ '^ntc_[0-9A-HJKMNP-TV-Z]{26}$'),
    notice_version bigint NOT NULL CHECK (notice_version >= 1),
    signal_id      text CHECK (signal_id IS NULL OR signal_id ~ '^sig_[0-9A-HJKMNP-TV-Z]{26}$'),
    status         text NOT NULL CHECK (status IN ('completed', 'partial')),
    created_by     text NOT NULL CHECK (created_by <> ''),
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, org_unit_id, template, notice_id, notice_version)
);

CREATE TABLE res_reports (
    case_id             text NOT NULL REFERENCES res_cases(id),
    tenant_id           text NOT NULL CHECK (tenant_id ~ '^tnt_[0-9A-HJKMNP-TV-Z]{26}$'),
    version             integer NOT NULL CHECK (version >= 1),
    report_json         jsonb NOT NULL,
    winner_history_json jsonb,
    data_as_of          timestamptz NOT NULL,
    model_provider      text NOT NULL DEFAULT '',
    model_name          text NOT NULL DEFAULT '',
    invocation_id       text NOT NULL DEFAULT '',
    created_by          text NOT NULL CHECK (created_by <> ''),
    created_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (case_id, version)
);

CREATE INDEX res_cases_tenant_created ON res_cases (tenant_id, created_at DESC);
CREATE INDEX res_cases_tenant_notice ON res_cases (tenant_id, notice_id, notice_version);

ALTER TABLE res_cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE res_reports ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON res_cases
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

CREATE POLICY tenant_isolation ON res_reports
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- +goose ENVSUB ON
REVOKE UPDATE, DELETE, TRUNCATE ON res_reports FROM ${MIAOQIA_DB_APP_ROLE};
REVOKE DELETE, TRUNCATE ON res_cases FROM ${MIAOQIA_DB_APP_ROLE};
-- +goose ENVSUB OFF

-- +goose Down
DROP TABLE res_reports;
DROP TABLE res_cases;
