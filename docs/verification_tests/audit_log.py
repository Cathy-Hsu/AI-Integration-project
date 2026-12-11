# 逐筆稽核 s1_log.jsonl：用程式重算 AI 的排程和檢查結果，找出每一類缺陷的真實實例（不呼叫 LLM）
import collections
import datetime as dt
import json
import re
import sys

LOG = sys.argv[1]  # 用法：python audit_log.py ../../task_planner_s1/s1_log.jsonl audit_results.json
OUT = sys.argv[2]
rows = [json.loads(l) for l in open(LOG, encoding="utf-8")]
for i, r in enumerate(rows):
    r["_n"] = i + 1


def D(s):
    return dt.date.fromisoformat(s)


def mins(t):
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def reply_json(r):
    raw = r.get("raw_reply") or ""
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def today_of(p):
    m = re.search(r"今天(?:是|：)\s*(\d{4}-\d\d-\d\d)", p)
    return D(m.group(1)) if m else None


found = collections.defaultdict(list)


def add(cat, r, detail):
    found[cat].append({"n": r["_n"], "time": r["time"], "model": r["model"], "feature": r.get("feature"), "detail": detail})


# ---------- 排程（新版：有空檔與起訖時間）----------
TASK_A = re.compile(r"^- \[(t\d+)\] (.+?)：剩 ([\d.]+) 小時，截止 (\d{4}-\d\d-\d\d)(.*)$")
DAY_A = re.compile(r"^- (\d{4}-\d\d-\d\d)\((.)\)：(.*)$")

# ---------- 排程（舊版：只有時數）----------
TASK_B = re.compile(r"^\s*- (?:子任務 )?\[(t\d+)\] (.+?)（.+?）截止 (\d{4}-\d\d-\d\d)，預估 ([\d.]+) 小時(.*)$")


def deps_of(rest):
    m = re.search(r"要先完成 (.+)$", rest)
    return re.findall(r"\[(t\d+)\]", m.group(1)) if m else []


PARENTS = set()


