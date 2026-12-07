"""月分区在线拆分的核心工作流。

状态机（split_job.status）：
    created -> copying -> copy_done -> switching -> switched
                 \\-> copy_failed        \\-> switch_failed（可重试切换）

正确性要点
----------
1. 复制阶段：两个“暂存普通表”与原月分区结构一致；批量按主键区间拷贝，
   ON CONFLICT DO NOTHING 保证复制线程重试也不产生重复。此阶段新写入仍由
   父表路由到原月分区，查询也只走父表，业务无感。
2. 切换阶段：单个数据库事务内完成
     LOCK TABLE 父表 IN SHARE ROW EXCLUSIVE MODE（阻塞新的 DML，不阻塞 SELECT）
     -> 反连接补拷原分区中尚未迁入的行（只补缺失）
     -> DETACH 原月分区
     -> ATTACH 前段 [月初, 切点)
     -> ATTACH 后段 [切点, 下月初)（切点当天 00:00 起归后段）
     -> 写任务状态并提交
   DDL 与补拷同事务：任何一步失败（含故障注入的 ATTACH 校验失败）整体回滚，
   原分区仍然挂在父表下继续读写，任务置 switch_failed，可再次重试。
3. 提交瞬间父表的子分区集合原子替换为两段，因此切换前后每条已提交心跳在
   父表中恰好一行（旧分区已脱钩为独立表，不再属于父表）。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timezone

import psycopg
from psycopg.sql import Identifier, Literal, SQL

import db

log = logging.getLogger("split")

PARENT_SCHEMA = os.environ.get("PARENT_SCHEMA", "public")
PARENT_TABLE = os.environ.get("PARENT_TABLE", "heartbeat")
BATCH_ROWS = int(os.environ.get("COPY_BATCH_ROWS", "2000"))
BATCH_SLEEP = float(os.environ.get("COPY_BATCH_SLEEP", "0.35"))

# 心跳表的业务列（id 显式拷贝，保证补拷可按 id 反连接）
HEARTBEAT_COLUMNS = [
    "id", "pile_id", "received_at", "status", "voltage_v", "current_a",
    "power_kw", "soc_pct", "signal_dbm", "payload", "created_at",
]

OPEN_STATUSES = ("created", "copying", "copy_done", "switching", "switch_failed")


class SplitError(Exception):
    """业务错误，携带建议的 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def qrel(schema: str, name: str) -> SQL:
    return SQL("{}.{}").format(Identifier(schema), Identifier(name))


def q(name: str) -> Identifier:
    return Identifier(name)


_TS_IN_BOUND = re.compile(
    r"'(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:[+-]\d{2}(?::?\d{2})?)?)'"
)


def _parse_ts_token(token: str) -> datetime:
    s = token.strip().replace(" ", "T")
    # 兼容 +00 / +0000 / +00:00 等偏移写法，统一成 fromisoformat 可解析的 +00:00
    m = re.match(r"^(.*[+-])(\d{2})$", s)
    if m:
        s = f"{m.group(1)}{m.group(2)}:00"
    else:
        m2 = re.match(r"^(.*[+-]\d{2})(\d{2})$", s)
        if m2 and ":" not in s[-5:]:
            s = f"{m2.group(1)}:{m2.group(2)}"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_bound_expr(bound_expr: str | None):
    """从 pg_get_expr(relpartbound) 的结果解析出 (from_utc, to_utc)。"""
    if not bound_expr:
        return None
    tokens = _TS_IN_BOUND.findall(bound_expr)
    if len(tokens) < 2:
        return None
    return _parse_ts_token(tokens[0]), _parse_ts_token(tokens[1])


def iso(dt) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(dt, date):
        return dt.isoformat()
    return str(dt)


def job_to_dict(row: dict) -> dict:
    d = dict(row)
    for key in (
        "month_start", "month_end", "cut_at", "created_at", "updated_at",
        "started_at", "copied_at", "switched_at",
    ):
        d[key] = iso(d.get(key))
    d["cut_date"] = iso(d.get("cut_date"))
    return d


def error_text(exc: BaseException) -> str:
    msg = str(exc).strip()
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag else None
    if primary and primary not in msg:
        msg = f"{primary}\n{msg}"
    return msg[:1800]


