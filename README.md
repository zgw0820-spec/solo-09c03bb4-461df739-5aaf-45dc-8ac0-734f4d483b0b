# 充电桩心跳月分区拆分工作台

把 PostgreSQL 中充电桩心跳的一个**月分区**在线拆成**前段 / 后段**两个分区，
切点为库管选择的某个 UTC 日期，**切点当天 `00:00 UTC` 起归后段**。
拆分期间业务通过父表 `heartbeat` 照常追加、查询；切换在单个事务内原子完成，
失败自动回滚到原分区并可重试。配套 FastAPI 网页（中文界面）与 Docker Compose 一键启动。

## 一键启动（Docker Compose）

```bash
docker compose up --build
```

- 网页：http://localhost:8000
- PostgreSQL 16：`127.0.0.1:5432`（库/用户/密码：`heartbeat_demo / hb / hbpass_demo`）
- 首次启动时 `db/init/01_schema.sql` 自动建表、建分区并灌入样例数据
  （12 个充电桩；2026-05/06/07 三个月分区 + 当前月分区；其中 2026-06 有 17,286 行，
  含切点前后边界探针）。

> 重置演示库：`docker compose down -v` 后重新 `up --build`（`-v` 会删除数据卷，
> 初始化脚本会重新执行）。

## 网页演示剧本（约 1 分钟）

1. 打开 http://localhost:8000 ，右上角健康灯为绿色；右侧「实际分区边界（系统目录）」
   列出 `heartbeat_202605 / 202606 / 202607 / 202612` 及其真实 UTC 边界与行数。
2. 左栏「① 选择月分区与 UTC 切点」：分区选 `heartbeat_202606`，切点选 `2026-06-15`
   （日期选择器的 min/max 由该分区真实边界自动约束；月初/下月初会产生空段，PostgreSQL
   不允许，故禁止选择）。下方实时预览：
   - 前段 `[2026-06-01 00:00Z, 2026-06-15 00:00Z)`
   - 后段 `[2026-06-15 00:00Z, 2026-07-01 00:00Z)`（含 6/15 全天）
3. 点「创建任务并开始复制」。复制按 2000 行/批进行，批间停顿 0.35s（可用
   `COPY_BATCH_SLEEP` 调整），状态依次为 复制中 → 复制完成，进度条与 F/B 计数实时增长。
4. **复制中追加演示**：看到蓝色「复制进行中」横幅后，点
   「⚡ 复制中追加 3 条（切点前 → 应入前段补拷）」和
   「⚡ 复制中追加 3 条（含切点 00:00 → 后段）」；也可在「③ 心跳追加」表单手填 UTC
   时间追加。所有写入都走父表，立即返回实际落位分区 `heartbeat_202606`；
   「④ 经父表查询」可查到这些行。
5. **挂接失败与重试演示**：在任务卡勾选「故障注入：故意用错误边界挂接前段」，
   点「执行切换（按上方选项）」。切换事务会在 `ATTACH PARTITION` 约束校验时真实报错并
   整体回滚：页面出现红色失败框（含 PostgreSQL 原始错误），状态变为
   「切换失败（可重试）」；右侧分区表中 `heartbeat_202606` 仍在，且此时用追加表单
   写一条 6 月的心跳仍落入原分区。
6. 点「重试切换（正常挂接）」。切换在一个事务内完成：加父表 `SHARE ROW EXCLUSIVE`
   锁（阻塞写入、不阻塞查询）→ 反连接**只补拷尚未迁入的行** → `DETACH` 原月分区 →
   `ATTACH` 前段/后段 → 提交。成功框显示**切换补拷行数（前段 3 / 后段 3，
   若在失败后还追加过则相应增加）**。
7. 点「运行一致性核对」，页面逐项展示：父表行数=分区合计、父表无重复 id、
   原表无遗漏行、两段无越界、切点整点行全部在后段、原分区已脱钩。
8. 右侧分区表刷新为 `heartbeat_split_<job>_front / _back`（带角色标签与真实边界），
   「脱钩保留的原分区」列出完整保留的 `heartbeat_202606`（可用于回滚/核对/归档）。
   此后在「③」追加 2026-06-10 / 06-20 的心跳，会直接路由到前段/后段。

## 后端 API（也可用 curl 驱动）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（含 DB） |
| GET | `/api/overview` | 父表信息、**系统目录中的真实分区边界/行数**、暂存表、脱钩表、桩、最近任务 |
| GET | `/api/piles` | 充电桩列表 |
| GET | `/api/jobs` / `/api/jobs/{id}` | 任务列表 / 详情（状态与各项计数） |
| POST | `/api/split/jobs` | 创建任务 `{partition, cut_date}`（幂等复用同分区未完结任务） |
| POST | `/api/split/jobs/{id}/copy` | 启动/重试复制（后台线程，批量 + `ON CONFLICT DO NOTHING`，可安全重试） |
| POST | `/api/split/jobs/{id}/switch` | 切换 `{fault_inject: bool}`（后台单事务；故障注入触发真实 ATTACH 失败） |
| GET | `/api/jobs/{id}/verify` | 切换后不变量核对 |
| POST | `/api/heartbeats` | 经父表追加，`RETURNING ... tableoid::regclass` 返回实际落位分区 |
| GET | `/api/heartbeats` | 经父表查询（pile_id/pile_code/start/end/limit），每行带实际分区 |

