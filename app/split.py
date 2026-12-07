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
# 切换后一致性核对（单快照、只读、不阻塞切换）
# ---------------------------------------------------------------------------

# 核对自身的等待上限：只拿 AccessShare，绝不持有会阻塞切换的锁；
# 一旦碰上 DETACH/ATTACH 的 AccessExclusive 或锁竞争，快速放弃并提示重查，
# 而不是把切换堵到 lock_timeout。
VERIFY_LOCK_TIMEOUT = os.environ.get("VERIFY_LOCK_TIMEOUT", "3s")
VERIFY_STATEMENT_TIMEOUT = os.environ.get("VERIFY_STATEMENT_TIMEOUT", "20s")

# 结论四态：
#   pass            原表已脱钩、两段均已挂接且全部检查通过
#   not_taken_over  尚未接管（原表仍挂接、两段未挂接；切换完成后再核对）
#   retry           核对时点碰上切换/锁竞争/快照失效，快照内结果不可用，请重查
#   diff            已接管但存在实际差异（缺行/越界/计数不符/挂接关系错误等）
OUTCOME_PASS = "pass"
OUTCOME_NOT_TAKEN_OVER = "not_taken_over"
OUTCOME_RETRY = "retry"
OUTCOME_DIFF = "diff"

# 这些异常都意味着“本次快照不可用”，而不是数据有差异 -> 统一提示重查
_RETRY_SQLSTATES = {
    "55P03",  # lock_not_available
    "57014",  # query_canceled（含 statement_timeout）
    "40001",  # serialization_failure
    "40P01",  # deadlock_detected
}


def _check(checks: dict, key: str, label: str, status: str,
           value=None, detail=None, samples=None) -> None:
    item = {"label": label, "status": status}
    if value is not None:
        item["value"] = value
    if detail:
        item["detail"] = detail
    if samples is not None:
        item["samples"] = samples
    checks[key] = item


def _attached_partitions_snapshot(conn) -> list[dict]:
    """同一事务/同一快照内读取父表当前实际挂接关系（系统目录）并精确计数。"""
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
    parts = []
    for r in rows:
        bounds = parse_bound_expr(r["bound_expr"])
        cnt = conn.execute(
            SQL("SELECT count(*) AS n FROM {}").format(qrel(r["schema_name"], r["name"]))
        ).fetchone()["n"]
        parts.append({
            "name": r["name"],
            "schema": r["schema_name"],
            "bound_expr": r["bound_expr"],
            "from_utc": bounds[0] if bounds else None,
            "to_utc": bounds[1] if bounds else None,
            "rows": int(cnt),
        })
    return parts


def _missing_samples(conn, old_name: str, dst_name: str, t_lo, t_hi, limit: int = 5):
    """返回 (缺行数, 样本列表)；全部在调用方的同一快照事务内执行。"""
    total = conn.execute(
        SQL(
            "SELECT count(*) AS n FROM {old} o "
            "WHERE o.received_at >= %s AND o.received_at < %s "
            "  AND NOT EXISTS (SELECT 1 FROM {dst} d WHERE d.id = o.id)"
        ).format(old=q(old_name), dst=q(dst_name)),
        (t_lo, t_hi),
    ).fetchone()["n"]
    samples = []
    if int(total) > 0:
        sample_rows = conn.execute(
            SQL(
                "SELECT o.id AS id, o.received_at AS received_at FROM {old} o "
                "WHERE o.received_at >= %s AND o.received_at < %s "
                "  AND NOT EXISTS (SELECT 1 FROM {dst} d WHERE d.id = o.id) "
                "ORDER BY o.id LIMIT %s"
            ).format(old=q(old_name), dst=q(dst_name)),
            (t_lo, t_hi, limit),
        ).fetchall()
        samples = [{"id": int(r["id"]), "received_at": iso(r["received_at"])}
                   for r in sample_rows]
    return int(total), samples