# ---------------------------------------------------------------------------
# 目录 / 总览查询
# ---------------------------------------------------------------------------

def parent_info(conn) -> dict:
    row = conn.execute(
        """
        SELECT c.relname AS name, n.nspname AS schema_name,
               pt.partstrat AS strategy, pg_get_partkeydef(c.oid) AS partkey
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_partitioned_table pt ON pt.partrelid = c.oid
        WHERE c.relname = %s AND n.nspname = %s
        """,
        (PARENT_TABLE, PARENT_SCHEMA),
    ).fetchone()
    if not row:
        raise SplitError(
            f"父表 {PARENT_SCHEMA}.{PARENT_TABLE} 不存在，请先初始化数据库（db/init/01_schema.sql）",
            503,
        )
    return dict(row)


def list_partitions(conn) -> list[dict]:
    """父表当前实际挂接的子分区（直接查系统目录，返回真实边界与精确行数）。"""
    rows = conn.execute(
        """
        SELECT c.relname AS name, n.nspname AS schema_name,
               pg_get_expr(c.relpartbound, c.oid) AS bound_expr
        FROM pg_inherits i
        JOIN pg_class p ON p.oid = i.inhparent
        JOIN pg_class c ON c.oid = i.inhrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE p.relname = %s AND n.nspname = %s
        ORDER BY c.relname
        """,
        (PARENT_TABLE, PARENT_SCHEMA),
    ).fetchall()
    result = []
    for r in rows:
        bounds = parse_bound_expr(r["bound_expr"])
        cnt = conn.execute(
            SQL("SELECT count(*) AS n FROM {}").format(qrel(r["schema_name"], r["name"]))
        ).fetchone()["n"]
        result.append({
            "name": r["name"],
            "schema": r["schema_name"],
            "bound_expr": r["bound_expr"],
            "from_utc": iso(bounds[0]) if bounds else None,
            "to_utc": iso(bounds[1]) if bounds else None,
            "rows": int(cnt),
        })
    return result


def table_exists(conn, schema: str, name: str) -> bool:
    return conn.execute(
        "SELECT to_regclass(%s) IS NOT NULL AS ok",
        (f"{schema}.{name}",),
    ).fetchone()["ok"]


def table_count(conn, schema: str, name: str) -> int:
    return int(conn.execute(
        SQL("SELECT count(*) AS n FROM {}").format(qrel(schema, name))
    ).fetchone()["n"])


def list_jobs(conn, limit: int = 30) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM split_job ORDER BY id DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return [job_to_dict(r) for r in rows]


def get_job(conn, job_id: int) -> dict:
    row = conn.execute("SELECT * FROM split_job WHERE id = %s", (job_id,)).fetchone()
    if not row:
        raise SplitError(f"拆分任务 #{job_id} 不存在", 404)
    return job_to_dict(row)


def get_job_raw(conn, job_id: int) -> dict:
    row = conn.execute("SELECT * FROM split_job WHERE id = %s", (job_id,)).fetchone()
    if not row:
        raise SplitError(f"拆分任务 #{job_id} 不存在", 404)
    return dict(row)


def overview(conn) -> dict:
    pinfo = parent_info(conn)
    parts = list_partitions(conn)
    jobs = list_jobs(conn, 50)

    # 用任务记录给分区打角色标签
    role_by_name: dict[str, dict] = {}
    staging = []
    orphans = []
    for j in jobs:
        if j["status"] == "switched":
            role_by_name[j["front_name"]] = {"role": "split_front", "job_id": j["id"], "cut_date": j["cut_date"]}
            role_by_name[j["back_name"]] = {"role": "split_back", "job_id": j["id"], "cut_date": j["cut_date"]}
            if table_exists(conn, PARENT_SCHEMA, j["old_partition"]):
                orphans.append({
                    "name": j["old_partition"],
                    "rows": table_count(conn, PARENT_SCHEMA, j["old_partition"]),
                    "job_id": j["id"],
                    "note": "切换时脱钩的原月分区（完整保留，可用于回滚/核对/归档）",
                })
        elif j["status"] in OPEN_STATUSES:
            for label, nm in (("front", j["front_name"]), ("back", j["back_name"])):
                if table_exists(conn, PARENT_SCHEMA, nm):
                    staging.append({
                        "name": nm,
                        "segment": label,
                        "rows": table_count(conn, PARENT_SCHEMA, nm),
                        "job_id": j["id"],
                        "status": j["status"],
                    })

    for p in parts:
        tag = role_by_name.get(p["name"])
        if tag:
            p.update(tag)
        elif re.fullmatch(r"heartbeat_\d{6}", p["name"]):
            p["role"] = "monthly"
        else:
            p["role"] = "other"

    piles = conn.execute(
        "SELECT id, pile_code, name, region FROM charging_pile ORDER BY id"
    ).fetchall()

    return {
        "server_time_utc": datetime.now(timezone.utc).isoformat(),
        "parent": pinfo,
        "partitions": parts,
        "staging_tables": staging,
        "detached_tables": orphans,
        "piles": [dict(p) for p in piles],
        "jobs": jobs[:20],
        "config": {
            "batch_rows": BATCH_ROWS,
            "batch_sleep_seconds": BATCH_SLEEP,
            "parent_schema": PARENT_SCHEMA,
            "parent_table": PARENT_TABLE,
        },
    }


