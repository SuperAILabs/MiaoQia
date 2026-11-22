-- +goose Up
-- 将 audit_entries 升级为按 occurred_at 按月范围分区（数据架构第 8 节、容量规划第 3 节）。
-- 保留既有数据，创建 2026-10 至 2027-12 月分区及兜底 DEFAULT 分区，并继续收回应用账号的修改/删除/截断权限。
ALTER TABLE audit_entries RENAME TO audit_entries_legacy;
ALTER INDEX audit_entries_resource RENAME TO audit_entries_legacy_resource;
ALTER INDEX audit_entries_tenant RENAME TO audit_entries_legacy_tenant;

CREATE TABLE audit_entries (
    id          text        NOT NULL,
    event_id    text        NOT NULL,
    tenant_id   text,
    actor       text        NOT NULL,
    actor_kind  text        NOT NULL,
    subsystem   text        NOT NULL,
    action      text        NOT NULL,
    resource    text        NOT NULL,
    result      text        NOT NULL,
    basis       text,
    occurred_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (id, occurred_at),
    UNIQUE (event_id, occurred_at)
) PARTITION BY RANGE (occurred_at);

CREATE INDEX audit_entries_resource ON audit_entries (resource, occurred_at);
CREATE INDEX audit_entries_tenant ON audit_entries (tenant_id, occurred_at);

-- +goose StatementBegin
CREATE OR REPLACE FUNCTION audit_ensure_month_partition(target_month timestamptz, app_role text DEFAULT '') RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
    month_start timestamptz := date_trunc('month', target_month AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
    month_end   timestamptz := month_start + interval '1 month';
    part_name   text        := format('audit_entries_%s', to_char(month_start AT TIME ZONE 'UTC', 'YYYY_MM'));
BEGIN
    IF to_regclass(format('public.%I', part_name)) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %I PARTITION OF audit_entries FOR VALUES FROM (%L) TO (%L)',
            part_name, month_start, month_end
        );
    END IF;
    IF app_role <> '' AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON %I FROM %I', part_name, app_role);
    END IF;
    RETURN part_name;
END;
$$;
-- +goose StatementEnd

-- +goose ENVSUB ON
SELECT audit_ensure_month_partition(m, '${MIAOQIA_DB_APP_ROLE}')
FROM generate_series(
    TIMESTAMPTZ '2026-10-01 00:00:00+00',
    TIMESTAMPTZ '2027-12-01 00:00:00+00',
    interval '1 month'
) AS m;

CREATE TABLE audit_entries_default PARTITION OF audit_entries DEFAULT;

REVOKE UPDATE, DELETE, TRUNCATE ON audit_entries FROM ${MIAOQIA_DB_APP_ROLE};
REVOKE UPDATE, DELETE, TRUNCATE ON audit_entries_default FROM ${MIAOQIA_DB_APP_ROLE};
-- +goose ENVSUB OFF

INSERT INTO audit_entries (id, event_id, tenant_id, actor, actor_kind, subsystem, action, resource, result, basis, occurred_at, recorded_at)
SELECT id, event_id, tenant_id, actor, actor_kind, subsystem, action, resource, result, basis, occurred_at, recorded_at
FROM audit_entries_legacy;

DROP TABLE audit_entries_legacy;

-- +goose Down
CREATE TABLE audit_entries_unpartitioned (
    id          text PRIMARY KEY,
    event_id    text NOT NULL UNIQUE,
    tenant_id   text,
    actor       text NOT NULL,
    actor_kind  text NOT NULL,
    subsystem   text NOT NULL,
    action      text NOT NULL,
    resource    text NOT NULL,
    result      text NOT NULL,
    basis       text,
    occurred_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO audit_entries_unpartitioned (id, event_id, tenant_id, actor, actor_kind, subsystem, action, resource, result, basis, occurred_at, recorded_at)
SELECT id, event_id, tenant_id, actor, actor_kind, subsystem, action, resource, result, basis, occurred_at, recorded_at
FROM audit_entries;
DROP TABLE audit_entries;
DROP FUNCTION IF EXISTS audit_ensure_month_partition(timestamptz, text);
ALTER TABLE audit_entries_unpartitioned RENAME TO audit_entries;
CREATE INDEX audit_entries_resource ON audit_entries (resource, occurred_at);
CREATE INDEX audit_entries_tenant ON audit_entries (tenant_id, occurred_at);
-- +goose ENVSUB ON
REVOKE UPDATE, DELETE, TRUNCATE ON audit_entries FROM ${MIAOQIA_DB_APP_ROLE};
-- +goose ENVSUB OFF