def _extra_rows_samples(conn, seg_name: str, t_lo, t_hi, limit: int = 5):
    """段表中存在、但父表按 id 找不到的行（反向完整性），返回 (数量, 样本)。

    与 _missing_samples 的 old->segment 方向互补：若某行从段表与脱钩原表中
    同时丢失，old->segment 看不出差异，但 segment 行数会少于父表，此检查兜底。
    """
    total = conn.execute(
        SQL(
            "SELECT count(*) AS n FROM {seg} s "
            "WHERE s.received_at >= %s AND s.received_at < %s "
            "  AND NOT EXISTS (SELECT 1 FROM {par} h WHERE h.id = s.id)"
        ).format(seg=q(seg_name), par=qrel(PARENT_SCHEMA, PARENT_TABLE)),
        (t_lo, t_hi),
    ).fetchone()["n"]
    samples = []
    if int(total) > 0:
        sample_rows = conn.execute(
            SQL(
                "SELECT s.id AS id, s.received_at AS received_at FROM {seg} s "
                "WHERE s.received_at >= %s AND s.received_at < %s "
                "  AND NOT EXISTS (SELECT 1 FROM {par} h WHERE h.id = s.id) "
                "ORDER BY s.id LIMIT %s"
            ).format(seg=q(seg_name), par=qrel(PARENT_SCHEMA, PARENT_TABLE)),
            (t_lo, t_hi, limit),
        ).fetchall()
        samples = [{"id": int(r["id"]), "received_at": iso(r["received_at"])}
                   for r in sample_rows]
    return int(total), samples


