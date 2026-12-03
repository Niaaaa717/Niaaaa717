#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""todo_expiry_watch.py — 待办「时效项」追踪（只读，不改任何生产文件）。

背景：action_todos.py 每次重建 `_action_todos.json` 时只从「当天的候选卡」生成待办，
并给每条未完成项打 `valid_until = trade_date`。上一交易日没执行完的单，在新卡翻页后
不会结转、也不会留下「作废」记录；chain_audit.py 的 A11 只在「已过期且还挂在列表上」
时才 FAIL，剩几小时并不提醒。这个脚本补的就是「剩 N 小时就提醒，不等过期」。

判据（与 action_todos.py 同源）：
  - 只看 status 以「待」开头的待办（「已成交/已取消/作废」等不进告警）；
  - valid_until 的当天 15:00（A 股收盘）之后已无法再执行 → EXEC_WINDOW_CLOSED；
  - valid_until 的当天 16:30（候选卡翻页重建）之后必然失效 → EXPIRED；
  - 距 16:30 不足 N 小时（默认 2h）→ EXPIRING；
  - 没有 valid_until → NO_VALID_UNTIL（追踪缺口，不是通过）。

只读：不写 _action_todos.json、不碰候选卡、不触交易。
退出码：0 无告警；2 有时效告警；1 读不到/参数错。

用法：
  python todo_expiry_watch.py --todos "D:/投资体系交付物/_AppSync/_action_todos.json"
  python todo_expiry_watch.py --json --hours 2 --cutoff 16:30 --exec-cutoff 15:00
  python todo_expiry_watch.py --selftest     # 离线，不读生产文件