# ---------------------------------------------------------------------------
# 任务创建
# ---------------------------------------------------------------------------

def create_job(conn, partition_name: str, cut_date_str: str) -> dict:
    try:
        cut_d = date.fromisoformat(cut_date_str)
    except (ValueError, TypeError):
        raise SplitError("切点日期格式应为 YYYY-MM-DD（UTC 日历日）")

    parts = list_partitions(conn)
    target = next((p for p in parts if p["name"] == partition_name), None)
    if target is None:
        raise SplitError(
            f"分区 {partition_name} 不是父表 {PARENT_TABLE} 当前挂接的子分区；"
            f"可选：{', '.join(p['name'] for p in parts) or '（无）'}",
            404,
        )
    if not target["from_utc"] or not target["to_utc"]:
        raise SplitError("无法解析目标分区的实际边界")
    ms = datetime.fromisoformat(target["from_utc"])
    me = datetime.fromisoformat(target["to_utc"])

    # 空区间分区在 PostgreSQL 中不允许（lower >= upper），所以切点必须让两段都非空：
    #   月初日期 < 切点日期 < 下月初日期
    if not (ms.date() < cut_d < me.date()):
        raise SplitError(
            f"切点 {cut_d.isoformat()} 必须落在 {ms.date().isoformat()} 与 "
            f"{me.date().isoformat()} 之间（不含两端）：月初当天会使前段为空，"
            f"下月初当天已属于下一分区。切点当天 00:00 UTC 归后段。"
        )
    cut_at = datetime(cut_d.year, cut_d.month, cut_d.day, tzinfo=timezone.utc)

    # 同一原分区已有未完结任务 -> 复用，避免重复拆分
    existing = conn.execute(
        """
        SELECT id FROM split_job
        WHERE old_partition = %s AND status = ANY(%s)
        ORDER BY id DESC LIMIT 1
        """,
        (partition_name, list(OPEN_STATUSES)),
    ).fetchone()
    if existing:
        return get_job(conn, existing["id"])

    cur = conn.execute(
        """
        INSERT INTO split_job
            (old_partition, month_start, month_end, cut_date, cut_at,
             front_name, back_name, status)
        VALUES (%s, %s, %s, %s, %s, '', '', 'created')
        RETURNING id
        """,
        (partition_name, ms, me, cut_d, cut_at),
    )
    job_id = cur.fetchone()["id"]
    front_name = f"heartbeat_split_{job_id}_front"
    back_name = f"heartbeat_split_{job_id}_back"
    conn.execute(
        "UPDATE split_job SET front_name = %s, back_name = %s WHERE id = %s",
        (front_name, back_name, job_id),
    )
    log.info("created split job #%s: %s cut=%s -> %s + %s",
             job_id, partition_name, cut_d.isoformat(), front_name, back_name)
    return get_job(conn, job_id)


# ---------------------------------------------------------------------------
# 复制阶段（后台线程）
# ---------------------------------------------------------------------------

_copy_threads: dict[int, threading.Thread] = {}
_copy_threads_lock = threading.Lock()