def check_plan(r, today, tasks, days, data, cap_task, fmt):
    """tasks: id -> {title,hours,due,deps}; days: date -> {max, free:[(s,e)] or None, usable}"""
    if not isinstance(data, dict) or not isinstance(data.get("days"), list):
        add("plan_bad_format", r, "回覆不是 {days:[...]}")
        return
    want = set(days)
    got = {}
    for d in data["days"]:
        try:
            ds = d["date"]
            D(ds)
        except Exception:
            add("plan_bad_format", r, f"日期格式錯誤 {d.get('date')!r}")
            continue
        got.setdefault(ds, []).extend(d.get("items") or [])
    extra = sorted(set(got) - want)
    extra_items = [ds for ds in extra if got[ds]]
    if extra_items:
        add("plan_off_range", r, f"要求 {min(want)}~{max(want)}，AI 卻在範圍外的 {', '.join(extra_items)} 排了工作")
    per_task = collections.Counter()
    first_slot, last_slot = {}, {}
    any_item = False
    for ds, items in got.items():
        day = days.get(ds)
        day_total = 0
        per_task_day = collections.Counter()
        spans = []
        for it in items:
            tid = it.get("task_id")
            if fmt == "A":
                try:
                    s, e = mins(it["start"]), mins(it["end"])
                except Exception:
                    add("plan_bad_format", r, f"{ds} 時段格式錯誤 {it}")
                    continue
                h = (e - s) / 60
                if h <= 0:
                    add("plan_bad_time", r, f"{ds} {it.get('start')}-{it.get('end')} 結束不晚於開始")
                    continue
                spans.append((s, e, tid))
                key = (ds, s)
            else:
                h = float(it.get("hours") or 0)
                key = (ds, 0)
            any_item = True
            if tid in PARENTS:
                continue
            if tid not in tasks:
                add("plan_unknown_task", r, f"{ds} 排了清單上沒有（或不該排）的工作 {tid}")
                continue
            if ds not in want:
                continue
            day_total += h
            per_task[tid] += h
            per_task_day[tid] += h
            first_slot[tid] = min(first_slot.get(tid, key), key)
            last_slot[tid] = max(last_slot.get(tid, key), key)
            if D(ds) < today:
                add("plan_past_date", r, f"今天 {today}，卻把 {tid}「{tasks[tid]['title']}」排在已經過去的 {ds}")
            elif D(ds) > D(tasks[tid]["due"]) and D(tasks[tid]["due"]) >= today and not tasks[tid].get("overdue"):
                add("plan_after_due", r, f"{tid}「{tasks[tid]['title']}」截止 {tasks[tid]['due']}，卻排在 {ds}")
            if day and fmt == "A" and day["free"] is not None:
                if not any(fs <= s and e <= fe for fs, fe in day["free"]):
                    add("plan_outside_free", r, f"{ds} {it['start']}-{it['end']} {tid} 不在空檔 {day['free_txt']} 內")
        if ds in want and day and day["usable"]:
            if day_total > day["max"] + 1e-6:
                add("plan_day_over", r, f"{ds} 最多 {day['max']} 小時，AI 排了 {day_total:g} 小時")
            for tid, h in per_task_day.items():
                if h > cap_task + 1e-6:
                    add("plan_task_day_over", r, f"{ds} {tid}「{tasks[tid]['title']}」一天排 {h:g} 小時（上限 {cap_task:g}）")
            spans.sort()
            for a, b in zip(spans, spans[1:]):
                if b[0] < a[1]:
                    add("plan_overlap", r, f"{ds} 兩段重疊：{a[2]} 和 {b[2]}")
    for tid, h in per_task.items():
        if h > tasks[tid]["hours"] + 1e-6:
            add("plan_over_hours", r, f"{tid}「{tasks[tid]['title']}」只剩 {tasks[tid]['hours']:g} 小時，這週卻排了 {h:g} 小時")
    for tid, t in tasks.items():
        if tid not in first_slot:
            continue
        for dep in t["deps"]:
            if dep in tasks and dep in last_slot and first_slot[tid] < last_slot[dep]:
                add("plan_dep_order", r, f"{tid}「{t['title']}」要先完成 {dep}，卻排在 {dep} 最後一段之前")
    # 整週空白：有工作、有可用日、而且截止日不早於第一個可用日
    usable = sorted(ds for ds, d in days.items() if d["usable"] and d["max"] > 0)
    pending = [tid for tid, t in tasks.items() if t["hours"] > 0 and usable]
    if not any_item and pending:
        add("plan_empty_week", r, f"今天 {today}；{len(pending)} 件工作待排（{', '.join(tasks[t]['title'] for t in pending[:3])}…），可用日 {len(usable)} 天，AI 整週空白")
    # 排不下（F9）：截止日在這 7 天內、需要時數 > 截止前可用量
    for tid, t in tasks.items():
        due = D(t["due"])
        cap = sum(min(days[ds]["max"], cap_task) for ds in usable if D(ds) <= due)
        if usable and D(usable[0]) <= due <= D(max(want)) and t["hours"] > cap + 1e-6:
            warns = data.get("warnings") or []
            got_h = per_task.get(tid, 0)
            add("plan_infeasible", r, f"{tid}「{t['title']}」剩 {t['hours']:g} 小時，截止 {t['due']} 前最多只能排 {cap:g} 小時；AI 排了 {got_h:g} 小時，warnings={'有' if warns else '空'}")