## 拆分正确性设计

- **复制阶段不触碰父表分区集合**：先以父表为模板建两张普通暂存表
  `heartbeat_split_<job>_front/back`（含默认值、约束、索引），按主键区间分批把
  `[月初, 切点)` / `[切点, 下月初)` 的行拷入；复制期间父表仍只有原月分区，
  追加与查询全部走父表、落到原分区。
- **切换阶段单事务原子接管**：
  1. `pg_advisory_xact_lock` + 任务行 `FOR UPDATE` 串行化同一任务；
  2. `LOCK TABLE heartbeat IN SHARE ROW EXCLUSIVE MODE`：与 DML 的
     `ROW EXCLUSIVE` 冲突，**新写入在此等待**（已在途写事务先结束），
     但不阻塞 `SELECT`（`ACCESS SHARE`）；
  3. 对两张暂存表做 `NOT EXISTS` 反连接补拷，**只搬原分区中尚未迁入的行**，
     返回精确补拷行数；
  4. `ALTER TABLE ... DETACH PARTITION 原月分区`；
  5. 用 `Literal` 内联 UTC 边界依次 `ATTACH` 前段 `[月初,切点)`、后段 `[切点,下月初)`
     （PostgreSQL 的分区边界语法不接受扩展协议绑定参数，用 `%s` 会报
     `there is no parameter $1`——已在自测中定位并修复）；
  6. 写任务 `switched` 与补拷计数并提交。
- **原子可见性与恰好一条**：DETACH+两个 ATTACH+状态更新在同一事务，提交瞬间
  父表子分区集合整体替换；原月分区变为同名独立表（不再属于父表）。配合父表
  `(id, received_at)` 主键与互不重叠的边界，切换前后每条已提交心跳在父表中恰好一行。
- **失败安全**：切换事务中任意步骤失败（含故障注入的错误边界 ATTACH 约束校验）
  全部回滚——原分区仍挂接、继续读写；任务置 `switch_failed` 并保存原始错误，
  「重试切换」重新走补拷+挂接（补拷反连接天然幂等）。复制失败同理可幂等重试。
- **进程重启恢复**：应用启动时把残留的 `copying` 置 `copy_failed`、`switching`
  置 `switch_failed`（切换连接断开后 PG 已自动回滚事务，原分区必然还在），均可重试；
  启动还会等待初始化脚本建表完成（最多 90s），兼容 Compose 首启初始化竞态。

## 目录结构

```
docker-compose.yml          # db(postgres:16) + web(FastAPI) 一键编排
app/
  Dockerfile                # python:3.12-slim + 锁定依赖，psycopg[binary] 自带 libpq
  requirements.txt
  main.py                   # FastAPI 路由 / 生命周期 / 静态页托管
  db.py                     # psycopg 连接辅助（每请求/每线程独立连接，UTC）
  split.py                  # 任务状态机、批量复制、原子切换、核对、恢复
  static/                   # 零依赖原生 JS 中文工作台（index.html / app.js / styles.css）
db/init/01_schema.sql       # 父表+月分区+样例数据+split_job（容器首启自动执行，可重复执行）
scripts/
  selftest.py               # 83 项端到端断言（HTTP + 直连 PG 不变量）
  lock_check.py             # 父表 SRE 锁阻塞写入的可复现验证
  reset_local.sh / run_local.sh  # 免 Docker 本机自测辅助
```

## 本机不走 Docker 的开发/自测

需要一个 PostgreSQL 15/16（也可用 `docker compose up db` 只起数据库）。
本仓库的自测在无 Docker 守护进程的沙箱中，用免 root 解压的 PostgreSQL 15.18 与
16.16 完成（见 `REPORT.md` 的实测记录）。

**对正在运行的 Docker Compose 栈跑端到端自测**（compose 把 Web 映射到宿主 8000、
DB 映射到宿主 127.0.0.1:5432）：

```bash
# 注意：selftest 会真实拆分 heartbeat_202606；重复执行前先 docker compose down -v 再 up
BASE_URL=http://127.0.0.1:8000 \
DATABASE_URL=postgresql://hb:hbpass_demo@127.0.0.1:5432/heartbeat_demo \
  python3 scripts/selftest.py
DATABASE_URL=postgresql://hb:hbpass_demo@127.0.0.1:5432/heartbeat_demo \
  python3 scripts/lock_check.py
```

**完全本机、免 Docker 的自测方式**（`scripts/reset_local.sh` 默认连本机
127.0.0.1:54399 的免 root PostgreSQL，路径写死在脚本顶部，可按实际修改）：

```bash
# 1) 准备数据库并导入 db/init/01_schema.sql（或用 scripts/reset_local.sh，
#    该脚本默认连本机 127.0.0.1:54399 的免 root PG）
# 2) 安装依赖
python3 -m pip install --user fastapi==0.165.2 "uvicorn[standard]==0.55.0" "psycopg[binary]==3.3.9"
# 3) 启动后端
cd app
DATABASE_URL=postgresql://hbuser@127.0.0.1:54399/heartbeat_demo \
  python3 -m uvicorn main:app --host 127.0.0.1 --port 8000
# 4) 另开终端跑端到端自测
DATABASE_URL=postgresql://hbuser@127.0.0.1:54399/heartbeat_demo \
  python3 scripts/selftest.py
python3 scripts/lock_check.py
```