def start_copy(job_id: int) -> dict:
    with db.get_conn() as conn:
        job = get_job(conn, job_id)
    if job["status"] in ("copying",):
        return job
    if job["status"] in ("copy_done", "switched"):
        return job
    with _copy_threads_lock:
        t = _copy_threads.get(job_id)
        if t is None or not t.is_alive():
            t = threading.Thread(
                target=_copy_worker, args=(job_id,), daemon=True,
                name=f"copy-job-{job_id}",
            )
            _copy_threads[job_id] = t
            t.start()
    return job


def _ensure_staging(conn, job: dict) -> None:
    # 以父表为模板复制列定义/默认值/约束/索引；暂存表本身是普通表，不挂接
    for name in (job["front_name"], job["back_name"]):
        conn.execute(
            SQL("CREATE TABLE IF NOT EXISTS {dst} (LIKE {src} "
                "INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING INDEXES)")
            .format(dst=q(name), src=qrel(PARENT_SCHEMA, PARENT_TABLE))
        )


def _copy_one_batch(conn, job: dict, id_lo: int, id_hi: int) -> None:
    cols = SQL(", ").join(Identifier(c) for c in HEARTBEAT_COLUMNS)
    for dst, t_lo, t_hi in (
        (job["front_name"], job["month_start"], job["cut_at"]),
        (job["back_name"], job["cut_at"], job["month_end"]),
    ):
        sql = SQL(
            "INSERT INTO {dst} ({cols}) "
            "SELECT {cols} FROM {src} "
            "WHERE received_at >= %s AND received_at < %s "
            "  AND id BETWEEN %s AND %s "
            "ON CONFLICT DO NOTHING"
        ).format(dst=q(dst), cols=cols, src=q(job["old_partition"]))
        conn.execute(sql, (t_lo, t_hi, id_lo, id_hi))


def _refresh_copy_progress(conn, job_id: int, front_name: str, back_name: str) -> None:
    nf = table_count(conn, PARENT_SCHEMA, front_name)
    nb = table_count(conn, PARENT_SCHEMA, back_name)
    conn.execute(
        "UPDATE split_job SET copied_front = %s, copied_back = %s WHERE id = %s",
        (nf, nb, job_id),
    )


def _mark_copy_failed(job_id: int, exc: BaseException) -> None:
    try:
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE split_job SET status = 'copy_failed', copy_error = %s WHERE id = %s",
                (error_text(exc), job_id),
            )
    except Exception:
        log.exception("failed to mark copy failure for job %s", job_id)


def _copy_worker(job_id: int) -> None:
    try:
        with db.get_conn() as conn:
            job = get_job_raw(conn, job_id)
            if job["status"] in ("copy_done", "switched"):
                return
            _ensure_staging(conn, job)
            conn.execute(
                "UPDATE split_job SET status = 'copying', "
                "started_at = COALESCE(started_at, now()), copy_error = NULL WHERE id = %s",
                (job_id,),
            )
            src_stat = conn.execute(
                SQL("SELECT count(*) AS n, min(id) AS lo, max(id) AS hi "
                    "FROM {src} WHERE received_at >= %s AND received_at < %s")
                .format(src=q(job["old_partition"])),
                (job["month_start"], job["month_end"]),
            ).fetchone()
            conn.execute(
                "UPDATE split_job SET source_count = %s WHERE id = %s",
                (int(src_stat["n"]), job_id),
            )

        # 批量拷贝：每批独立事务提交，网页可实时看到进度；批间留一点点时间，
        # 让“复制中追加”的演示窗口稳定可见（可用 COPY_BATCH_SLEEP 调为 0）。
        conn = db.open_conn()
        try:
            lo, hi = src_stat["lo"], src_stat["hi"]
            if lo is not None:
                for id_lo in range(int(lo), int(hi) + 1, BATCH_ROWS):
                    id_hi = min(id_lo + BATCH_ROWS - 1, int(hi))
                    _copy_one_batch(conn, job, id_lo, id_hi)
                    conn.commit()
                    _refresh_copy_progress(
                        conn, job_id, job["front_name"], job["back_name"]
                    )
                    conn.commit()
                    if BATCH_SLEEP > 0:
                        time.sleep(BATCH_SLEEP)

            nf = table_count(conn, PARENT_SCHEMA, job["front_name"])
            nb = table_count(conn, PARENT_SCHEMA, job["back_name"])
            conn.execute(
                "UPDATE split_job SET status = 'copy_done', "
                "copied_front = %s, copied_back = %s, copied_at = now(), "
                "copy_error = NULL WHERE id = %s",
                (nf, nb, job_id),
            )
            conn.commit()
            log.info("copy job #%s done: front=%s back=%s", job_id, nf, nb)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception as exc:
        log.exception("copy worker job #%s failed", job_id)
        _mark_copy_failed(job_id, exc)


