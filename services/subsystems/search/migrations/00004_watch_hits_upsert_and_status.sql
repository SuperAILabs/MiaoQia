-- +goose Up
-- 将 sea_watch_hits 升级为按 (watch_id, fact_id) 幂等覆盖并支持 status ('active' | 'retracted')：
-- 同公告 T+0（v1）命中后在 LLM 清洗/纠偏升版（v2）时原地刷新而不重复生成，
-- 若新版本不再匹配（或被撤回/ending），自动标记为 retracted 并在默认命中流中隐藏。

DELETE FROM sea_watch_hits h
USING (
    SELECT id,
           row_number() OVER (PARTITION BY watch_id, fact_id ORDER BY fact_version DESC, matched_at DESC, id DESC) AS rn
    FROM sea_watch_hits
) ranked
WHERE h.id = ranked.id AND ranked.rn > 1;

ALTER TABLE sea_watch_hits DROP CONSTRAINT sea_watch_hits_watch_id_fact_id_fact_version_key;
ALTER TABLE sea_watch_hits ADD CONSTRAINT sea_watch_hits_watch_fact_unique UNIQUE (watch_id, fact_id);
ALTER TABLE sea_watch_hits ADD COLUMN status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retracted'));
ALTER TABLE sea_watch_hits ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();

CREATE INDEX sea_watch_hits_watch_active_matched_idx
    ON sea_watch_hits (watch_id, matched_at DESC, id DESC)
    WHERE status = 'active';
CREATE INDEX sea_watch_hits_tenant_fact_active_idx
    ON sea_watch_hits (tenant_id, fact_id)
    WHERE status = 'active';

-- +goose Down
DROP INDEX IF EXISTS sea_watch_hits_tenant_fact_active_idx;
DROP INDEX IF EXISTS sea_watch_hits_watch_active_matched_idx;
ALTER TABLE sea_watch_hits DROP COLUMN updated_at;
ALTER TABLE sea_watch_hits DROP COLUMN status;
ALTER TABLE sea_watch_hits DROP CONSTRAINT sea_watch_hits_watch_fact_unique;
ALTER TABLE sea_watch_hits ADD CONSTRAINT sea_watch_hits_watch_id_fact_id_fact_version_key UNIQUE (watch_id, fact_id, fact_version);
