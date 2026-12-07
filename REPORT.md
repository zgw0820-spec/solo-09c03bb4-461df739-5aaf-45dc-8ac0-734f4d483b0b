# 完工报告：充电桩心跳月分区在线拆分工作台

## 一、需求对照（做成的功能）

| 需求 | 实现 | 验证 |
|---|---|---|
| FastAPI 网页，库管选一个月内的 UTC 日期执行拆分 | 中文单页工作台；分区下拉来自系统目录；`<input type=date>` 的 min/max 按所选分区**真实边界**约束；后端再次校验（月初/下月初会产生空段，PG 拒绝） | 83 项自测中 4 项非法切点用例通过；jsdom 冒烟 23 项通过 |
| PostgreSQL 样例库 | `db/init/01_schema.sql`：12 个充电桩、父表 `heartbeat`（RANGE 按 `received_at`）、2026-05/06/07 月分区 + 当月分区，2026-06 共 17,286 行（含切点整点/前一秒探针）；`docker compose` 首启自动执行 | PG15.18 与 PG16.16 均成功导入（20,454 行） |
| 切点当天归后段 | 边界 `前段 [月初, cut 00:00Z)`、`后段 [cut 00:00Z, 下月初)`；`Literal` 内联 timestamptz 边界 | 自测断言：切点整 `00:00` 的 5 行全部在后段、前段 0 行；`2026-06-14 23:59:59` 的 2 行在前段 |
| 复制期间仍可经父表追加/查询 | 复制只写两张独立暂存表（分批+提交+进度）；父表分区集合不变，追加/查询接口始终走父表并 `RETURNING tableoid` 实际分区 | 复制窗口内追加 6 行全部路由 `heartbeat_202606`，父表时间窗查询全部可见 |
| 切换时写入可等待，只补拷未迁入行 | 切换事务先 `LOCK TABLE heartbeat IN SHARE ROW EXCLUSIVE MODE`（阻塞 DML、不阻塞 SELECT）；`NOT EXISTS` 反连接按全局 id 补拷，返回精确行数 | `scripts/lock_check.py` 实测持锁时并发写入 2s 超时（55P03）、放锁后成功；一次剧本精确补拷 前 3 / 后 4（含失败期间追加的 1 行） |
| 两段同时接管，切换前后每条已提交心跳在父表恰好一条 | 单事务内 DETACH 原分区 + ATTACH 两段 + 状态提交，原子可见；父表主键 `(id, received_at)` + 不重叠边界 | `/api/jobs/{id}/verify` 与直连 SQL：父表无重复 id、missing=0、越界=0、父表行数=各分区合计；83 项全过 |
| 挂接失败仍用原分区读写、可重试 | 切换 DDL 与补拷同事务，失败整体回滚；任务 `switch_failed` 存原始错误；重试重新补拷+挂接（幂等）。UI 提供「故障注入」开关，用错误边界让真实 `ATTACH` 约束校验失败 | 故障尝试后任务 `switch_failed`、错误为真实分区约束校验；原 06 分区仍挂接，失败后追加仍落 `heartbeat_202606`；重试后 `switched` |
| 网页显示实际分区边界与切换补拷行数 | 右栏分区表直接查 `pg_inherits + pg_get_expr(relpartbound)`，解析 UTC 起止并精确 count，行 title 保留边界原文；任务卡显示初次拷贝 F/B 与切换补拷 F/B；核对面板 16 项 | jsdom 冒烟断言边界/计数/成功文案；API 自测断言边界字符串 |
| Docker Compose 启动 | `docker-compose.yml`（postgres:16 健康检查 + web 构建，依赖健康后启动，初始化脚本只读挂载，命名卷）；`app/Dockerfile`（python:3.12-slim，锁定依赖，psycopg[binary] 自带 libpq） | YAML 解析通过；锁定依赖在 PyPI 存在且 psycopg-binary 有 cp312 manylinux/musllinux wheel；**本沙箱无 Docker 守护进程，未能实际 `docker compose up`（见第四节）** |
| 网页可演示复制中追加、挂接失败后重试 | 「复制中追加」两个快捷按钮、故障注入复选框、失败红色面板 + 「重试切换」按钮、一致性核对按钮、1.5s 轮询 | jsdom 加载真实页面与 `app.js`，用 DOM 点击完整跑通该剧本：23/23 通过、0 个脚本错误 |
| 完工核对与自测 | `scripts/selftest.py`（83 项 HTTP+直连 DB 断言）、`lock_check.py`、重启恢复验证、jsdom UI 冒烟；过程中修复 3 个真实 bug（见第三节） | 见第二节实测记录 |

## 二、实测结果（本环境真实执行）

环境：Debian 12 (bookworm)，x86_64，无 root、无 Docker CLI/守护进程、
禁止用户命名空间（`unshare -Ur` 被拒）。为完成真实验证，免 root 解压了
Debian 源 PostgreSQL 15.18 与 PGDG PostgreSQL 16.16 的 deb 包到 `/tmp`，
Python 3.11 + 锁定版本依赖（fastapi 0.165.2 / uvicorn 0.55.0 / psycopg 3.3.9）
原生运行同一套 `app/` 代码。

1. **端到端自测（PG15.18，最终代码）**：`python3 scripts/selftest.py`
   → `== 结果：83 通过 / 0 失败 ==`，退出码 0（日志 `/tmp/selftest-final.log`）。
   覆盖：健康/静态页/总览与真实边界、4 类非法切点、建任务、复制中 6 条追加与父表查询、
   初次拷贝 8066+9220=17286 且 F+B=source_count、故障注入真实 ATTACH 失败回滚、
   失败后原分区可写、重试切换成功且补拷恰为 **前 3 / 后 4**、verify 全部不变量、
   切换后边界/角色/脱钩表、切换后追加直连新段、直连 PG 的逐行路由与计数断言。