# ---------------------------------------------------------------------------
# 切换阶段（后台线程，单事务原子接管）
# ---------------------------------------------------------------------------

_switch_threads: dict[int, threading.Thread] = {}
_switch_threads_lock = threading.Lock()


def request_switch(job_id: int, fault_inject: bool) -> dict:
    """校验并把任务置为 switching（独立事务先落库，便于轮询），然后启动切换线程。"""
    with db.get_conn() as conn:
        job = get_job(conn, job_id)
        if job["status"] == "switched":
            return job
        if job["status"] not in ("copy_done", "switch_failed"):
            raise SplitError(
                f"任务当前状态为 {job['status']}，只有复制完成（copy_done）或"
                f"切换失败（switch_failed）的任务可以执行切换",
                409,
            )
        conn.execute(
            "UPDATE split_job SET status = 'switching', fault_inject = %s, "
            "switch_error = NULL WHERE id = %s",
            (bool(fault_inject), job_id),
        )
        job = get_job(conn, job_id)

    with _switch_threads_lock:
        t = _switch_threads.get(job_id)
        if t is None or not t.is_alive():
            t = threading.Thread(
                target=_switch_worker, args=(job_id, bool(fault_inject)),
                daemon=True, name=f"switch-job-{job_id}",
            )
            _switch_threads[job_id] = t
            t.start()
    return job


def _catchup_missing(conn, job: dict, dst_name: str, t_lo, t_hi) -> int:
    """只补拷原分区中尚未进入暂存段的行（按全局唯一 id 反连接）。"""
    cols = SQL(", ").join(Identifier(c) for c in HEARTBEAT_COLUMNS)
    src_cols = SQL(", ").join(SQL("o.") + Identifier(c) for c in HEARTBEAT_COLUMNS)
    sql = SQL(
        "INSERT INTO {dst} ({cols}) "
        "SELECT {src_cols} FROM {src} o "
        "WHERE o.received_at >= %s AND o.received_at < %s "
        "  AND NOT EXISTS (SELECT 1 FROM {dst} d WHERE d.id = o.id)"
    ).format(
        dst=q(dst_name),
        cols=cols,
        src_cols=src_cols,
        src=q(job["old_partition"]),
    )
    cur = conn.execute(sql, (t_lo, t_hi))
    return int(cur.rowcount or 0)


def _attach(conn, parent: str, part: str, lo, hi) -> None:
    # 注意：PostgreSQL 的分区边界 FOR VALUES FROM/TO 不接受扩展协议绑定参数
    # （用 %s 传参会报 "there is no parameter $1"），所以边界值用 Literal 内联。
    # 边界时间来自系统目录解析/任务行（UTC），切点已经过严格日期校验，无注入面；
    # Literal 会按 timestamptz 正确转义并带类型转换。
    conn.execute(
        SQL(
            "ALTER TABLE {parent} ATTACH PARTITION {part} "
            "FOR VALUES FROM ({lo}) TO ({hi})"
        ).format(
            parent=qrel(PARENT_SCHEMA, parent),
            part=q(part),
            lo=Literal(lo),
            hi=Literal(hi),
        )
    )


