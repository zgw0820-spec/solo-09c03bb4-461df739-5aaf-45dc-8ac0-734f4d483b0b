#!/usr/bin/env python3
"""核对 diff 结论端到端验证（本机/Compose 自测用）：

在一个已 switched 的任务上，仅从某个非空段表删除一行（脱钩原表保持不动、仍保留
该行），单快照核对必须报 outcome=diff 并把该行列入缺行样本；随后从脱钩原表把该行
补回段表，核对恢复 outcome=pass。

前置：库里需有一个 switched 任务（可先跑 verify_hardening_test.py，它会拆分当月
分区）。脚本会自行恢复其制造的删除，不残留改动。

用法：
  BASE_URL=http://127.0.0.1:8000 \
  DATABASE_URL=postgresql://hbuser@127.0.0.1:54399/heartbeat_demo \
  python3 scripts/verify_diff_test.py
"""
from __future__ import annotations

import json
import os
import urllib.request

import psycopg

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DB_URL = os.environ.get("DATABASE_URL", "postgresql://hbuser@127.0.0.1:54399/heartbeat_demo")

# 与 app/split.py 的 HEARTBEAT_COLUMNS 保持一致（显式 id 需要 OVERRIDING SYSTEM VALUE）
COLUMNS = [
    "id", "pile_id", "received_at", "status", "voltage_v", "current_a",
    "power_kw", "soc_pct", "signal_dbm", "payload", "created_at",
]

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  \033[32mPASS\033[0m  {name}")
    else:
        FAIL += 1
        print(f"  \033[31mFAIL\033[0m  {name}  | {str(detail)[:400]}")


def http(path):
    with urllib.request.urlopen(BASE + path, timeout=20) as r:
        return json.loads(r.read().decode())


def main() -> int:
    print("== verify diff 结论：制造真实缺行 -> diff -> 补偿 -> pass ==")
    jobs = http("/api/jobs?limit=10")["jobs"]
    job = next((j for j in jobs if j["status"] == "switched"), None)
    check("存在 switched 任务", job is not None, [j["status"] for j in jobs])
    if not job:
        print("\n== 结果：%d 通过 / %d 失败 ==" % (PASS, FAIL))
        return 1
    jid = job["id"]

    conn = psycopg.connect(DB_URL)
    conn.execute("SET TIME ZONE 'UTC'")
    try:
        seg = job["front_name"]
        miss_key = "missing_in_front"
        victim = conn.execute(
            f"SELECT id FROM {seg} ORDER BY id LIMIT 1").fetchone()
        check("目标前段非空（可取一行制造缺行）", victim is not None, seg)
        if not victim:
            return 1
        vid = victim[0]
        print(f"任务 #{jid}：仅从段 {seg} 删除 id={vid}（脱钩原表 {job['old_partition']} 保留该行）")
        conn.execute(f"DELETE FROM {seg} WHERE id = %s", (vid,))
        conn.commit()

        r = http(f"/api/jobs/{jid}/verify")
        chk = r["checks"]
        check("删除后 outcome=diff", r.get("outcome") == "diff", r.get("outcome"))
        check("failed_checks 含 missing_in_front",
              miss_key in r.get("failed_checks", []), r.get("failed_checks"))
        check("缺行检查状态为 fail 且计数 >=1",
              chk.get(miss_key, {}).get("status") == "fail"
              and chk.get(miss_key, {}).get("value", 0) >= 1, chk.get(miss_key))
        check("缺行样本包含被删 id",
              vid in [s["id"] for s in chk.get(miss_key, {}).get("samples", [])],
              chk.get(miss_key, {}).get("samples"))
        check("diff 时 ok=false", r.get("ok") is False)

        collist = ", ".join(COLUMNS)
        conn.execute(
            f"INSERT INTO {seg} ({collist}) OVERRIDING SYSTEM VALUE "
            f"SELECT {collist} FROM {job['old_partition']} WHERE id = %s",
            (vid,),
        )
        conn.commit()

        r2 = http(f"/api/jobs/{jid}/verify")
        check("补偿后 outcome=pass", r2.get("outcome") == "pass",
              (r2.get("outcome"), r2.get("failed_checks")))
        check("补偿后缺行数归零",
              r2["checks"].get(miss_key, {}).get("value") == 0,
              r2["checks"].get(miss_key))
        check("补偿后父表=分区合计且无重复 id",
              r2["checks"].get("parent_equals_partition_sum", {}).get("status") == "pass"
              and r2["checks"].get("duplicate_ids_in_parent", {}).get("status") == "pass")
    finally:
        conn.close()

    print(f"\n== 结果：{PASS} 通过 / {FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