2. **同一套自测在 Compose 目标大版本 PostgreSQL 16.16 上**（独立实例 :54398 +
   第二个 uvicorn :8001）：`BASE_URL=...:8001 DATABASE_URL=...:54398 python3 scripts/selftest.py`
   → `== 结果：83 通过 / 0 失败 ==`。初始化脚本在 PG16 一次导入成功。
3. **网页 DOM 冒烟（jsdom 24 加载真实 `index.html`/`app.js`，注入 fetch 桩）**：
   真实点击「创建并复制」→ 复制中点击两个快捷追加 → 勾选故障注入执行切换 →
   看到失败面板与重试按钮 → 点「重试切换」→ 成功（补拷 3/3）→ 运行一致性核对
   显示全部通过 → 表单追加成功落位后段：
   `UI SMOKE: 23 通过 / 0 失败; jsdom errors=0`（日志 `/tmp/ui-smoke3.log`）。
4. **锁等待验证**：`python3 scripts/lock_check.py` → 持 SRE 锁期间并发写入
   `canceling statement due to lock timeout`（55P03）被阻塞；放锁后写入成功并经
   父表路由（`heartbeat_202612`）：`LOCK CHECK: 全部通过`。
5. **重启恢复**：手工把任务置为 `switching`/`copying` 后重启 uvicorn，启动恢复
   分别将其置为 `switch_failed`（“切换事务已由 PostgreSQL 回滚，原分区仍在服务，可重试”）
   与 `copy_failed`（“复制线程中断，可重试复制”），与设计一致。
6. **SQL 初始化**：`db/init/01_schema.sql` 在 PG15/PG16 各干净导入一次，
   结果 `piles=12, heartbeats=20454`；重复执行路径使用 `IF NOT EXISTS` 与
   `NOT EXISTS` 守卫（开发中多次重跑/重置验证）。

## 三、自测中发现并修复的问题（均已回归通过）

1. 初始化 SQL 中 `INTERVAL 'minute'` 缺数量导致语法错误 → 改为
   `(((p.id % 15) * 2) * INTERVAL '1 minute')`。
2. 边界解析正则不认识 PG `pg_get_expr` 输出的两位偏移 `+00`（只认 `+00:00`），
   导致 API 返回 `from_utc=null`、建任务误报“无法解析边界” → 重写时间戳 token
   解析，兼容 `+00 / +0000 / +00:00`。
3. 补拷 SQL 的 SELECT 列被拼成 `o.o."id"`（别名前缀重复）→ 修正列构造。
4. **关键 PG 行为**：`ATTACH PARTITION ... FOR VALUES FROM (%s) TO (%s)`
   用扩展协议绑定参数会报 `there is no parameter $1`（分区边界常量不接受绑定参数；
   对照实验确认纯字符串参数同样失败、`Literal` 内联则通过）→ 改为
   `psycopg.sql.Literal` 内联 UTC 边界。修复后故障注入才能真正到达 ATTACH 校验，
   完整演示了“真实挂接失败→回滚→重试成功”。

## 四、未完成项 / 限制（如实说明）

- **未能在本沙箱实际执行 `docker compose up --build`**：环境中没有 `docker`/
  `docker compose` 二进制、没有 Docker 守护进程，当前用户非 root 且无法使用用户
  命名空间，无法安装/运行容器引擎。Compose 与 Dockerfile 已做静态校验
  （YAML 可解析、服务/构建/卷/健康检查/挂载路径正确、锁定依赖在 PyPI 存在且
  cp312 wheel 齐备），并在**相同的 PostgreSQL 16.16 大版本**与**相同的 Python
  依赖版本**上原生跑通全部 83 项断言与 UI 冒烟；但镜像构建本身（`pip install`
  层、镜像内启动）需在有 Docker 的环境由 `docker compose up --build` 做最终确认。
- 未使用真实浏览器做截图/视觉回归；UI 交互由 jsdom DOM 级冒烟覆盖（23 项、
  0 错误），CSS 布局与移动端响应式未在真实浏览器中目检。
- 切换成功后，原月分区表 `heartbeat_202606` 被**完整保留为脱钩表**（有意为之，
  用于回滚/核对/审计，会占用与月分区相同的空间）；“把前段单独归档为文件”
  （如 `pg_dump`/导出后 `DETACH` 前段）只完成了“拆成可独立挂接的分区”这一前提，
  网页尚未提供归档导出按钮与自动清理脱钩原表的功能。
- 定位为库管演示/小批量工具：FastAPI 单 worker、后台线程 + 数据库任务表协调；
  网页与 API 无鉴权、Compose 中数据库口令为演示口令；未做压测与大数量级
  （样例 2 万行、批停顿 0.35s 是为了让复制窗口可见）。生产化需加连接池/任务队列、
  鉴权、归档调度与监控。
- 自测脚本 `scripts/selftest.py` 会对 `heartbeat_202606` 执行真实拆分，重复运行前
  需重置库（本机 `scripts/reset_local.sh`；Compose 用 `docker compose down -v`）。

## 五、交付物

- `docker-compose.yml`、`app/Dockerfile`、`app/requirements.txt`、`app/.dockerignore`
- `app/main.py`（FastAPI）、`app/db.py`、`app/split.py`（拆分状态机与正确性核心）
- `app/static/index.html`、`app/static/app.js`、`app/static/styles.css`（中文工作台）
- `db/init/01_schema.sql`（样例库与任务表）
- `scripts/selftest.py`、`scripts/lock_check.py`、`scripts/reset_local.sh`、`scripts/run_local.sh`
- `README.md`（运行与演示手册）、本报告 `REPORT.md`
