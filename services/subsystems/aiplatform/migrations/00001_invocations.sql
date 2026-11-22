-- +goose Up
-- 模型调用计量记录追加式存储：只保存元数据与输入内容哈希，不保存输入输出原文。
-- 应用账号只能写入与查询，不能修改或删除。
CREATE TABLE aip_invocations (
    id              text PRIMARY KEY,
    call_id         text NOT NULL,
    occurred_at     timestamptz NOT NULL,
    tenant_id       text NOT NULL DEFAULT '',
    principal_id    text NOT NULL DEFAULT '',
    purpose         text NOT NULL DEFAULT '',
    task            text NOT NULL,
    prompt_ref      text NOT NULL DEFAULT '',
    capability      text NOT NULL,
    classification  text NOT NULL,
    endpoint        text NOT NULL DEFAULT '',
    provider        text NOT NULL DEFAULT '',
    model           text NOT NULL DEFAULT '',
    model_version   text NOT NULL DEFAULT '',
    attempt         integer NOT NULL CHECK (attempt >= 0),
    input_hash      text NOT NULL,
    billing_unit    text NOT NULL DEFAULT '',
    input_tokens    integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens   integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    requests        integer NOT NULL DEFAULT 0 CHECK (requests >= 0),
    cost_micro_yuan bigint NOT NULL DEFAULT 0 CHECK (cost_micro_yuan >= 0),
    cost_unknown    boolean NOT NULL DEFAULT false,
    latency_ms      bigint NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    status          text NOT NULL CHECK (status IN ('ok', 'failed', 'rejected')),
    outcome         text NOT NULL DEFAULT '',
    error_code      text NOT NULL DEFAULT '',
    recorded_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX aip_invocations_tenant_at ON aip_invocations (tenant_id, occurred_at DESC);
CREATE INDEX aip_invocations_call_id ON aip_invocations (call_id, attempt);
CREATE INDEX aip_invocations_task_at ON aip_invocations (task, occurred_at DESC);

-- +goose ENVSUB ON
REVOKE UPDATE, DELETE, TRUNCATE ON aip_invocations FROM ${MIAOQIA_DB_APP_ROLE};
-- +goose ENVSUB OFF

-- +goose Down
DROP TABLE aip_invocations;
