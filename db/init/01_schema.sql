-- =============================================================================
-- 充电桩心跳：月分区拆分演示库初始化脚本
-- 由 PostgreSQL 官方镜像的 /docker-entrypoint-initdb.d 自动执行（仅首次初始化）
-- 所有时间均按 UTC 解释；分区边界使用 timestamptz + '+00' 字面量。
-- 本脚本也可重复执行（对象均 IF NOT EXISTS / 数据带守卫）。
-- =============================================================================

BEGIN;

-- ---------------------------------------------------------------------------
-- 充电桩档案
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS charging_pile (
    id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pile_code TEXT NOT NULL UNIQUE,
    name      TEXT NOT NULL,
    region    TEXT NOT NULL DEFAULT '未分区'
);

-- ---------------------------------------------------------------------------
-- 心跳父表：按 received_at（UTC）范围分区
--   主键必须包含分区键 => (id, received_at)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS heartbeat (
    id           BIGINT GENERATED ALWAYS AS IDENTITY,
    pile_id      BIGINT NOT NULL REFERENCES charging_pile (id),
    received_at  TIMESTAMPTZ NOT NULL,
    status       SMALLINT NOT NULL DEFAULT 1,          -- 1=在线心跳 0=离线
    voltage_v    NUMERIC(6, 2),
    current_a    NUMERIC(6, 2),
    power_kw     NUMERIC(8, 3),
    soc_pct      SMALLINT CHECK (soc_pct IS NULL OR soc_pct BETWEEN 0 AND 100),
    signal_dbm   SMALLINT,
    payload      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT heartbeat_pkey PRIMARY KEY (id, received_at)
) PARTITION BY RANGE (received_at);

-- 父表上的分区索引（会自动在每个子分区上建立对应索引）
CREATE INDEX IF NOT EXISTS idx_heartbeat_pile_time ON heartbeat (pile_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_heartbeat_time     ON heartbeat (received_at);

-- ---------------------------------------------------------------------------
-- 固定演示月份分区：2026-05 / 2026-06（拆分目标）/ 2026-07
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS heartbeat_202605
    PARTITION OF heartbeat
    FOR VALUES FROM (TIMESTAMPTZ '2026-05-01 00:00:00+00')
                TO (TIMESTAMPTZ '2026-06-01 00:00:00+00');

CREATE TABLE IF NOT EXISTS heartbeat_202606
    PARTITION OF heartbeat
    FOR VALUES FROM (TIMESTAMPTZ '2026-06-01 00:00:00+00')
                TO (TIMESTAMPTZ '2026-07-01 00:00:00+00');

CREATE TABLE IF NOT EXISTS heartbeat_202607
    PARTITION OF heartbeat
    FOR VALUES FROM (TIMESTAMPTZ '2026-07-01 00:00:00+00')
                TO (TIMESTAMPTZ '2026-08-01 00:00:00+00');

-- 当月分区（按数据库当前 UTC 月份动态创建，保证“现在追加”也有落点）
DO $$
DECLARE
    v_month_start TIMESTAMPTZ := date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
    v_month_end   TIMESTAMPTZ := v_month_start + INTERVAL '1 month';
    v_name        TEXT := 'heartbeat_' || to_char(v_month_start AT TIME ZONE 'UTC', 'YYYYMM');
BEGIN
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS %I PARTITION OF heartbeat FOR VALUES FROM (%L) TO (%L)',
        v_name, v_month_start, v_month_end);
END
$$;

