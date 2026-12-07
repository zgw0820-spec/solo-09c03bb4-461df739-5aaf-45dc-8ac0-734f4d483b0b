#!/usr/bin/env python3
"""端到端自测：驱动 FastAPI 完成
  建任务 -> 复制（期间追加）-> 故障注入切换失败 -> 原分区仍可写 -> 重试切换成功
  -> 一致性核对 -> 切换后路由 -> 直连 PostgreSQL 断言不变量。

用法：
  python3 scripts/selftest.py
环境变量：
  BASE_URL   默认 http://127.0.0.1:8000
  DATABASE_URL 默认 postgresql://hbuser@127.0.0.1:54399/heartbeat_demo
            （Docker Compose 自测时可设为 postgresql://hb:hbpass_demo@127.0.0.1:5432/heartbeat_demo）

注意：脚本会在 heartbeat_202606 上执行一次真实拆分；重复运行前请重置数据库
（本机：scripts/reset_local.sh；Compose：docker compose down -v && up -d）。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DB_URL = os.environ.get(
    "DATABASE_URL", "postgresql://hbuser@127.0.0.1:54399/heartbeat_demo"
)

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
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"detail": raw[:500]}
        return exc.code, payload
    except Exception as exc:  # 连接拒绝等
        return 0, {"detail": f"{type(exc).__name__}: {exc}"}


def wait_status(jid, targets, timeout=90.0, interval=0.25):
    deadline = time.time() + timeout
    last = {}
    saw_copying = False
    while time.time() < deadline:
        st, job = http("GET", f"/api/jobs/{jid}")
        last = job if st == 200 else {"status": f"http-{st}", "detail": job}
        if last.get("status") == "copying":
            saw_copying = True
        if last.get("status") in targets:
            return last, saw_copying
        time.sleep(interval)
    return last, saw_copying


def main() -> int:
    run_id = uuid.uuid4().hex[:8]
    print(f"== 拆分工作台端到端自测  BASE={BASE}  run={run_id} ==")

    # 0. 健康检查（等待服务起来）
    health = {}
    for _ in range(60):
        st, health = http("GET", "/api/health")
        if st == 200 and health.get("database"):
            break
        time.sleep(1)
    check("GET /api/health 数据库就绪", health.get("database") is True, health)

    # 静态页面
    try:
        with urllib.request.urlopen(BASE + "/", timeout=10) as r:
            html = r.read().decode("utf-8", "replace")
            idx_status = r.status
        with urllib.request.urlopen(BASE + "/static/app.js", timeout=10) as r:
            js = r.read().decode("utf-8", "replace")
            js_status = r.status
    except Exception as exc:
        idx_status, js_status, html, js = 0, 0, "", ""
        print("  静态资源读取异常:", exc)
    check("GET / 返回工作台页面", idx_status == 200 and "月分区拆分工作台" in html)
    check("GET /static/app.js 可访问", js_status == 200 and "burst" in js)

    # 1. 初始总览
    st, ov = http("GET", "/api/overview")
    check("GET /api/overview 200", st == 200, ov)
    parts = {p["name"]: p for p in ov.get("partitions", [])}
    check("初始存在 heartbeat_202606 子分区", "heartbeat_202606" in parts, list(parts))
    june = parts.get("heartbeat_202606", {})
    check(
        "heartbeat_202606 实际边界为 [2026-06-01, 2026-07-01) UTC",
        (june.get("from_utc") or "").startswith("2026-06-01T00:00:00")
        and (june.get("to_utc") or "").startswith("2026-07-01T00:00:00"),
        june,
    )
    june_rows_before = int(june.get("rows", -1))
    check("6 月样例行数为 17286（17280 规则+6 边界探针）", june_rows_before == 17286,
          june_rows_before)

    # 2. 非法切点
    st, r = http("POST", "/api/split/jobs",
                 {"partition": "heartbeat_202606", "cut_date": "2026-06-01"})
    check("切点=月初（前段为空）被拒绝 400", st == 400, (st, r))
    st, r = http("POST", "/api/split/jobs",
                 {"partition": "heartbeat_202606", "cut_date": "2026-07-01"})
    check("切点=下月初（后段为空/越界）被拒绝 400", st == 400, (st, r))
    st, r = http("POST", "/api/split/jobs",
                 {"partition": "heartbeat_202606", "cut_date": "bad-date"})
    check("非法日期被拒绝（400/422）", st in (400, 422), (st, r))
    st, r = http("POST", "/api/split/jobs",
                 {"partition": "heartbeat_not_exist", "cut_date": "2026-06-15"})
    check("非当前子分区被拒绝 404", st == 404, (st, r))

    # 3. 创建任务
    st, job = http("POST", "/api/split/jobs",
                   {"partition": "heartbeat_202606", "cut_date": "2026-06-15"})
    check("创建拆分任务 201", st == 201, (st, job))
    jid = job.get("id")
    front = job.get("front_name")
    back = job.get("back_name")
    cut_at = job.get("cut_at")
    check("任务命名规范",
          front == f"heartbeat_split_{jid}_front" and back == f"heartbeat_split_{jid}_back",
          job)
    check("cut_at = 2026-06-15T00:00:00+00:00",
          str(cut_at).startswith("2026-06-15T00:00:00"), cut_at)

    # 4. 启动复制
    st, r = http("POST", f"/api/split/jobs/{jid}/copy")
    check("启动复制 200", st == 200, (st, r))

    # 5. 等复制线程进入 copying，随即制造“复制中追加”
    job_early, saw_copying = wait_status(
        jid, {"copying", "copy_done", "copy_failed"}, timeout=20)
    check("观察到复制阶段（copying/copy_done）",
          job_early.get("status") in ("copying", "copy_done"), job_early)

    cut = datetime(2026, 6, 15, 0, 0, 0, tzinfo=timezone.utc)
    specs = [(-10, "front"), (-5, "front"), (-1, "front"),
             (0, "back"), (5, "back"), (13, "back")]
    burst = []
    for i, (off, side) in enumerate(specs):
        ts = cut + timedelta(minutes=off)
        body = {
            "pile_id": (i % 12) + 1,
            "received_at": ts.isoformat(),
            "status": 1,
            "voltage_v": round(398.0 + i * 0.1, 2),
            "payload": {"selftest": run_id, "burst": True, "off": off},
        }
        st, r = http("POST", "/api/heartbeats", body)
        check(f"复制中追加 off={off:+d}min（{side}侧）201", st == 201, (st, r))
        if st == 201:
            burst.append({"id": r["id"], "iso": ts.isoformat(),
                          "side": side, "partition": r["partition"]})
            check(f"  追加行经父表落入原分区 heartbeat_202606",
                  r.get("partition") == "heartbeat_202606", r.get("partition"))

    # 复制期间经父表查询，应能查到刚追加的行
    qs = urllib.parse.urlencode({
        "start": "2026-06-14T23:00:00Z",
        "end": "2026-06-15T01:00:00Z",
        "limit": 200,
    })
    st, qres = http("GET", "/api/heartbeats?" + qs)
    qids = {it["id"] for it in qres.get("items", [])}
    check("复制中父表查询能返回全部 6 条追加行",
          st == 200 and all(b["id"] in qids for b in burst),
          {"st": st, "burst_ids": [b["id"] for b in burst], "returned": sorted(qids)[:10]})

    # 等初次复制完成
    job_cd, _ = wait_status(jid, {"copy_done", "copy_failed"}, timeout=90)
    check("初次复制到达 copy_done", job_cd.get("status") == "copy_done",
          job_cd.get("copy_error") or job_cd)
    check("初次复制 F+B == source_count（17286）",
          int(job_cd.get("copied_front", -1)) + int(job_cd.get("copied_back", -1))
          == int(job_cd.get("source_count", -2)) == 17286,
          {k: job_cd.get(k) for k in ("source_count", "copied_front", "copied_back")})
    check("前段/后段初次拷贝均非空",
          job_cd.get("copied_front", 0) > 0 and job_cd.get("copied_back", 0) > 0,
          (job_cd.get("copied_front"), job_cd.get("copied_back")))

    # 5b. 复制完成、尚未切换时核对：结论必须是“尚未接管”，不能给通过
    st, vr_pre = http("GET", f"/api/jobs/{jid}/verify")
    pre_chk = {k: v.get("value") for k, v in vr_pre.get("checks", {}).items()}
    check("未切换时 verify.outcome == not_taken_over（旧缺陷会误报通过）",
          st == 200 and vr_pre.get("outcome") == "not_taken_over"
          and vr_pre.get("ok") is False,
          {"outcome": vr_pre.get("outcome"), "ok": vr_pre.get("ok")})
    check("未切换时核对显示原表仍挂接、两段未挂接",
          pre_chk.get("old_partition_attached") is True
          and pre_chk.get("front_attached") is False
          and pre_chk.get("back_attached") is False, pre_chk)
    check("未切换时核对快照内计数仍自洽（父表=分区合计、无重复 id）",
          pre_chk.get("parent_count") == pre_chk.get("partition_sum")
          and pre_chk.get("duplicate_ids_in_parent") == 0, pre_chk)

    # 6. 故障注入切换（错误边界 ATTACH，真实失败回滚）
    st, r = http("POST", f"/api/split/jobs/{jid}/switch", {"fault_inject": True})
    check("故障切换请求被接受 200", st == 200, (st, r))
    job_f, _ = wait_status(jid, {"switch_failed", "switched"}, timeout=60)
    check("故障注入后任务为 switch_failed", job_f.get("status") == "switch_failed",
          job_f.get("switch_error"))
    err = job_f.get("switch_error") or ""
    check("失败原因是 ATTACH 约束校验（真实挂接失败，而非应用异常）",
          ("constraint" in err.lower() or "violat" in err.lower()
           or "partition" in err.lower() or "violates" in err.lower()),
          err[:500])

    st, ov2 = http("GET", "/api/overview")
    names2 = [p["name"] for p in ov2.get("partitions", [])]
    check("失败回滚后原分区 heartbeat_202606 仍挂接", "heartbeat_202606" in names2, names2)
    check("失败回滚后两段暂存表未挂接", front not in names2 and back not in names2, names2)

    # 失败期间仍可经父表追加，且落入原分区
    ts_post = cut + timedelta(minutes=30)
    st, r = http("POST", "/api/heartbeats", {
        "pile_id": 2, "received_at": ts_post.isoformat(), "status": 1,
        "payload": {"selftest": run_id, "post_fail": True},
    })
    check("挂接失败后追加仍写入原分区",
          st == 201 and r.get("partition") == "heartbeat_202606", (st, r))
    postfail_id = r.get("id") if st == 201 else None

    # 失败期间查询也正常
    st, q2 = http("GET", "/api/heartbeats?limit=5")
    check("挂接失败后父表查询正常", st == 200 and len(q2.get("items", [])) > 0, q2)

    # 7. 正常重试切换
    st, r = http("POST", f"/api/split/jobs/{jid}/switch", {"fault_inject": False})
    check("重试切换请求被接受 200", st == 200, (st, r))
    job_ok, _ = wait_status(jid, {"switched", "switch_failed"}, timeout=90)
    check("重试后任务 switched", job_ok.get("status") == "switched",
          job_ok.get("switch_error") or job_ok)
    check("切换补拷前段恰为 3 行（复制中 3 条切点前追加）",
          int(job_ok.get("catch_front", -1)) == 3, job_ok.get("catch_front"))
    check("切换补拷后段恰为 4 行（3 条切点后追加 + 失败后 1 条）",
          int(job_ok.get("catch_back", -1)) == 4, job_ok.get("catch_back"))

    # 8. 服务端一致性核对（全部检查取自同一份 RR 快照）
    st, vr = http("GET", f"/api/jobs/{jid}/verify")
    check("GET /api/jobs/{id}/verify 200", st == 200, vr)
    chk = {k: v.get("value") for k, v in vr.get("checks", {}).items()}
    chk_st = {k: v.get("status") for k, v in vr.get("checks", {}).items()}
    check("核对快照元数据齐全（xid/隔离级别/lock_timeout）",
          bool(vr.get("snapshot")) and vr["snapshot"].get("isolation_level") == "repeatable read"
          and vr["snapshot"].get("lock_timeout") and vr["snapshot"].get("xid"),
          vr.get("snapshot"))
    check("切换后核对 outcome=pass 且 ok=true",
          vr.get("outcome") == "pass" and vr.get("ok") is True,
          {"outcome": vr.get("outcome"), "failed": vr.get("failed_checks")})
    for key, expected in [
        ("parent_equals_partition_sum", True),
        ("duplicate_ids_in_parent", 0),
        ("missing_in_front", 0),
        ("missing_in_back", 0),
        ("front_bound_violations", 0),
        ("back_bound_violations", 0),
        ("cut_exact_rows_in_front", 0),
    ]:
        check(f"verify.{key} == {expected}（状态={chk_st.get(key)}）",
              chk.get(key) == expected and chk_st.get(key) == "pass",
              {key: chk.get(key), "status": chk_st.get(key)})
    check("verify.old_partition_attached=false 且检查通过（原表已脱钩）",
          chk.get("old_partition_attached") is False and chk_st.get("old_partition_attached") == "pass",
          chk.get("old_partition_attached"))
    check("verify.front_attached/back_attached=true 且检查通过",
          chk.get("front_attached") is True and chk.get("back_attached") is True
          and chk_st.get("front_attached") == "pass" and chk_st.get("back_attached") == "pass",
          {k: (chk.get(k), chk_st.get(k)) for k in ("front_attached", "back_attached")})
    check("两段边界检查均通过（系统目录表达式与任务边界一致）",
          chk_st.get("front_bounds_correct") == "pass"
          and chk_st.get("back_bounds_correct") == "pass", chk_st)
    check("切点整点行数为 info 项且允许为零（本样例 >=5）",
          chk_st.get("cut_exact_rows_in_back") == "info"
          and int(chk.get("cut_exact_rows_in_back", 0)) >= 5,
          chk.get("cut_exact_rows_in_back"))
    # 父表是全月分区集合（5/6/7/当月），初始化基线 20454 行；
    # 此刻已追加 7 行（6 条复制中 burst + 1 条失败期间）=> 20461
    check("核对时父表总行数=20461（全部分区；6 月段为 17293）",
          chk.get("parent_count") == 20461, chk.get("parent_count"))
    check("核对时 6 月两段行数合计=17293",
          int(chk.get("front_rows_now", 0)) + int(chk.get("back_rows_now", 0)) == 17293,
          (chk.get("front_rows_now"), chk.get("back_rows_now")))

    # 8b. 核对期间持续追加：单快照核对必须永远自洽（旧实现偶发 parent != sum）
    import threading as _th
    stop_burst = _th.Event()
    burst_appended = []

    def _append_burst():
        i = 0
        while not stop_burst.is_set():
            i += 1
            st_b, _ = http("POST", "/api/heartbeats", {
                "pile_id": 1,
                "received_at": f"2026-12-07T0{(i % 9) + 1}:{i % 60:02d}:0{i % 9}Z",
                "payload": {"selftest": run_id, "concurrent_verify": i},
            })
            if st_b == 201:
                burst_appended.append(i)
            time.sleep(0.01)

    tb = _th.Thread(target=_append_burst, daemon=True)
    tb.start()
    verify_mismatch = 0
    verify_bad_outcome = 0
    for _ in range(30):
        st, vr2 = http("GET", f"/api/jobs/{jid}/verify")
        c2 = {k: v.get("value") for k, v in vr2.get("checks", {}).items()}
        if c2.get("parent_count") != c2.get("partition_sum"):
            verify_mismatch += 1
        if vr2.get("outcome") not in ("pass", "retry"):
            verify_bad_outcome += 1
        if vr2.get("outcome") == "diff":
            check("并发追加期间单快照核对不应报实际差异", False, vr2.get("failed_checks"))
        time.sleep(0.03)
    stop_burst.set()
    tb.join()
    check("并发追加 30 次单快照核对：父表行数始终=分区合计（0 次跨快照不符）",
          verify_mismatch == 0, verify_mismatch)
    check("并发追加期间核对结论只可能是 pass/retry，无 diff",
          verify_bad_outcome == 0, verify_bad_outcome)

    # 9. 切换后总览显示真实边界与角色
    st, ov3 = http("GET", "/api/overview")
    pmap = {p["name"]: p for p in ov3.get("partitions", [])}
    check("总览包含已挂接前段", front in pmap and pmap[front].get("role") == "split_front",
          pmap.get(front))
    check("总览包含已挂接后段", back in pmap and pmap[back].get("role") == "split_back",
          pmap.get(back))
    check("原月分区已不在子分区列表", "heartbeat_202606" not in pmap)
    check("前段真实边界 [06-01, 06-15)",
          pmap.get(front, {}).get("from_utc", "").startswith("2026-06-01T00:00:00")
          and pmap.get(front, {}).get("to_utc", "").startswith("2026-06-15T00:00:00"),
          pmap.get(front))
    check("后段真实边界 [06-15, 07-01)",
          pmap.get(back, {}).get("from_utc", "").startswith("2026-06-15T00:00:00")
          and pmap.get(back, {}).get("to_utc", "").startswith("2026-07-01T00:00:00"),
          pmap.get(back))
    check("两段行数合计 = 核对时两段行数（6 月共 17293）",
          pmap.get(front, {}).get("rows", -1) + pmap.get(back, {}).get("rows", -2)
          == int(chk.get("front_rows_now", -1)) + int(chk.get("back_rows_now", -2))
          == 17293,
          (pmap.get(front, {}).get("rows"), pmap.get(back, {}).get("rows"),
           chk.get("front_rows_now"), chk.get("back_rows_now")))
    orph = {o["name"]: o for o in ov3.get("detached_tables", [])}
    check("脱钩原分区出现在 detached_tables", "heartbeat_202606" in orph,
          ov3.get("detached_tables"))

    # 10. 切换后的追加直接路由到对应新段（写入不再等待）
    post_switch = []
    for label, ts, expect in [
        ("切换后追加·前段时间", datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc), front),
        ("切换后追加·后段时间", datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc), back),
    ]:
        st, r = http("POST", "/api/heartbeats", {
            "pile_id": 3, "received_at": ts.isoformat(),
            "payload": {"selftest": run_id, "post_switch": True},
        })
        check(f"{label} -> {expect}",
              st == 201 and r.get("partition") == expect, (st, r))
        if st == 201:
            post_switch.append(r["id"])

    # 跨两段父表查询：对每条切换后追加用窄时间窗核对（宽窗口会被大量种子行挤出 limit）
    narrow_windows = [
        ("2026-06-10T11:59:00Z", "2026-06-10T12:01:00Z"),
        ("2026-06-20T11:59:00Z", "2026-06-20T12:01:00Z"),
    ]
    for pid, (ws, we) in zip(post_switch, narrow_windows):
        st, q3 = http("GET", "/api/heartbeats?" + urllib.parse.urlencode({
            "start": ws, "end": we, "limit": 100}))
        ids = {it["id"] for it in q3.get("items", [])}
        check(f"切换后父表窄窗查询能看到追加 id={pid}", st == 200 and pid in ids,
              {"st": st, "ids": sorted(ids)[:20]})

    # 11. 直连数据库做最强不变量断言
    try:
        import psycopg  # type: ignore

        conn = psycopg.connect(DB_URL)
        conn.execute("SET TIME ZONE 'UTC'")
        cur = conn.cursor()

        n_dup = cur.execute(
            "SELECT count(*) FROM (SELECT id FROM heartbeat GROUP BY id HAVING count(*)>1) t"
        ).fetchone()[0]
        check("DB 断言：父表无重复 id", n_dup == 0, n_dup)

        for b in burst:
            row = cur.execute(
                "SELECT tableoid::regclass::text FROM heartbeat WHERE id=%s", (b["id"],)
            ).fetchone()
            expected = front if b["side"] == "front" else back
            check(f"DB 断言：复制中追加 id={b['id']} 最终位于{b['side']}段",
                  row is not None and row[0] == expected, row)
        if postfail_id:
            row = cur.execute(
                "SELECT tableoid::regclass::text FROM heartbeat WHERE id=%s",
                (postfail_id,)).fetchone()
            check("DB 断言：失败期间追加行最终位于后段",
                  row is not None and row[0] == back, row)
        for pid in post_switch:
            row = cur.execute(
                "SELECT tableoid::regclass::text FROM heartbeat WHERE id=%s", (pid,)
            ).fetchone()
            check(f"DB 断言：切换后追加 id={pid} 分区正确", row is not None and
                  row[0] in (front, back), row)

        n_cut_back = cur.execute(
            f"SELECT count(*) FROM {back} WHERE received_at = '2026-06-15 00:00:00+00'"
        ).fetchone()[0]
        check("DB 断言：切点整 00:00 的 5 行全部在后段", n_cut_back == 5, n_cut_back)
        n_cut_front = cur.execute(
            f"SELECT count(*) FROM {front} WHERE received_at = '2026-06-15 00:00:00+00'"
        ).fetchone()[0]
        check("DB 断言：切点整 00:00 无一行误入前段", n_cut_front == 0, n_cut_front)
        n_before = cur.execute(
            f"SELECT count(*) FROM {front} WHERE received_at = '2026-06-14 23:59:59+00'"
        ).fetchone()[0]
        check("DB 断言：切点前一秒探针 2 行在前段", n_before == 2, n_before)

        old_n = cur.execute("SELECT count(*) FROM heartbeat_202606").fetchone()[0]
        check("DB 断言：脱钩原表完整保留 17293 行（6 月种子+7 条自测）",
              old_n == 17293, old_n)
        pc = cur.execute("SELECT count(*) FROM heartbeat").fetchone()[0]
        expected_total = 20454 + 9 + len(burst_appended)
        check(f"DB 断言：父表总数={expected_total}（初始化 20454 + 9 条流程追加 "
              f"+ {len(burst_appended)} 条并发核对追加，跨全部月分区）",
              pc == expected_total, pc)

        attached = {r[0] for r in cur.execute(
            "SELECT c.relname FROM pg_inherits i "
            "JOIN pg_class p ON p.oid=i.inhparent JOIN pg_class c ON c.oid=i.inhrelid "
            "WHERE p.relname='heartbeat'"
        ).fetchall()}
        check("DB 断言：父表子分区集合正确（05/前段/后段/07/当月，原06已脱钩）",
              front in attached and back in attached
              and "heartbeat_202606" not in attached
              and "heartbeat_202605" in attached and "heartbeat_202607" in attached
              and "heartbeat_202612" in attached, sorted(attached))
        conn.close()
    except ImportError:
        print("  \033[33mSKIP\033[0m  直连 DB 断言（未安装 psycopg；HTTP verify 已覆盖主要不变量）")
    except Exception as exc:  # noqa: BLE001
        check("直连数据库断言执行", False, repr(exc))

    print(f"\n== 结果：{PASS} 通过 / {FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