def _switch_worker(job_id: int, fault_inject: bool) -> None:
    conn = db.open_conn()
    try:
        conn.execute("SET lock_timeout = '20s'")
        conn.execute("SET statement_timeout = '180s'")
        # 同一任务的切换串行化（与任务行锁双保险）
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"heartbeat-split-job-{job_id}",),
        )
        job = get_job_raw(conn, job_id)
        conn.execute("SELECT id FROM split_job WHERE id = %s FOR UPDATE", (job_id,))
        if job["status"] == "switched":
            conn.commit()
            return

        # 关键锁：阻塞通过父表的 INSERT/UPDATE/DELETE（ROW EXCLUSIVE），
        # 但不阻塞普通 SELECT（ACCESS SHARE）。锁等待会等在途写事务结束。
        conn.execute(
            SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE")
            .format(qrel(PARENT_SCHEMA, PARENT_TABLE))
        )

        # 切换瞬间的增量补拷：只搬缺失行
        catch_front = _catchup_missing(
            conn, job, job["front_name"], job["month_start"], job["cut_at"]
        )
        catch_back = _catchup_missing(
            conn, job, job["back_name"], job["cut_at"], job["month_end"]
        )
        log.info("switch job #%s catch-up front=%s back=%s (fault=%s)",
                 job_id, catch_front, catch_back, fault_inject)

        # 原子接管：先脱钩原月分区
        conn.execute(
            SQL("ALTER TABLE {parent} DETACH PARTITION {old}")
            .format(parent=qrel(PARENT_SCHEMA, PARENT_TABLE), old=q(job["old_partition"]))
        )

        if fault_inject:
            # 故障注入：用“后段边界”挂前段暂存表，ATTACH 的约束校验必然失败，
            # 从而真实演示“挂接失败 -> 事务回滚 -> 原分区继续读写 -> 可重试”。
            _attach(conn, PARENT_TABLE, job["front_name"], job["cut_at"], job["month_end"])
            raise SplitError("故障注入已启用，但错误的 ATTACH 竟然成功了（不应发生）")

        # 两段同时接管（同一事务，提交时对所有会话原子可见）
        _attach(conn, PARENT_TABLE, job["front_name"], job["month_start"], job["cut_at"])
        _attach(conn, PARENT_TABLE, job["back_name"], job["cut_at"], job["month_end"])

        conn.execute(
            """
            UPDATE split_job
               SET status = 'switched',
                   catch_front = %s,
                   catch_back = %s,
                   fault_inject = %s,
                   switch_error = NULL,
                   switched_at = now()
             WHERE id = %s
            """,
            (catch_front, catch_back, bool(fault_inject), job_id),
        )
        conn.commit()
        log.info("switch job #%s switched OK", job_id)
    except Exception as exc:
        conn.rollback()
        log.exception("switch worker job #%s failed", job_id)
        try:
            with db.get_conn() as c2:
                c2.execute(
                    "UPDATE split_job SET status = 'switch_failed', switch_error = %s "
                    "WHERE id = %s",
                    (error_text(exc), job_id),
                )
        except Exception:
            log.exception("failed to mark switch failure for job %s", job_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 重启恢复
# ---------------------------------------------------------------------------

def recover_interrupted() -> None:
    """进程重启后，遗留的 copying/switching 任务不可能仍在后台运行；

    切换事务的连接已断开，PostgreSQL 会自动回滚，原分区必然仍在父表上。
    """
    try:
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE split_job SET status = 'copy_failed', "
                "copy_error = COALESCE(copy_error, '') || '[应用重启，复制线程中断，可重试复制]' "
                "WHERE status = 'copying'"
            )
            conn.execute(
                "UPDATE split_job SET status = 'switch_failed', "
                "switch_error = '[应用重启，切换事务已由 PostgreSQL 回滚，原分区仍在服务，可重试切换]' "
                "WHERE status = 'switching'"
            )
    except psycopg.errors.UndefinedTable:
        log.warning("split_job 尚不存在，等待初始化脚本创建")


def wait_for_schema(timeout_seconds: int = 90) -> None:
    """容器首启时 init 脚本可能还在跑，等待 split_job 与父表就绪。"""
    deadline = time.time() + timeout_seconds
    last_err = None
    while time.time() < deadline:
        try:
            with db.get_conn() as conn:
                conn.execute("SELECT 1 FROM split_job LIMIT 1")
                conn.execute(
                    "SELECT 1 FROM pg_partitioned_table pt "
                    "JOIN pg_class c ON c.oid = pt.partrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relname = %s AND n.nspname = %s",
                    (PARENT_TABLE, PARENT_SCHEMA),
                )
            return
        except psycopg.Error as exc:
            last_err = exc
            time.sleep(1)
    log.warning("等待数据库 schema 就绪超时: %s", last_err)