for r in rows:
    if r.get("feature") != "weekly_plan" or r.get("parse_error"):
        continue
    p = r["prompt"]
    today = today_of(p)
    data = reply_json(r)
    if "排進這 7 天的空檔" in p:
        tasks, days = {}, {}
        for l in p.splitlines():
            m = TASK_A.match(l)
            if m:
                tasks[m.group(1)] = {"title": m.group(2).split(" › ")[-1], "hours": float(m.group(3)), "due": m.group(4), "deps": deps_of(m.group(5)), "overdue": "已逾期" in m.group(5)}
                continue
            m = DAY_A.match(l)
            if m:
                txt = m.group(3)
                mm = re.match(r"最多 ([\d.]+) 小時；空檔 (.*)$", txt)
                if mm:
                    free = [tuple(mins(x) for x in s.split("-")) for s in mm.group(2).split("、") if "-" in s]
                    days[m.group(1)] = {"max": float(mm.group(1)), "free": free, "free_txt": mm.group(2), "usable": True}
                else:
                    days[m.group(1)] = {"max": 0, "free": [], "free_txt": txt, "usable": False}
        PARENTS.clear()
        cap = float(re.search(r"同一個工作每天最多 ([\d.]+) 小時", p).group(1)) if "同一個工作每天最多" in p else 3
        check_plan(r, today, tasks, days, data, cap, "A")
    elif "days 陣列要剛好 7 項" in p:
        tasks, parents = {}, set()
        for l in p.splitlines():
            m = TASK_B.match(l)
            if m and "已完成" not in m.group(5):
                tasks[m.group(1)] = {"title": m.group(2), "hours": float(m.group(4)), "due": m.group(3), "deps": deps_of(m.group(5)), "sub": l.strip().startswith("- 子任務")}
        # 有子任務的上層任務不該直接排
        lines = p.splitlines()
        for i, l in enumerate(lines):
            m = TASK_B.match(l)
            if m and not l.strip().startswith("- 子任務") and i + 1 < len(lines) and "子任務" in lines[i + 1]:
                parents.add(m.group(1))
        wk = re.search(r"平日 ([\d.]+) 小時、週末 ([\d.]+) 小時；同一任務每天最多 ([\d.]+) 小時", p)
        wd_h, we_h, cap = float(wk.group(1)), float(wk.group(2)), float(wk.group(3))
        req = re.findall(r"(\d{4}-\d\d-\d\d)\(星期(.)\)", p.split("請排出")[-1])
        days = {}
        for ds, w in req:
            past = D(ds) < today
            days[ds] = {"max": 0 if past else (we_h if w in "六日" else wd_h), "free": None, "usable": not past}
        # 活動考試會扣時數 → 只拿來放寬上限比較麻煩，這裡不扣（只會少報超量，不會多報）
        if isinstance(data, dict):
            for d in data.get("days") or []:
                for it in d.get("items") or []:
                    if it.get("task_id") in parents:
                        add("plan_parent_scheduled", r, f"{d.get('date')} 直接排了上層任務 {it['task_id']}「{tasks[it['task_id']]['title']}」，沒有用它的子任務")
        for pid in parents:
            tasks.pop(pid, None)
        PARENTS.clear()
        PARENTS.update(parents)
        check_plan(r, today, tasks, days, data, cap, "B")

# ---------- 檢查 ----------
SLOT = re.compile(r"^- (\d{4}-\d\d-\d\d) (\d\d:\d\d)-(\d\d:\d\d) \[(t\d+)\]")
CLS = re.compile(r"^- \[(c\d+)\] 每週(.) (\d\d:\d\d)-(\d\d:\d\d) (.+)$")
EVT = re.compile(r"^- \[(e\d+)\] (\d{4}-\d\d-\d\d) (\d\d:\d\d)-(\d\d:\d\d) (.+)$")
TASK_C = re.compile(r"^\s*- (?:子任務 )?\[(t\d+)\] (.+?)（.+?）截止 (\d{4}-\d\d-\d\d)，預估 ([\d.]+) 小時(.*)$")
WD = "一二三四五六日"