def _verify_in_snapshot(conn, job_id: int) -> dict:
    # 必须在事务的第一条查询语句前设定隔离级别；前面只允许 SET GUC。
    conn.execute(SQL("SET lock_timeout = {}").format(Literal(VERIFY_LOCK_TIMEOUT)))
    conn.execute(SQL("SET statement_timeout = {}").format(Literal(VERIFY_STATEMENT_TIMEOUT)))
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

    snap = conn.execute(
        "SELECT pg_current_xact_id() AS xid, now() AS taken_at, "
        "current_setting('transaction_isolation') AS isolation_level, "
        "current_setting('lock_timeout') AS lock_timeout, "
        "current_setting('statement_timeout') AS statement_timeout"
    ).fetchone()

    job = get_job_raw(conn, job_id)
    jd = job_to_dict(job)
    checks: dict[str, dict] = {}
    status = job["status"]
    switched = status == "switched"

    # --- 挂接关系：全部取自本快照的系统目录 ---
    attached = _attached_partitions_snapshot(conn)
    attached_names = {p["name"] for p in attached}
    old_attached = job["old_partition"] in attached_names
    front_attached = job["front_name"] in attached_names
    back_attached = job["back_name"] in attached_names
    old_exists = table_exists(conn, PARENT_SCHEMA, job["old_partition"])
    front_exists = table_exists(conn, PARENT_SCHEMA, job["front_name"])
    back_exists = table_exists(conn, PARENT_SCHEMA, job["back_name"])

    # --- 精确计数：父表与各子分区 count 均在同一 RR 快照内，追加不会造成跨快照不符 ---
    parent_count = table_count(conn, PARENT_SCHEMA, PARENT_TABLE)
    partition_sum = sum(p["rows"] for p in attached)
    count_consistent = parent_count == partition_sum

    dup_rows = conn.execute(
        "SELECT id, count(*) AS n FROM heartbeat GROUP BY id HAVING count(*) > 1 "
        "ORDER BY id LIMIT 5"
    ).fetchall()
    duplicate_total = int(conn.execute(
        "SELECT count(*) AS n FROM "
        "(SELECT 1 FROM heartbeat GROUP BY id HAVING count(*) > 1) t"
    ).fetchone()["n"])
    dup_samples = [{"id": int(r["id"]), "occurrences": int(r["n"])} for r in dup_rows]

    _check(checks, "job_status", "任务状态（split_job.status，同一快照）", "info",
           value=status, detail=jd.get("updated_at"))
    _check(checks, "parent_count", "父表 heartbeat 总行数（快照内精确计数）", "info",
           value=parent_count)
    _check(checks, "partition_sum",
           "父表当前各子分区行数合计（系统目录挂接关系，同一快照）", "info",
           value=partition_sum)
    _check(checks, "parent_equals_partition_sum",
           "父表行数 = 已挂接分区合计（快照内比对，不受并发追加影响）",
           "pass" if count_consistent else "fail",
           value=count_consistent,
           detail=None if count_consistent else
           f"父表 {parent_count} 行 vs 分区合计 {partition_sum} 行（同一快照内不应出现）")
    _check(checks, "duplicate_ids_in_parent", "父表重复 id（应为 0）",
           "pass" if duplicate_total == 0 else "fail",
           value=duplicate_total, samples=dup_samples)

    # 原表挂接状态：切换前“仍挂接”是预期，切换后必须已脱钩
    if switched:
        _check(checks, "old_partition_attached",
               "原月分区已从父表脱钩（系统目录中不再挂接）",
               "pass" if not old_attached else "fail",
               value=old_attached)
        _check(checks, "old_table_exists",
               "脱钩后的原月分区表仍完整保留（用于回滚/归档核对）",
               "pass" if old_exists else "fail",
               value=old_exists,
               detail=None if old_exists else "原表不存在，无法逐行核对缺行")
    else:
        _check(checks, "old_partition_attached",
               "原月分区此刻仍挂接在父表（尚未切换，属预期状态）",
               "info", value=old_attached)
        _check(checks, "old_table_exists", "原月分区表存在", "info", value=old_exists)
    if old_exists:
        _check(checks, "old_table_rows", "原表行数（快照内精确计数）", "info",
               value=table_count(conn, PARENT_SCHEMA, job["old_partition"]))

    # 两段挂接与边界（边界直接读系统目录表达式，与任务记录比对）
    def _bound_check(key, label, seg_name, seg_attached, expect_lo, expect_hi):
        if not seg_attached:
            _check(checks, key, label,
                   "info" if not switched else "fail",
                   value=False, detail="未挂接" + ("（尚未切换，属预期）" if not switched else ""))
            return
        part = next((p for p in attached if p["name"] == seg_name), None)
        ok_bounds = (
            part is not None and part["from_utc"] == expect_lo
            and part["to_utc"] == expect_hi
        )
        _check(checks, key, label,
               "pass" if ok_bounds else "fail",
               value=True,
               detail=(part["bound_expr"] if part else None)
                      if ok_bounds else
                      f"实际边界 [{iso(part['from_utc']) if part else None}, "
                      f"{iso(part['to_utc']) if part else None})，"
                      f"应为 [{iso(expect_lo)}, {iso(expect_hi)})")

    _check(checks, "front_attached",
           f"前段 {job['front_name']} 已挂接父表",
           ("pass" if front_attached else "fail") if switched
           else ("info" if not front_attached else "fail"),
           value=front_attached,
           detail=None if (switched == front_attached) else
           ("未挂接（尚未切换，属预期）" if not switched else "切换已完成但前段未挂接"))
    _check(checks, "back_attached",
           f"后段 {job['back_name']} 已挂接父表",
           ("pass" if back_attached else "fail") if switched
           else ("info" if not back_attached else "fail"),
           value=back_attached,
           detail=None if (switched == back_attached) else
           ("未挂接（尚未切换，属预期）" if not switched else "切换已完成但后段未挂接"))
    _bound_check("front_bounds_correct",
                 "前段挂接边界 = [月初, 切点)（系统目录表达式）",
                 job["front_name"], front_attached,
                 job["month_start"], job["cut_at"])
    _bound_check("back_bounds_correct",
                 "后段挂接边界 = [切点, 下月初)（系统目录表达式）",
                 job["back_name"], back_attached,
                 job["cut_at"], job["month_end"])

    # --- 缺行 / 越界 / 切点探针：原表与段表都存在时才可逐行核对 ---
    can_row_check = old_exists and front_exists and back_exists
    if can_row_check:
        miss_f, samp_f = _missing_samples(
            conn, job["old_partition"], job["front_name"],
            job["month_start"], job["cut_at"])
        miss_b, samp_b = _missing_samples(
            conn, job["old_partition"], job["back_name"],
            job["cut_at"], job["month_end"])
        # 切换前暂存表可能还在复制，缺行是进行中的正常现象 -> info；切换后必须为 0
        row_status = "pass" if switched else "info"
        _check(checks, "missing_in_front",
               "原表前段区间中未迁入前段的行（切换后应为 0）",
               row_status if (not switched or miss_f == 0) else "fail",
               value=miss_f, samples=samp_f,
               detail=None if switched or miss_f == 0 else "复制/补拷进行中，暂存表尚未补齐属预期")
        _check(checks, "missing_in_back",
               "原表后段区间中未迁入后段的行（切换后应为 0）",
               row_status if (not switched or miss_b == 0) else "fail",
               value=miss_b, samples=samp_b,
               detail=None if switched or miss_b == 0 else "复制/补拷进行中，暂存表尚未补齐属预期")

        viol_f = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} "
                "WHERE received_at < %s OR received_at >= %s")
            .format(dst=q(job["front_name"])),
            (job["month_start"], job["cut_at"]),
        ).fetchone()["n"])
        viol_b = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} "
                "WHERE received_at < %s OR received_at >= %s")
            .format(dst=q(job["back_name"])),
            (job["cut_at"], job["month_end"]),
        ).fetchone()["n"])
        _check(checks, "front_bound_violations", "前段越界行（应为 0）",
               row_status if (not switched or viol_f == 0) else "fail", value=viol_f)
        _check(checks, "back_bound_violations", "后段越界行（应为 0）",
               row_status if (not switched or viol_b == 0) else "fail", value=viol_b)

        # 反向核对：段表里的每一行都必须能在父表中按 id 找到（捕获“段表与脱钩原表
        # 同时丢行”这类单看 old->segment 反连接发现不了的真实差异）
        orphan_f, orphan_f_samp = _extra_rows_samples(
            conn, job["front_name"], job["month_start"], job["cut_at"])
        orphan_b, orphan_b_samp = _extra_rows_samples(
            conn, job["back_name"], job["cut_at"], job["month_end"])
        _check(checks, "front_rows_missing_in_parent",
               "前段有而父表缺失的行（应为 0，双向完整性）",
               row_status if (not switched or orphan_f == 0) else "fail",
               value=orphan_f, samples=orphan_f_samp)
        _check(checks, "back_rows_missing_in_parent",
               "后段有而父表缺失的行（应为 0，双向完整性）",
               row_status if (not switched or orphan_b == 0) else "fail",
               value=orphan_b, samples=orphan_b_samp)

        cut_back = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} WHERE received_at = %s")
            .format(dst=q(job["back_name"])),
            (job["cut_at"],),
        ).fetchone()["n"])
        cut_front = int(conn.execute(
            SQL("SELECT count(*) AS n FROM {dst} WHERE received_at = %s")
            .format(dst=q(job["front_name"])),
            (job["cut_at"],),
        ).fetchone()["n"])
        # 切点整点心跳数允许为零：始终是 info，绝不作为失败项
        _check(checks, "cut_exact_rows_in_back",
               "恰好落在切点 00:00Z 且归后段的行数（允许为 0）", "info",
               value=cut_back,
               detail="切点整点可以没有心跳，不影响通过结论" if cut_back == 0 else None)
        _check(checks, "cut_exact_rows_in_front",
               "恰好落在切点 00:00Z 却误入前段的行数（应为 0）",
               row_status if (not switched or cut_front == 0) else "fail",
               value=cut_front)

        _check(checks, "front_rows_now", "前段当前行数（快照内精确计数）", "info",
               value=table_count(conn, PARENT_SCHEMA, job["front_name"]))
        _check(checks, "back_rows_now", "后段当前行数（快照内精确计数，含切换后新增）", "info",
               value=table_count(conn, PARENT_SCHEMA, job["back_name"]))
        # 说明：不能拿段表行数与脱钩原表同区间直接比对——切换后经父表的新增心跳
        # 只进段表、不进已脱钩的原表，段行数天然可能大于原表。完整性由
        # parent_equals_partition_sum（总量）+ *_rows_missing_in_parent（逐行）+
        # missing_in_*（原表每一行都在段中）三方在同一快照内共同保证。
    else:
        _check(checks, "row_checks_skipped",
               "逐行缺行/越界核对已跳过（原表或段表不存在）", "info",
               value={"old_exists": old_exists,
                      "front_exists": front_exists, "back_exists": back_exists})

    # --- 汇总结论 ---
    hard_fail_keys = ["parent_equals_partition_sum", "duplicate_ids_in_parent"]
    if switched:
        hard_fail_keys += [
            "old_partition_attached", "old_table_exists",
            "front_attached", "back_attached",
            "front_bounds_correct", "back_bounds_correct",
        ]
        if can_row_check:
            hard_fail_keys += [
                "missing_in_front", "missing_in_back",
                "front_bound_violations", "back_bound_violations",
                "front_rows_missing_in_parent", "back_rows_missing_in_parent",
                "cut_exact_rows_in_front",
            ]
    else:
        # 未接管时，挂接关系若呈现“已切换”的局部状态也算异常（正常不会读到，DETACH/ATTACH 同事务）
        if old_attached is False or front_attached or back_attached:
            hard_fail_keys += ["old_partition_attached", "front_attached", "back_attached"]

    failed = [k for k in hard_fail_keys if checks.get(k, {}).get("status") == "fail"]
    if switched and not failed:
        outcome = OUTCOME_PASS
        summary = ("核对通过：原月分区已脱钩保留，前/后两段均已按正确边界挂接；"
                   "同一快照内父表行数与分区合计一致、无重复 id、无缺行与越界。")
    elif not switched and not failed:
        outcome = OUTCOME_NOT_TAKEN_OVER
        summary = ("尚未接管：原月分区仍挂接父表、前/后两段尚未挂接，"
                   "当前父表计数与挂接关系自洽；请在切换完成后重新核对。")
    else:
        outcome = OUTCOME_DIFF
        summary = "发现实际差异，失败项：" + "、".join(
            checks[k]["label"] for k in failed)

    return {
        "outcome": outcome,
        "ok": outcome == OUTCOME_PASS,
        "summary": summary,
        "failed_checks": failed,
        "snapshot": {
            "xid": str(snap["xid"]),
            "taken_at": iso(snap["taken_at"]),
            "isolation_level": snap["isolation_level"],
            "lock_timeout": snap["lock_timeout"],
            "statement_timeout": snap["statement_timeout"],
        },
        "job": jd,
        "checks": checks,
    }