# ---------------------------------------------------------------------------
# 切换后一致性核对
# ---------------------------------------------------------------------------

def verify_job(conn, job_id: int) -> dict:
    job = get_job_raw(conn, job_id)
    jd = job_to_dict(job)
    result = {"job": jd, "checks": {}}

    parent_count = table_count(conn, PARENT_SCHEMA, PARENT_TABLE)
    parts = list_partitions(conn)
    partition_sum = sum(p["rows"] for p in parts)
    result["checks"]["parent_count"] = parent_count
    result["checks"]["partition_sum"] = partition_sum
    result["checks"]["parent_equals_partition_sum"] = parent_count == partition_sum

    result["checks"]["duplicate_ids_in_parent"] = int(conn.execute(
        "SELECT count(*) AS n FROM (SELECT id FROM heartbeat GROUP BY id HAVING count(*) > 1) t"
    ).fetchone()["n"])

    old_exists = table_exists(conn, PARENT_SCHEMA, job["old_partition"])
    result["checks"]["old_partition_attached_now"] = any(
        p["name"] == job["old_partition"] for p in parts
    )
    result["checks"]["old_table_exists_detached"] = old_exists
    if old_exists:
        result["checks"]["old_table_rows"] = table_count(
            conn, PARENT_SCHEMA, job["old_partition"]
        )

    if job["status"] == "switched":
        miss_f = conn.execute(
            SQL(
                "SELECT count(*) AS n FROM {old} o "
                "WHERE o.received_at >= %s AND o.received_at < %s "
                "  AND NOT EXISTS (SELECT 1 FROM {dst} d WHERE d.id = o.id)"
            ).format(old=q(job["old_partition"]), dst=q(job["front_name"])),
            (job["month_start"], job["cut_at"]),
        ).fetchone()["n"]
        miss_b = conn.execute(
            SQL(
                "SELECT count(*) AS n FROM {old} o "
                "WHERE o.received_at >= %s AND o.received_at < %s "
                "  AND NOT EXISTS (SELECT 1 FROM {dst} d WHERE d.id = o.id)"
            ).format(old=q(job["old_partition"]), dst=q(job["back_name"])),
            (job["cut_at"], job["month_end"]),
        ).fetchone()["n"]
        result["checks"]["missing_in_front"] = int(miss_f)
        result["checks"]["missing_in_back"] = int(miss_b)

        result["checks"]["front_bound_violations"] = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} "
                "WHERE received_at < %s OR received_at >= %s")
            .format(dst=q(job["front_name"])),
            (job["month_start"], job["cut_at"]),
        ).fetchone()["n"])
        result["checks"]["back_bound_violations"] = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} "
                "WHERE received_at < %s OR received_at >= %s")
            .format(dst=q(job["back_name"])),
            (job["cut_at"], job["month_end"]),
        ).fetchone()["n"])
        result["checks"]["cut_exact_rows_in_back"] = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} WHERE received_at = %s")
            .format(dst=q(job["back_name"])),
            (job["cut_at"],),
        ).fetchone()["n"])
        result["checks"]["cut_exact_rows_in_front"] = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} WHERE received_at = %s")
            .format(dst=q(job["front_name"])),
            (job["cut_at"],),
        ).fetchone()["n"])

        # 最终两段行数（与任务计数对照）
        result["checks"]["front_rows_now"] = table_count(
            conn, PARENT_SCHEMA, job["front_name"])
        result["checks"]["back_rows_now"] = table_count(
            conn, PARENT_SCHEMA, job["back_name"])

    result["ok"] = _verify_ok(job, result["checks"])
    return result


def _verify_ok(job: dict, chk: dict) -> bool:
    if chk.get("duplicate_ids_in_parent", 1) != 0:
        return False
    if not chk.get("parent_equals_partition_sum", False):
        return False
    if job["status"] != "switched":
        return True
    return (
        chk.get("missing_in_front", 1) == 0
        and chk.get("missing_in_back", 1) == 0
        and chk.get("front_bound_violations", 1) == 0
        and chk.get("back_bound_violations", 1) == 0
        and chk.get("cut_exact_rows_in_front", 1) == 0
        and chk.get("cut_exact_rows_in_back", 0) > 0
        and chk.get("old_partition_attached_now", True) is False
    )