check_sets = collections.defaultdict(list)
for r in rows:
    if r.get("feature") != "check" or r.get("parse_error"):
        continue
    p = r["prompt"]
    data = reply_json(r) or {}
    issues = data.get("issues") or []
    check_sets[p.split("請回答")[0]].append((r, issues))
    if r["model"].startswith("@cf"):
        found["_check_all"].append(r["_n"])
        if not issues:
            found["_check_all_empty"].append(r["_n"])
    classes, events, tasks, slots = [], [], {}, []
    for l in p.splitlines():
        if m := CLS.match(l):
            classes.append((m.group(1), WD.index(m.group(2)), mins(m.group(3)), mins(m.group(4)) or 24 * 60, m.group(5)))
        elif m := EVT.match(l):
            events.append((m.group(1), m.group(2), mins(m.group(3)), mins(m.group(4)) or 24 * 60, m.group(5)))
        elif m := TASK_C.match(l):
            tasks[m.group(1)] = {"title": m.group(2), "due": m.group(3), "deps": deps_of(m.group(5)), "done": "已完成" in m.group(5)}
        elif m := SLOT.match(l):
            slots.append((m.group(1), mins(m.group(2)), mins(m.group(3)), m.group(4)))
    today = today_of(p)
    wk = re.search(r"平日 ([\d.]+) 小時、週末 ([\d.]+) 小時；同一任務每天最多 ([\d.]+) 小時", p)
    truth = []
    for ds, s, e, tid in slots:
        wd = D(ds).weekday()
        for cid, cw, cs, ce, ct in classes:
            if cw == wd and s < ce and cs < e:
                truth.append(("conflict", f"{ds} {tid} 和 {ct} 重疊"))
        for eid, ed, es, ee, et in events:
            if ed == ds and s < ee and es < e:
                truth.append(("conflict", f"{ds} {tid} 和 {et} 重疊"))
        if tid in tasks and D(ds) > D(tasks[tid]["due"]):
            truth.append(("deadline", f"{tid} 截止 {tasks[tid]['due']} 卻排在 {ds}"))
    for tid, t in tasks.items():
        if not t["done"] and D(t["due"]) < today:
            truth.append(("deadline", f"{tid}「{t['title']}」截止 {t['due']} 已過但未完成"))
    for ds in sorted({x[0] for x in slots}):
        tot = sum((e - s) / 60 for d, s, e, _ in slots if d == ds)
        lim = float(wk.group(2) if D(ds).weekday() >= 5 else wk.group(1))
        if tot > lim + 1e-6:
            truth.append(("overload", f"{ds} 排 {tot:g} 小時 > {lim:g}"))
    firsts = {}
    for ds, s, e, tid in slots:
        firsts.setdefault(tid, (ds, s))
    for tid, t in tasks.items():
        for dep in t["deps"]:
            if tid in firsts and dep in tasks and not tasks[dep]["done"]:
                dep_slots = [(d, s) for d, s, e, x in slots if x == dep]
                if not dep_slots or firsts[tid] < max(dep_slots):
                    truth.append(("dependency", f"{tid} 要先完成 {dep}，但 {dep} {'這週沒排' if not dep_slots else '排在後面'}"))
    if truth and not issues:
        add("check_missed_all", r, f"程式找到 {len(truth)} 個問題，AI 回 issues=[]：" + "；".join(f"{c}:{x}" for c, x in truth[:4]))
    elif truth:
        cats = {c for c, _ in truth}
        miss = cats - {i.get("category") for i in issues}
        if miss:
            add("check_missed_some", r, f"漏掉類別 {sorted(miss)}：" + "；".join(f"{c}:{x}" for c, x in truth if c in miss)[:300])
    conf_ids = set()
    for ds, s, e, tid in slots:
        wd = D(ds).weekday()
        for cid, cw, cs, ce, ct in classes:
            if cw == wd and s < ce and cs < e:
                conf_ids |= {tid, cid}
        for eid, ed, es, ee, et in events:
            if ed == ds and s < ee and es < e:
                conf_ids |= {tid, eid}
    for eid, ed, es, ee, et in events:
        for cid, cw, cs, ce, ct in classes:
            if D(ed).weekday() == cw and es < ce and cs < ee:
                conf_ids |= {eid, cid}
        for x in events:
            if x[0] != eid and x[1] == ed and es < x[3] and x[2] < ee:
                conf_ids |= {eid, x[0]}
    for a in slots:
        for b in slots:
            if a is not b and a[0] == b[0] and a[1] < b[2] and b[1] < a[2]:
                conf_ids |= {a[3], b[3]}
    for i in issues:
        if i.get("category") == "conflict" and i.get("task_id") not in conf_ids:
            found["_conflict_claims"].append({"n": r["_n"], "model": r["model"], "task_id": i.get("task_id"), "msg": i.get("message")})
    if r["model"].startswith("@cf"):
        found["_check_total"].append(r["_n"])
        if not issues:
            found["_check_empty"].append(r["_n"])

