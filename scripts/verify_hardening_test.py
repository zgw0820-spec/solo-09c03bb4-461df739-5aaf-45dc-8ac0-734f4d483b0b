#!/usr/bin/env python3
"""核对接口加固专项自测（在 scripts/selftest.py 之外独立验证两类修复）：

1. 切点整点心跳数允许为零：选一个“切点 00:00Z 必然没有任何心跳”的月分区做完整
   拆分，切换后 verify 必须仍是 outcome=pass，且 cut_exact_rows_in_back == 0（info）。
2. 核对碰上锁竞争（另一会话对父表持有 ACCESS EXCLUSIVE，模拟切换中的 DDL 窗口）：
   verify 必须在 lock_timeout 内快速返回 outcome=retry，不能报错、不能把对方堵到超时。

用法（先重置库并启动 web）：
  BASE_URL=http://127.0.0.1:8000 \
  DATABASE_URL=postgresql://hbuser@127.0.0.1:54399/heartbeat_demo \
  python3 scripts/verify_hardening_test.py
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

import psycopg

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DB_URL = os.environ.get("DATABASE_URL", "postgresql://hbuser@127.0.0.1:54399/heartbeat_demo")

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


def http(method, path, body=None, timeout=30):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"detail": raw[:400]}
        return exc.code, payload


def wait_status(jid, targets, timeout=90.0):
    dl = time.time() + timeout
    last = {}
    while time.time() < dl:
        st, job = http("GET", f"/api/jobs/{jid}")
        last = job
        if job.get("status") in targets:
            return job
        time.sleep(0.25)
    return last


def main() -> int:
    print("== verify 加固专项：零切点心跳 + 锁竞争重查 ==")

    # ---- 场景 1：零切点心跳 --------------------------------------------------
    # 当月分区 heartbeat_202612 的种子数据全部带分钟偏移，2026-12-15 00:00:00Z
    # 整点没有任何行；用它做拆分，验证“切点心跳数允许为零”。
    st, ov = http("GET", "/api/overview")
    part_names = [p["name"] for p in ov.get("partitions", [])]
    target = "heartbeat_202612"
    check("当月分区 heartbeat_202612 存在且挂接", target in part_names, part_names)

    # 直连确认切点整点确实为 0 行（避免假设错误）。
    # 注意：用独立短连接并立即提交关闭，否则该会话的 ACCESS SHARE 会一直挂着，
    # 阻塞后续切换事务的 DETACH（AccessExclusive）。
    with psycopg.connect(DB_URL) as pre:
        pre.execute("SET TIME ZONE 'UTC'")
        n_cut = pre.execute(
            "SELECT count(*) FROM heartbeat_202612 "
            "WHERE received_at = TIMESTAMPTZ '2026-12-15 00:00:00+00'"
        ).fetchone()[0]
        pre.commit()
    check("前置确认：2026-12-15 00:00:00Z 整点心跳为 0 行", n_cut == 0, n_cut)

    st, job = http("POST", "/api/split/jobs",
                   {"partition": target, "cut_date": "2026-12-15"})
    check("零切点任务创建 201", st == 201, (st, job))
    jid = job.get("id")

    http("POST", f"/api/split/jobs/{jid}/copy")
    jc = wait_status(jid, {"copy_done", "copy_failed"})
    check("零切点任务复制完成", jc.get("status") == "copy_done", jc.get("copy_error"))

    st, vr_pre = http("GET", f"/api/jobs/{jid}/verify")
    check("切换前结论 not_taken_over", vr_pre.get("outcome") == "not_taken_over",
          vr_pre.get("outcome"))

    http("POST", f"/api/split/jobs/{jid}/switch", {"fault_inject": False})
    js = wait_status(jid, {"switched", "switch_failed"})
    check("零切点任务切换成功", js.get("status") == "switched", js.get("switch_error"))

    st, vr = http("GET", f"/api/jobs/{jid}/verify")
    chk = vr.get("checks", {})
    check("零切点切换后 outcome 仍为 pass（旧实现要求切点行数 >0 会误判失败）",
          st == 200 and vr.get("outcome") == "pass" and vr.get("ok") is True,
          {"outcome": vr.get("outcome"), "failed": vr.get("failed_checks")})
    check("cut_exact_rows_in_back == 0 且为 info 状态（允许为零，不算失败）",
          chk.get("cut_exact_rows_in_back", {}).get("value") == 0
          and chk.get("cut_exact_rows_in_back", {}).get("status") == "info",
          chk.get("cut_exact_rows_in_back"))
    check("cut_exact_rows_in_front == 0",
          chk.get("cut_exact_rows_in_front", {}).get("value") == 0,
          chk.get("cut_exact_rows_in_front"))
    check("零切点下挂接/边界/缺行/计数检查全部通过",
          not vr.get("failed_checks"), vr.get("failed_checks"))

    # ---- 场景 2：锁竞争 -> 快速 retry，不阻塞 -------------------------------
    # 另一会话对父表持有 ACCESS EXCLUSIVE（等价切换 DDL 的排他窗口）。
    blocker = psycopg.connect(DB_URL)
    blocker.execute("SET TIME ZONE 'UTC'")
    blocker.execute("BEGIN")
    blocker.execute("LOCK TABLE heartbeat IN ACCESS EXCLUSIVE MODE")
    print("会话 B 已持有 heartbeat 的 ACCESS EXCLUSIVE 锁")

    result = {}

    def do_verify():
        t0 = time.time()
        result["status"], result["body"] = http(
            "GET", f"/api/jobs/{jid}/verify", timeout=15)
        result["elapsed"] = time.time() - t0

    tv = threading.Thread(target=do_verify)
    tv.start()
    tv.join(timeout=15)

    # 持锁保持 5 秒后释放，模拟一个短暂的切换 DDL 窗口
    time.sleep(5)
    blocker.rollback()
    blocker.close()
    tv.join(timeout=10)

    body = result.get("body", {})
    check("锁竞争下 verify 仍返回 200（不抛 500）", result.get("status") == 200, result.get("status"))
    check("锁竞争下结论为 retry 而非 diff/pass", body.get("outcome") == "retry",
          body.get("outcome"))
    check("retry 携带原因与 sqlstate（55P03 lock_not_available）",
          (body.get("retry") or {}).get("sqlstate") == "55P03", body.get("retry"))
    check("核对在 lock_timeout(3s) 量级快速放弃，未把 DDL 堵到对方超时",
          result.get("elapsed", 99) < 6, f"elapsed={result.get('elapsed')}")

    # 锁释放后立即重查 -> 恢复 pass
    st, vr2 = http("GET", f"/api/jobs/{jid}/verify")
    check("锁释放后重查恢复 outcome=pass",
          st == 200 and vr2.get("outcome") == "pass", vr2.get("outcome"))

    # 锁竞争期间业务追加在锁释放后仍正常（核对没有改变任何数据）
    st, hb = http("POST", "/api/heartbeats", {
        "pile_id": 1, "received_at": "2026-12-20T08:30:00Z",
        "payload": {"hardening": "post-lock"},
    })
    check("锁窗口结束后经父表追加正常并路由到后段",
          st == 201 and hb.get("partition") == job.get("back_name"),
          (st, hb))

    print(f"\n== 结果：{PASS} 通过 / {FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
