-- +goose Up
-- 批量接口父层幂等记录：约束同一 (tenant_id, actor, operation, request_key) 必须携带相同的规范化请求体指纹，
-- 同 Key 换请求体时确定性返回 409 idempotency_conflict；行级安全按 app.tenant_id 隔离。
CREATE TABLE gw_batch_attempts (
    tenant_id   text NOT NULL CHECK (tenant_id ~ '^tnt_[0-9A-HJKMNP-TV-Z]{26}$'),
    actor       text NOT NULL,
    operation   text NOT NULL CHECK (operation IN ('objects_batch', 'evidence_resolve')),
    request_key text NOT NULL,
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, actor, operation, request_key)
);

ALTER TABLE gw_batch_attempts ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON gw_batch_attempts
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- +goose ENVSUB ON
REVOKE UPDATE, DELETE, TRUNCATE ON gw_batch_attempts FROM ${MIAOQIA_DB_APP_ROLE};
-- +goose ENVSUB OFF

-- +goose Down
DROP TABLE gw_batch_attempts;
