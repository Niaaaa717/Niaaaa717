#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修 workbuddy.db 的 automations.next_run_at：把「文本 ISO」写回「整数 epoch 毫秒」。

背景（2026-12-03）：
  WorkBuddy 本地调度器 LocalAutomationScheduler 的 `decide()` 只认
  `typeof nextRunAt === "number"`（schema 也是 INTEGER）。2026-12-02 08:56
  的一次本地修复把 54 条 ACTIVE 任务的 next_run_at 写成了
  "YYYY-MM-DD HH:MM:SS" 文本，调度器对文本行直接 `skip` 且不写日志，
  这 54 条从此再也不派发（automation_runs 自 2026-12-02 09:00 起对这 54 个
  id 零行记录）。

本脚本：
  1. 默认 dry-run：只列出将被改写的行与目标值。
  2. --apply：备份 → 单事务写回整数毫秒 → 回读校验。
  3. --verify：只校验（ACTIVE 且未删的 next_run_at 是否全为 integer、是否仍有过期）。
  4. 未来值原样换成毫秒（不改变既定档期）；已过期值按 App 的
     computeNextRunAt 同款规则，从 now 起算下一次。
  5. 跳过仍有 IN_PROGRESS/QUEUED 运行的任务，避免与调度器抢写。
  6. 不修改 updated_at（与原修复保持一致，避免触发按 updated_at 的合并）。

用法：
  python repair_next_run.py --db C:/Users/hezheng/.workbuddy/workbuddy.db
  python repair_next_run.py --db ... --apply
  python repair_next_run.py --db ... --verify