# 同一份資料檢查多次 → 嚴重度飄移
for ctx, lst in check_sets.items():
    if len(lst) < 2:
        continue
    by = collections.defaultdict(set)
    for r, issues in lst:
        for i in issues:
            by[(i.get("category"), i.get("task_id"))].add(i.get("level"))
    counts = [len(x) for _, x in lst]
    drift = {k: v for k, v in by.items() if len(v) > 1}
    r0 = lst[0][0]
    if drift:
        add("check_severity_drift", r0, f"同一份資料檢查 {len(lst)} 次（#{', #'.join(str(r['_n']) for r, _ in lst)}）：" + "；".join(f"{k[0]}/{k[1]} 等級={sorted(v)}" for k, v in drift.items()))
    if len(set(counts)) > 1:
        add("check_count_drift", r0, f"同一份資料檢查 {len(lst)} 次，問題數 {counts}")

# ---------- 拆解 ----------
for r in rows:
    if r.get("feature") != "breakdown" or r.get("parse_error"):
        continue
    p = r["prompt"]
    today = today_of(p)
    m = re.search(r"請把任務 \[(t\d+)\]「(.+?)」（.+?，截止 (\d{4}-\d\d-\d\d)，預估 ([\d.]+) 小時", p)
    if not m:
        continue
    due, hours = D(m.group(3)), float(m.group(4))
    steps = (reply_json(r) or {}).get("steps") or []
    tot = sum(float(s.get("hours") or 0) for s in steps)
    if hours and abs(tot - hours) > 0.01:
        add("break_hours_mismatch", r, f"「{m.group(2)}」預估 {hours:g} 小時，拆出來的步驟合計 {tot:g} 小時")
    for k, s in enumerate(steps):
        try:
            sd = D(s.get("due"))
        except Exception:
            add("break_bad_date", r, f"步驟 {s.get('title')} 日期 {s.get('due')!r}")
            continue
        if sd < today:
            add("break_past_due", r, f"今天 {today}，步驟「{s.get('title')}」的日期 {sd} 已過去（上層截止 {due}）")
        elif sd > due:
            add("break_after_parent", r, f"步驟「{s.get('title')}」{sd} 晚於上層截止 {due}")
        for j in s.get("depends_on") or []:
            if not isinstance(j, int) or j >= k:
                add("break_bad_dep", r, f"步驟 {k}「{s.get('title')}」依賴 {j}（只能依賴前面的步驟）")

# ---------- 呼叫失敗、模擬日期 ----------
for r in rows:
    pe = str(r.get("parse_error") or "")
    if "429" in pe or "額度" in pe:
        add("api_rate_limit", r, pe[:60])
    p = r.get("prompt") or ""
    t = today_of(p)
    if t and t != D(r["time"][:10]) and r.get("feature") not in ("check_test_old", "check_test_new"):
        add("sim_date", r, f"真實日期 {r['time'][:10]}，prompt 裡的今天 {t}")

json.dump(found, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("weekly_plan calls:", sum(1 for r in rows if r.get("feature") == "weekly_plan" and not r.get("parse_error")))
for k, v in sorted(found.items()):
    ns = {x["n"] if isinstance(x, dict) else x for x in v}
    print(f"{k:28s} {len(v):4d} 次，涉及 {len(ns)} 筆呼叫")
