"""充电桩心跳月分区拆分工作台 —— FastAPI 入口。

运行（容器内）：uvicorn main:app --host 0.0.0.0 --port 8000
本地自测：cd app && DATABASE_URL=... python3 -m uvicorn main:app --port 8000
"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db
import split

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("web")

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    split.wait_for_schema(timeout_seconds=90)
    split.recover_interrupted()
    log.info("split workbench ready; DATABASE_URL=%s", _redact_dsn(db.DATABASE_URL))
    yield


def _redact_dsn(dsn: str) -> str:
    try:
        info = psycopg.conninfo.conninfo_to_dict(dsn)
        if info.get("password"):
            info["password"] = "***"
        return psycopg.conninfo.make_conninfo(**info)
    except Exception:  # noqa: BLE001
        return dsn


app = FastAPI(title="充电桩心跳月分区拆分工作台", version="1.0.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------

class CreateJobIn(BaseModel):
    partition: str = Field(..., description="目标月分区名，如 heartbeat_202606")
    cut_date: str = Field(..., description="切点 UTC 日期 YYYY-MM-DD，切点当天归后段")


class SwitchIn(BaseModel):
    fault_inject: bool = False


class HeartbeatIn(BaseModel):
    pile_id: int | None = None
    pile_code: str | None = None
    received_at: datetime | None = None
    status: int = 1
    voltage_v: float | None = None
    current_a: float | None = None
    power_kw: float | None = None
    soc_pct: int | None = None
    signal_dbm: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 基础接口
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health():
    try:
        with db.get_conn() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok", "database": True}
    except Exception as exc:  # noqa: BLE001
        return {"status": "degraded", "database": False, "error": str(exc)[:300]}


@app.get("/api/overview")
def get_overview():
    with db.get_conn() as conn:
        return split.overview(conn)


@app.get("/api/piles")
def get_piles():
    with db.get_conn() as conn:
        return {"piles": conn.execute(
            "SELECT id, pile_code, name, region FROM charging_pile ORDER BY id"
        ).fetchall()}


@app.get("/api/jobs")
def get_jobs(limit: int = Query(30, ge=1, le=100)):
    with db.get_conn() as conn:
        return {"jobs": split.list_jobs(conn, limit)}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int):
    with db.get_conn() as conn:
        return split.get_job(conn, job_id)


@app.get("/api/jobs/{job_id}/verify")
def verify_job(job_id: int):
    # 核对使用独立短连接 + REPEATABLE READ 只读快照：任务状态、实际挂接关系、
    # 精确计数与缺行检查全部取自同一份数据库快照；锁竞争时返回 outcome=retry。
    try:
        return split.verify_job(job_id)
    except split.SplitError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 拆分工作流
# ---------------------------------------------------------------------------

@app.post("/api/split/jobs", status_code=201)
def create_job(body: CreateJobIn):
    try:
        with db.get_conn() as conn:
            return split.create_job(conn, body.partition.strip(), body.cut_date.strip())
    except split.SplitError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/split/jobs/{job_id}/copy")
def start_copy(job_id: int):
    try:
        return split.start_copy(job_id)
    except split.SplitError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/split/jobs/{job_id}/switch")
def switch_job(job_id: int, body: SwitchIn):
    try:
        return split.request_switch(job_id, body.fault_inject)
    except split.SplitError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 心跳：经父表追加 / 查询（复制期间与切换前后均可用）
# ---------------------------------------------------------------------------

@app.post("/api/heartbeats", status_code=201)
def append_heartbeat(body: HeartbeatIn):
    ts = body.received_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        # 网页约定按 UTC 填写；naive 时间一律视为 UTC
        ts = ts.replace(tzinfo=timezone.utc)

    with db.get_conn() as conn:
        pile_id = body.pile_id
        if pile_id is None and body.pile_code:
            row = conn.execute(
                "SELECT id FROM charging_pile WHERE pile_code = %s",
                (body.pile_code.strip(),),
            ).fetchone()
            if not row:
                raise HTTPException(400, f"桩号 {body.pile_code} 不存在")
            pile_id = row["id"]
        if pile_id is None:
            row = conn.execute("SELECT id FROM charging_pile ORDER BY id LIMIT 1").fetchone()
            pile_id = row["id"]

        try:
            row = conn.execute(
                """
                INSERT INTO heartbeat
                    (pile_id, received_at, status, voltage_v, current_a,
                     power_kw, soc_pct, signal_dbm, payload)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s,
                        COALESCE(%s::jsonb, '{}'::jsonb))
                RETURNING id, received_at, tableoid::regclass::text AS partition
                """,
                (
                    pile_id, ts, body.status, body.voltage_v, body.current_a,
                    body.power_kw, body.soc_pct, body.signal_dbm,
                    json.dumps(body.payload, ensure_ascii=False),
                ),
            ).fetchone()
        except psycopg.errors.ForeignKeyViolation as exc:
            raise HTTPException(400, f"pile_id={pile_id} 不存在") from exc
        except psycopg.Error as exc:
            text = str(exc)
            if exc.sqlstate == "23514" and "no partition" in text:
                raise HTTPException(
                    400,
                    f"UTC 时间 {ts.isoformat()} 没有匹配的月分区；"
                    f"样例库覆盖 2026-05、2026-06、2026-07 及当前月，请改用这些月份内的时间",
                ) from exc
            raise HTTPException(400, f"心跳写入失败：{split.error_text(exc)}") from exc

    return {
        "id": row["id"],
        "received_at": row["received_at"].astimezone(timezone.utc).isoformat(),
        "partition": row["partition"],
        "pile_id": pile_id,
    }


@app.get("/api/heartbeats")
def query_heartbeats(
    pile_id: int | None = None,
    pile_code: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(50, ge=1, le=500),
):
    where = []
    params: list[Any] = []
    if pile_id is not None:
        where.append("h.pile_id = %s")
        params.append(pile_id)
    if pile_code:
        where.append("p.pile_code = %s")
        params.append(pile_code.strip())
    if start is not None:
        where.append("h.received_at >= %s")
        params.append(start)
    if end is not None:
        where.append("h.received_at < %s")
        params.append(end)
    sql = (
        "SELECT h.id, h.pile_id, p.pile_code, p.name AS pile_name, "
        "       h.received_at, h.status, h.voltage_v, h.current_a, h.power_kw, "
        "       h.soc_pct, h.signal_dbm, h.payload, "
        "       h.tableoid::regclass::text AS partition "
        "FROM heartbeat h JOIN charging_pile p ON p.id = h.pile_id "
    )
    if where:
        sql += "WHERE " + " AND ".join(where) + " "
    sql += "ORDER BY h.received_at DESC, h.id DESC LIMIT %s"
    params.append(limit)

    with db.get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {
        "count": len(rows),
        "items": [
            {
                **{k: v for k, v in r.items() if k != "received_at"},
                "received_at": r["received_at"].astimezone(timezone.utc).isoformat()
                if r["received_at"] else None,
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# 静态网页
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