"""

import argparse
import datetime
import json
import os
import sqlite3
import sys

try:  # Windows 控制台默认 GBK，任务名含 emoji 时避免 UnicodeEncodeError
    sys.stdout = __import__("io").TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="backslashreplace")
except Exception:
    pass

TZ = datetime.timezone(datetime.timedelta(hours=8))
DAY_MS = 86400 * 1000
HOUR_MS = 3600 * 1000
BYDAY_JS = {"SU": 0, "MO": 1, "TU": 2, "WE": 3, "TH": 4, "FR": 5, "SA": 6}


def now_ms():
    return int(datetime.datetime.now(TZ).timestamp() * 1000)


def fmt(ms):
    if ms is None:
        return "None"
    if isinstance(ms, str):
        return ms
    return datetime.datetime.fromtimestamp(ms / 1000, TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_ts(v):
    """库内 next_run_at 的两种形态：int 毫秒 / 'YYYY-MM-DD HH:MM:SS' 本地时间。"""
    if v is None:
        return None, "null"
    if isinstance(v, int):
        return v, "int"
    if isinstance(v, float):
        return int(v), "int"
    s = str(v).strip()
    if not s:
        return None, "empty"
    try:
        f = float(s)
        return (int(f * 1000) if f < 1e11 else int(f)), "int"
    except ValueError:
        pass
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            dt = datetime.datetime.strptime(s, f).replace(tzinfo=TZ)
            return int(dt.timestamp() * 1000), "text"
        except ValueError:
            continue
    return None, "unparsable"


def parse_iso(v):
    if not v:
        return None
    s = str(v).strip()
    if not s:
        return None
    s2 = s.replace("Z", "+00:00")
    for f in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S",
              "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s2, f)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return None


def parse_rrule(rr):
    d = {"freq": "DAILY", "interval": 1, "hour": 0, "minute": 0, "byday": [], "bymonthday": [], "bymonth": []}
    for part in (rr or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip().upper()
        v = v.strip().upper()
        if k == "FREQ":
            d["freq"] = v
        elif k == "INTERVAL":
            d["interval"] = max(1, int(v))
        elif k == "BYHOUR":
            d["hour"] = int(v)
        elif k == "BYMINUTE":
            d["minute"] = int(v)
        elif k == "BYDAY":
            d["byday"] = [BYDAY_JS[x] for x in v.split(",") if x in BYDAY_JS]
        elif k == "BYMONTHDAY":
            d["bymonthday"] = [int(x) for x in v.split(",") if x.strip()]
        elif k == "BYMONTH":
            d["bymonth"] = [int(x) for x in v.split(",") if x.strip()]
    return d


def js_day(ms):
    # JS getDay(): SU=0..SA=6; Python weekday(): MO=0..SU=6
    return (datetime.datetime.fromtimestamp(ms / 1000, TZ).weekday() + 1) % 7


def matches_byday(ms, byday):
    return not byday or js_day(ms) in byday


def start_of_day(ms):
    dt = datetime.datetime.fromtimestamp(ms / 1000, TZ)
    return int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def start_of_week(ms):
    """以周一为一周起点；interval 均为 1 时不影响结果。"""
    dt = datetime.datetime.fromtimestamp(ms / 1000, TZ)
    monday = dt - datetime.timedelta(days=dt.weekday())
    return int(monday.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def next_hourly(rule, t, valid_from):
    step = rule["interval"] * HOUR_MS
    i = max(t, valid_from if valid_from is not None else t) + step
    for _ in range(0, 6):
        if i > t and (valid_from is None or i >= valid_from) and matches_byday(i, rule["byday"]):
            return i
        i += HOUR_MS
    return None


def next_daily(rule, t, valid_from):
    start = max(t, valid_from if valid_from is not None else t)
    base_day = start_of_day(start)
    base_week = start_of_week(start)
    for r in range(0, 400):
        day = base_day + r * DAY_MS
        dt = datetime.datetime.fromtimestamp(day / 1000, TZ).replace(hour=rule["hour"], minute=rule["minute"])
        cand = int(dt.timestamp() * 1000)
        if cand <= t or cand < start or not matches_byday(cand, rule["byday"]):
            continue
        if rule["freq"] == "WEEKLY":
            weeks = (start_of_week(cand) - base_week) // (7 * DAY_MS)
            if weeks < 0 or weeks % rule["interval"] != 0:
                continue
        else:
            days = (start_of_day(cand) - base_day) // DAY_MS
            if days < 0 or days % rule["interval"] != 0:
                continue
        return cand
    return None


def next_monthly(rule, t, valid_from):
    start = max(t, valid_from if valid_from is not None else t)
    dt = datetime.datetime.fromtimestamp(start / 1000, TZ)
    y, m = dt.year, dt.month
    days = rule["bymonthday"] or [1]
    for _ in range(0, 60):
        for dom in days:
            last = (datetime.datetime(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1, tzinfo=TZ)
                    - datetime.timedelta(days=1)).day
            cand_dt = datetime.datetime(y, m, min(dom, last), rule["hour"], rule["minute"], tzinfo=TZ)
            cand = int(cand_dt.timestamp() * 1000)
            if cand > t and cand >= start:
                return cand
        m += 1
        if m > 12:
            m = 1
            y += 1
    return None


def compute_next(rule, t, valid_from):
    freq = rule["freq"]
    if freq == "HOURLY":
        return next_hourly(rule, t, valid_from)
    if freq in ("DAILY", "WEEKLY"):
        return next_daily(rule, t, valid_from)
    if freq == "MONTHLY":
        return next_monthly(rule, t, valid_from)
    return None


def next_for_row(row, t):
    """返回 (目标毫秒, 说明)。"""
    cur, kind = parse_ts(row["next_run_at"])
    valid_from = parse_iso(row["valid_from"])
    valid_until = parse_iso(row["valid_until"])
    if row["schedule_type"] == "once":
        sched = parse_iso(row["scheduled_at"])
        if sched is not None and sched > t:
            return sched, "once"
        return None, "once 已过期（保留原值/另行处置）"
    if cur is not None and cur > t:
        return cur, "未来值→毫秒"
    rule = parse_rrule(row["rrule"])
    nxt = compute_next(rule, t, valid_from)
    if nxt is None:
        return None, "rrule 无法推进"
    if valid_until is not None and nxt > valid_until:
        return None, "超出 valid_until"
    return nxt, "过期→按 rrule 重算"


def read_rows(cur, now):
    rows = cur.execute(
        """select id,name,status,schedule_type,rrule,next_run_at,last_run_at,updated_at,
                  valid_from,valid_until,scheduled_at
           from automations
           where deleted_at is null and status='ACTIVE'"""
    ).fetchall()
    busy = {r[0] for r in cur.execute(
        "select distinct automation_id from automation_runs where status in ('IN_PROGRESS','QUEUED')")}
    return rows, busy


def verify(cur, now, verbose=True):
    rows = cur.execute(
        """select id,name,typeof(next_run_at) t,next_run_at,last_run_at
           from automations where deleted_at is null and status='ACTIVE'"""
    ).fetchall()
    bad_type = []
    stale = []
    future = 0
    for r in rows:
        ms, kind = parse_ts(r["next_run_at"])
        if kind != "int" or ms is None:
            bad_type.append(r)
        elif ms < now:
            stale.append((ms, r))
        else:
            future += 1
    if verbose:
        print("ACTIVE=%d  非整数类型=%d  已过期=%d  未来=%d"
              % (len(rows), len(bad_type), len(stale), future))
        for r in bad_type:
            print("  非整数: %-24s %-40s raw=%r" % (r["id"][:24], (r["name"] or "")[:40], r["next_run_at"]))
        for ms, r in sorted(stale):
            print("  已过期: %-24s %-40s next=%s" % (r["id"][:24], (r["name"] or "")[:40], fmt(ms)))
    return [r["id"] for r in bad_type], [r["id"] for _, r in stale]


def selftest():
    """不碰库的算法自检：与 App computeNextRunAt 的语义对齐。"""
    def dt(s):
        return int(datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp() * 1000)

    now = dt("2026-12-03 09:30:00")
    cases = [
        # (rrule, now, valid_from, expected)
        ("FREQ=DAILY;BYHOUR=10;BYMINUTE=30", now, None, dt("2026-12-03 10:30:00")),
        ("FREQ=DAILY;BYHOUR=8;BYMINUTE=30", now, None, dt("2026-12-04 08:30:00")),
        ("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=15;BYMINUTE=10", now, None, dt("2026-12-03 15:10:00")),
        ("FREQ=WEEKLY;BYDAY=SU;BYHOUR=20;BYMINUTE=10", now, None, dt("2026-12-06 20:10:00")),
        ("FREQ=MONTHLY;BYMONTHDAY=2;BYHOUR=19;BYMINUTE=10", now, None, dt("2027-01-02 19:10:00")),
        ("FREQ=MONTHLY;BYMONTHDAY=1;BYHOUR=13;BYMINUTE=10", now, None, dt("2027-01-01 13:10:00")),
    ]
    ok = 0
    for rr, t0, vf, exp in cases:
        got = compute_next(parse_rrule(rr), t0, vf)
        assert got == exp, "FAIL %s got=%s exp=%s" % (rr, fmt(got), fmt(exp))
        ok += 1
    # HOURLY: 与 App 一致 —— 以 now 为基准 + interval 小时（不看 BYMINUTE）
    got = compute_next(parse_rrule("FREQ=HOURLY;INTERVAL=4;BYMINUTE=30"), now, None)
    assert got == now + 4 * HOUR_MS, "HOURLY FAIL"
    ok += 1
    print("selftest PASS %d/%d" % (ok, ok + 0))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=r"C:\Users\hezheng\.workbuddy\workbuddy.db")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--restore", default="", help="从备份 JSON 只恢复 next_run_at")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--backup", default="")
    ap.add_argument("--now", type=int, default=0, help="测试用：指定 now(ms)")
    a = ap.parse_args()

    if a.selftest:
        return selftest()

    t = a.now or now_ms()
    con = sqlite3.connect(a.db, timeout=30)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    if a.restore:
        data = json.load(open(a.restore, encoding="utf-8"))
        n = 0
        cur.execute("BEGIN IMMEDIATE")
        for row in data.get("rows", []):
            n += cur.execute("update automations set next_run_at=? where id=?",
                             (row.get("next_run_at"), row["id"])).rowcount
        con.commit()
        print("restored next_run_at for %d row(s) from %s" % (n, a.restore))
        verify(cur, t)
        con.close()
        return 0

    if a.verify:
        bad, stale = verify(cur, t)
        con.close()
        return 0 if not bad else 1

    rows, busy = read_rows(cur, t)
    plan = []
    skipped = []
    for r in rows:
        ms, kind = parse_ts(r["next_run_at"])
        if kind == "int" and ms is not None:
            continue  # 只修非整数行
        if r["id"] in busy:
            skipped.append((r["name"], "有 IN_PROGRESS/QUEUED 运行"))
            continue
        nxt, why = next_for_row(r, t)
        if nxt is None:
            skipped.append((r["name"], why))
            continue
        plan.append((r, nxt, why, r["next_run_at"]))

    print("now=%s  ACTIVE=%d  待修(非整数)=%d  跳过=%d"
          % (fmt(t), len(rows), len(plan), len(skipped)))
    for name, why in skipped:
        print("  跳过: %-44s %s" % ((name or "")[:44], why))
    for r, nxt, why, old in sorted(plan, key=lambda x: x[1]):
        print("  %-44s %-20s -> %-20s (%s)" % ((r["name"] or "")[:44], str(old)[:20], fmt(nxt), why))

    if not a.apply:
        print("\n[dry-run] 未写库。加 --apply 执行。")
        con.close()
        return 0

    if not plan:
        print("没有需要修的行。")
        verify(cur, t)
        con.close()
        return 0

    backup = a.backup or os.path.join(
        r"C:\Users\hezheng\.workbuddy\backups",
        "automations_next_run_text_%s.json" % datetime.datetime.now(TZ).strftime("%Y%m%d_%H%M%S"))
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    cols = [d[1] for d in cur.execute("PRAGMA table_info(automations)")]
    cur.execute("select * from automations where id in (%s)" % ",".join("?" * len(plan)),
                [p[0]["id"] for p in plan])
    snap = [dict(zip(cols, row)) for row in cur.fetchall()]
    with open(backup, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"created_at": fmt(t), "db": a.db, "rows": snap}, f, ensure_ascii=False, indent=1)
    print("备份 %d 行 -> %s (%d B)" % (len(snap), backup, os.path.getsize(backup)))

    changed = 0
    try:
        cur.execute("BEGIN IMMEDIATE")
        for r, nxt, why, old in plan:
            n = cur.execute(
                "update automations set next_run_at=? where id=? and typeof(next_run_at)<>'integer'",
                (int(nxt), r["id"])).rowcount
            changed += n
        con.commit()
    except Exception:
        con.rollback()
        raise

    print("UPDATE 行数=%d" % changed)
    # 回读逐行校验
    bad = 0
    for r, nxt, why, old in plan:
        v = cur.execute("select next_run_at from automations where id=?", (r["id"],)).fetchone()[0]
        if v != int(nxt):
            bad += 1
            print("  回读不符: %s got=%r want=%r" % (r["name"], v, nxt))
    print("回读一致=%d 不符=%d" % (len(plan) - bad, bad))
    verify(cur, t)
    con.close()
    return 0 if bad == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