def verify_job(job_id: int) -> dict:
    """对外核对入口：独立短连接 + RR 只读快照；锁竞争时返回 retry 结论而非报错。"""
    conn = db.open_conn()
    try:
        try:
            return _verify_in_snapshot(conn, job_id)
        except psycopg.Error as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate in _RETRY_SQLSTATES or isinstance(
                exc, (psycopg.errors.LockNotAvailable,
                      psycopg.errors.QueryCanceled,
                      psycopg.errors.SerializationFailure,
                      psycopg.errors.DeadlockDetected)
            ):
                conn.rollback()
                log.warning("verify job %s snapshot unavailable (%s): %s",
                            job_id, sqlstate, error_text(exc))
                # 用一条新的短事务把任务状态带回，供页面判断“切换中重查”
                job_brief = None
                try:
                    job_brief = get_job(conn, job_id)
                    conn.commit()
                except Exception:  # noqa: BLE001
                    conn.rollback()
                return {
                    "outcome": OUTCOME_RETRY,
                    "ok": False,
                    "summary": ("核对时点碰上切换或锁竞争，本次快照不可用；"
                                "锁等待已快速放弃，不会阻塞切换，请稍后重查。"),
                    "failed_checks": [],
                    "retry": {"reason": error_text(exc), "sqlstate": sqlstate},
                    "snapshot": None,
                    "job": job_brief,
                    "checks": {},
                }
            raise
    finally:
        conn.close()