"""
import argparse
import datetime as dt
import json
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

TZ = dt.timezone(dt.timedelta(hours=8))
LIVE_PREFIX = "待"


def _parse_hm(s):
    try:
        hh, mm = str(s).strip().split(":")
        h, m = int(hh), int(mm)
    except Exception:
        raise argparse.ArgumentTypeError("时间格式应为 HH:MM，收到 %r" % (s,))
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise argparse.ArgumentTypeError("时间越界：%r" % (s,))
    return h, m


def _load(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _fmt_delta(td):
    sec = int(td.total_seconds())
    sign = "-" if sec < 0 else ""
    sec = abs(sec)
    h, rem = divmod(sec, 3600)
    m = rem // 60
    return "%s%d小时%02d分" % (sign, h, m)


def assess(obj, now, warn_hours, exec_cutoff, card_cutoff):
    """返回 (items, alerts)。items 每条带 state / remaining。"""
    items = []
    alerts = []
    for t in (obj.get("todos") or []):
        status = str(t.get("status") or "")
        if not status.startswith(LIVE_PREFIX):
            continue
        code = str(t.get("code") or "")
        row = {
            "code": code,
            "name": t.get("name") or "",
            "action": t.get("action") or "",
            "shares": t.get("shares"),
            "amount": t.get("amount"),
            "status": status,
            "valid_until": str(t.get("valid_until") or ""),
        }
        vu = row["valid_until"]
        if not vu:
            row["state"] = "NO_VALID_UNTIL"
            row["remaining"] = None
            items.append(row)
            alerts.append(dict(row, message="%s %s %s 没有 valid_until，无法追踪时效" % (
                code, row["name"], row["action"])))
            continue
        try:
            day = dt.date.fromisoformat(vu)
        except Exception:
            row["state"] = "BAD_VALID_UNTIL"
            row["remaining"] = None
            items.append(row)
            alerts.append(dict(row, message="%s valid_until 不可解析：%r" % (code, vu)))
            continue
        exec_dt = dt.datetime.combine(day, dt.time(*exec_cutoff), tzinfo=TZ)
        card_dt = dt.datetime.combine(day, dt.time(*card_cutoff), tzinfo=TZ)
        remain = card_dt - now
        row["remaining_seconds"] = int(remain.total_seconds())
        row["remaining"] = _fmt_delta(remain)
        if now >= card_dt:
            row["state"] = "EXPIRED"
        elif now >= exec_dt:
            row["state"] = "EXEC_WINDOW_CLOSED"
        elif remain <= dt.timedelta(hours=warn_hours):
            row["state"] = "EXPIRING"
        else:
            row["state"] = "OK"
        items.append(row)
        if row["state"] in ("EXPIRED", "EXEC_WINDOW_CLOSED", "EXPIRING"):
            msg = {
                "EXPIRED": "%s %s %s 已过期（valid_until=%s，卡片已于 %s 翻页）" % (
                    code, row["name"], row["action"], vu, card_dt.strftime("%H:%M")),
                "EXEC_WINDOW_CLOSED": "%s %s %s 今天已无法执行（收盘 %s 已过），%s 卡片翻页后作废" % (
                    code, row["name"], row["action"], exec_dt.strftime("%H:%M"),
                    card_dt.strftime("%H:%M")),
                "EXPIRING": "%s %s %s 距 %s 卡片翻页仅剩 %s（valid_until=%s）" % (
                    code, row["name"], row["action"], card_dt.strftime("%H:%M"),
                    row["remaining"], vu),
            }[row["state"]]
            alerts.append(dict(row, message=msg))
    return items, alerts


def _selftest():
    def mk(now_s, valid="2026-12-03", status="待执行", warn=2):
        obj = {"todos": [{"code": "002928", "name": "华夏航空", "action": "买入",
                          "shares": 1500, "amount": 9210.0, "status": status,
                          "valid_until": valid}]}
        now = dt.datetime.fromisoformat(now_s).replace(tzinfo=TZ)
        items = assess(obj, now, warn, (15, 0), (16, 30))[0]
        return items[0]["state"] if items else None

    cases = [
        ("2026-12-03T09:00:00", "OK"),
        ("2026-12-03T14:40:00", "EXPIRING"),
        ("2026-12-03T15:30:00", "EXEC_WINDOW_CLOSED"),
        ("2026-12-03T16:31:00", "EXPIRED"),
        ("2026-12-04T09:00:00", "EXPIRED"),
    ]
    for now_s, want in cases:
        got = mk(now_s)
        assert got == want, "%s: 期望 %s，实际 %s" % (now_s, want, got)

    # 已成交 / 已取消 不告警
    assert mk("2026-12-03T15:30:00", status="已成交") is None
    assert mk("2026-12-03T16:31:00", status="已取消") is None
    # 缺 valid_until 要显影
    obj = {"todos": [{"code": "601600", "name": "中国铝业", "action": "清仓",
                      "status": "待执行"}]}
    items, alerts = assess(obj, dt.datetime(2026, 12, 3, 14, 0, tzinfo=TZ), 2, (15, 0), (16, 30))
    assert items[0]["state"] == "NO_VALID_UNTIL" and len(alerts) == 1
    # 坏日期不崩
    obj = {"todos": [{"code": "x", "status": "待执行", "valid_until": "not-a-date"}]}
    items, alerts = assess(obj, dt.datetime(2026, 12, 3, 14, 0, tzinfo=TZ), 2, (15, 0), (16, 30))
    assert items[0]["state"] == "BAD_VALID_UNTIL" and len(alerts) == 1
    print("selftest: 9/9 PASS")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="待办时效项追踪（只读）")
    ap.add_argument("--todos", default=r"D:/投资体系交付物/_AppSync/_action_todos.json")
    ap.add_argument("--hours", type=float, default=2.0, help="提前多少小时提醒（默认 2）")
    ap.add_argument("--cutoff", type=str, default="16:30", help="卡片翻页/有效期截止 HH:MM")
    ap.add_argument("--exec-cutoff", type=str, default="15:00", help="当日可执行截止 HH:MM")
    ap.add_argument("--now", type=str, default="", help="ISO 时间（测试用，默认取当前 +08:00）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--selftest", action="store_true", help="离线自检")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    try:
        cutoff = _parse_hm(args.cutoff)
        exec_cutoff = _parse_hm(args.exec_cutoff)
    except argparse.ArgumentTypeError as e:
        print("参数错误：%s" % e, file=sys.stderr)
        return 1

    if args.now:
        try:
            now = dt.datetime.fromisoformat(args.now)
            if now.tzinfo is None:
                now = now.replace(tzinfo=TZ)
        except Exception as e:
            print("--now 解析失败：%s" % e, file=sys.stderr)
            return 1
    else:
        now = dt.datetime.now(TZ)

    try:
        obj = _load(args.todos)
    except Exception as e:
        print("读不到 %s：%s" % (args.todos, e), file=sys.stderr)
        return 1

    items, alerts = assess(obj, now, args.hours, exec_cutoff, cutoff)
    verdict = "ALERT" if alerts else "OK"
    if args.json:
        print(json.dumps({
            "checked_at": now.strftime("%Y-%m-%d %H:%M:%S%z"),
            "source": args.todos,
            "trade_date": obj.get("trade_date"),
            "warn_hours": args.hours,
            "cutoff": args.cutoff,
            "exec_cutoff": args.exec_cutoff,
            "live_count": len(items),
            "alerts_count": len(alerts),
            "verdict": verdict,
            "items": items,
            "alerts": alerts,
        }, ensure_ascii=False, indent=2))
    else:
        print("待办时效项追踪 @ %s｜trade_date=%s｜待执行 %d 条｜告警 %d 条" % (
            now.strftime("%Y-%m-%d %H:%M"), obj.get("trade_date"), len(items), len(alerts)))
        for it in items:
            print("  [%s] %s %s %s%s｜valid_until=%s｜%s" % (
                it["state"], it["code"], it["name"], it["action"],
                (" %s 股" % it["shares"]) if it.get("shares") else "",
                it["valid_until"] or "-",
                it["remaining"] if it.get("remaining") else "-"))
        for a in alerts:
            print("  ! %s" % a["message"])
        if not items:
            print("  （没有 status 以「待」开头的待办）")
    return 2 if alerts else 0


if __name__ == "__main__":
    sys.exit(main())