-- ---------------------------------------------------------------------------
-- 拆分任务状态表（FastAPI 后端读写；服务重启后据此恢复/标记中断任务）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS split_job (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    parent_schema   TEXT NOT NULL DEFAULT 'public',
    parent_table    TEXT NOT NULL DEFAULT 'heartbeat',
    old_partition   TEXT NOT NULL,
    month_start     TIMESTAMPTZ NOT NULL,
    month_end       TIMESTAMPTZ NOT NULL,
    cut_date        DATE NOT NULL,
    cut_at          TIMESTAMPTZ NOT NULL,           -- 切点 UTC 00:00，当天归后段
    front_name      TEXT NOT NULL,                  -- 前段暂存/最终分区
    back_name       TEXT NOT NULL,                  -- 后段暂存/最终分区
    status          TEXT NOT NULL DEFAULT 'created',
        -- created / copying / copy_done / switching? 见后端常量：
        -- created, copying, copy_done, switching, switched, copy_failed, switch_failed
    source_count    BIGINT NOT NULL DEFAULT 0,      -- 复制开始时原分区行数
    copied_front    BIGINT NOT NULL DEFAULT 0,      -- 初次复制：前段行数
    copied_back     BIGINT NOT NULL DEFAULT 0,      -- 初次复制：后段行数
    catch_front     BIGINT NOT NULL DEFAULT 0,      -- 切换时补拷：前段行数
    catch_back      BIGINT NOT NULL DEFAULT 0,      -- 切换时补拷：后段行数
    fault_inject    BOOLEAN NOT NULL DEFAULT FALSE,
    copy_error      TEXT,
    switch_error    TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at      TIMESTAMPTZ,
    copied_at       TIMESTAMPTZ,
    switched_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_split_job_status ON split_job (status, id DESC);

-- updated_at 自动维护
CREATE OR REPLACE FUNCTION split_job_set_updated_at() RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_split_job_updated ON split_job;
CREATE TRIGGER trg_split_job_updated
    BEFORE UPDATE ON split_job
    FOR EACH ROW EXECUTE FUNCTION split_job_set_updated_at();

-- ---------------------------------------------------------------------------
-- 样例数据：12 个充电桩
-- ---------------------------------------------------------------------------
INSERT INTO charging_pile (pile_code, name, region)
SELECT 'CP-' || lpad(g::TEXT, 3, '0'),
       '示例充电桩 ' || g,
       (ARRAY['华北', '华东', '华南', '西南'])[1 + (g % 4)]
FROM generate_series(1, 12) AS g
ON CONFLICT (pile_code) DO NOTHING;

-- 2026-05 与 2026-07 各放少量心跳，用于分区总览/查询演示
INSERT INTO heartbeat (pile_id, received_at, status, voltage_v, current_a, power_kw,
                      soc_pct, signal_dbm, payload)
SELECT p.id,
       TIMESTAMPTZ '2026-05-01 00:00:00+00' + (s * INTERVAL '3 hours') + (p.id % 10) * INTERVAL '3 minute',
       1,
       round((375 + random() * 25)::numeric, 2),
       round((8 + random() * 40)::numeric, 2),
       round((3 + random() * 60)::numeric, 3),
       20 + (s % 80),
       -60 - (s % 40),
       jsonb_build_object('seed', 'may', 'slot', s)
FROM charging_pile p
CROSS JOIN generate_series(0, 119) AS s
WHERE p.pile_code LIKE 'CP-%'
  AND NOT EXISTS (SELECT 1 FROM heartbeat h WHERE h.payload->>'seed' = 'may' AND h.pile_id = p.id);

INSERT INTO heartbeat (pile_id, received_at, status, voltage_v, current_a, power_kw,
                      soc_pct, signal_dbm, payload)
SELECT p.id,
       TIMESTAMPTZ '2026-07-01 00:00:00+00' + (s * INTERVAL '3 hours') + (p.id % 10) * INTERVAL '3 minute',
       1,
       round((375 + random() * 25)::numeric, 2),
       round((8 + random() * 40)::numeric, 2),
       round((3 + random() * 60)::numeric, 3),
       20 + (s % 80),
       -60 - (s % 40),
       jsonb_build_object('seed', 'jul', 'slot', s)
FROM charging_pile p
CROSS JOIN generate_series(0, 119) AS s
WHERE p.pile_code LIKE 'CP-%'
  AND NOT EXISTS (SELECT 1 FROM heartbeat h WHERE h.payload->>'seed' = 'jul' AND h.pile_id = p.id);

-- ---------------------------------------------------------------------------
-- 2026-06 主拆分月份：12 桩 × 30 天 × 每 30 分钟 = 17280 条规则心跳
-- 时间均落在 [2026-06-01, 2026-07-01) UTC 内（加桩号偏移 < 30 分钟）
-- ---------------------------------------------------------------------------
INSERT INTO heartbeat (pile_id, received_at, status, voltage_v, current_a, power_kw,
                      soc_pct, signal_dbm, payload)
SELECT p.id,
       TIMESTAMPTZ '2026-06-01 00:00:00+00'
           + (s * INTERVAL '30 minutes')
           + (((p.id % 15) * 2) * INTERVAL '1 minute'),
       CASE WHEN random() < 0.03 THEN 0 ELSE 1 END,
       round((372 + random() * 28)::numeric, 2),
       round((6 + random() * 46)::numeric, 2),
       round((2 + random() * 68)::numeric, 3),
       (15 + (s / 2 + p.id) % 85)::SMALLINT,
       (-58 - (s % 45))::SMALLINT,
       jsonb_build_object('seed', 'june', 'slot', s, 'pile', p.pile_code)
FROM charging_pile p
CROSS JOIN generate_series(0, 29 * 48 + 47) AS s   -- 0..1439
WHERE p.pile_code IN (SELECT pile_code FROM charging_pile ORDER BY id LIMIT 12)
  AND NOT EXISTS (SELECT 1 FROM heartbeat h WHERE h.payload->>'seed' = 'june' AND h.pile_id = p.id);

-- 切点边界探针：明确落在 2026-06-15 00:00:00 UTC（切点当天，应归后段）
INSERT INTO heartbeat (pile_id, received_at, status, voltage_v, current_a, power_kw,
                      soc_pct, signal_dbm, payload)
SELECT p.id,
       TIMESTAMPTZ '2026-06-15 00:00:00+00',
       1, 398.50, 32.10, 12.800, 77, -71,
       jsonb_build_object('probe', 'cut-exact', 'pile', p.pile_code)
FROM charging_pile p
WHERE p.id <= 4
  AND NOT EXISTS (SELECT 1 FROM heartbeat h
                  WHERE h.payload->>'probe' = 'cut-exact' AND h.pile_id = p.id);

-- 切点前一秒探针（应归前段）
INSERT INTO heartbeat (pile_id, received_at, status, voltage_v, current_a, power_kw,
                      soc_pct, signal_dbm, payload)
SELECT p.id,
       TIMESTAMPTZ '2026-06-14 23:59:59+00',
       1, 399.00, 30.00, 11.970, 76, -72,
       jsonb_build_object('probe', 'just-before-cut', 'pile', p.pile_code)
FROM charging_pile p
WHERE p.id <= 2
  AND NOT EXISTS (SELECT 1 FROM heartbeat h
                  WHERE h.payload->>'probe' = 'just-before-cut' AND h.pile_id = p.id);

-- 当月最近若干小时的零星心跳（让默认“现在追加/查询”也有数据）
DO $$
DECLARE
    v_month_start TIMESTAMPTZ := date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
BEGIN
    INSERT INTO heartbeat (pile_id, received_at, status, voltage_v, current_a, power_kw,
                           soc_pct, signal_dbm, payload)
    SELECT p.id,
           now() - (g * INTERVAL '2 hour') - (p.id * INTERVAL '7 minute'),
           1, 380 + (random() * 20)::numeric(6,2),
           round((10 + random() * 40)::numeric, 2),
           round((4 + random() * 55)::numeric, 3),
           30 + (g % 70), -65 - (g % 30),
           jsonb_build_object('seed', 'current-month', 'g', g)
    FROM charging_pile p
    CROSS JOIN generate_series(0, 23) AS g
    WHERE NOT EXISTS (SELECT 1 FROM heartbeat h
                      WHERE h.payload->>'seed' = 'current-month' AND h.pile_id = p.id);
END
$$;

COMMIT;

-- 便于容器启动后人工核对
SELECT 'init done' AS stage,
       (SELECT count(*) FROM charging_pile) AS piles,
       (SELECT count(*) FROM heartbeat) AS heartbeats;
