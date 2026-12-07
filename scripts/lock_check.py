#!/usr/bin/env python3
"""验证切换所用的父表锁语义：

会话 A 在事务内对父表 heartbeat 加 SHARE ROW EXCLUSIVE 锁（与切换事务同款），
会话 B 的写入应被阻塞并在 lock_timeout 后收到 55P03；A 提交后 B 的写入成功。

用法：DATABASE_URL=postgresql://... python3 scripts/lock_check.py
默认连本机 PG15 自测实例 54399。
"""
import os
import sys
import threading
import time
from datetime import datetime, timezone

import psycopg

DSN = os.environ.get(
    "DATABASE_URL", "postgresql://hbuser@127.0.0.1:54399/heartbeat_demo"
)

results = []


def record(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


def writer(barrier, outcome):
    """会话 B：尝试写入（2s 锁超时），把结果放入 outcome。"""
    conn = psycopg.connect(DSN)
    try:
        conn.execute("SET TIME ZONE 'UTC'")
        conn.execute("SET lock_timeout = '2s'")
        barrier.wait()  # 等 A 持锁后再写
        try:
            row = conn.execute(
                "INSERT INTO heartbeat (pile_id, received_at, status, payload) "
                "VALUES (1, now(), 1, %s) RETURNING id, tableoid::regclass::text",
                ('{"lock_check": "blocked-writer"}',),
            ).fetchone()
            outcome["ok"] = True
            outcome["row"] = (row[0], row[1])
            conn.commit()
        except psycopg.errors.LockNotAvailable as exc:
            outcome["ok"] = False
            outcome["lock_error"] = str(exc).splitlines()[0]
            conn.rollback()
        except Exception as exc:  # noqa: BLE001
            outcome["ok"] = False
            outcome["other_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


def main() -> int:
    # 会话 A：持 SRE 锁 5 秒
    a = psycopg.connect(DSN)
    a.execute("SET TIME ZONE 'UTC'")
    a.execute("BEGIN")
    a.execute("LOCK TABLE heartbeat IN SHARE ROW EXCLUSIVE MODE")
    print("会话 A 已持有 heartbeat 的 SHARE ROW EXCLUSIVE 锁（5s）")

    barrier = threading.Barrier(2)
    outcome: dict = {}
    t = threading.Thread(target=writer, args=(barrier, outcome))
    t.start()
    time.sleep(1.0)  # 让 B 先连上并在 barrier 等待
    barrier.wait()   # 放行 B
    t.join(timeout=15)

    record("持锁期间并发写入被 lock_timeout 阻塞（55P03）",
           outcome.get("ok") is False and "lock" in outcome.get("lock_error", "").lower(),
           outcome.get("lock_error") or outcome.get("other_error") or outcome)

    a.commit()
    a.close()
    print("会话 A 已提交释放锁")

    # 锁释放后写入应成功
    c = psycopg.connect(DSN)
    c.execute("SET TIME ZONE 'UTC'")
    row = c.execute(
        "INSERT INTO heartbeat (pile_id, received_at, status, payload) "
        "VALUES (1, now(), 1, %s) RETURNING id, tableoid::regclass::text",
        ('{"lock_check": "after-release"}',),
    ).fetchone()
    c.commit()
    record("锁释放后写入成功并经父表路由", row is not None and row[1].startswith("heartbeat_"),
           f"id={row[0]} partition={row[1]}")
    c.close()

    ok = all(results)
    print(f"\nLOCK CHECK: {'全部通过' if ok else '存在失败'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
