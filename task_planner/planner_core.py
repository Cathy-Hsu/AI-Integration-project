"""Planning core: breakdown templates, scheduling and checks.

Pure functions over plain dicts (no I/O) so the MCP server and tests share one logic.
Hours are scheduled in half-hour units to avoid float drift.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

KINDS = {"report": "報告", "exam": "考試", "event": "活動", "other": "其他"}
DEFAULT_HOURS = {"report": 12, "exam": 10, "event": 4, "other": 6}
DEFAULT_SETTINGS = {"today": None, "weekday_hours": 3.0, "weekend_hours": 5.0,
                    "max_task_hours_per_day": 3.0, "blocked_dates": []}
TEMPLATES = {
    "report": [("確認題目與評分標準", 0.08), ("蒐集與閱讀資料", 0.25), ("整理大綱", 0.12),
               ("撰寫初稿", 0.30), ("修改與潤飾", 0.17), ("格式檢查與繳交", 0.08)],
    "exam": [("整理考試範圍與重點", 0.10), ("複習章節內容", 0.40), ("練習題與考古題", 0.30),
             ("錯題回顧", 0.12), ("考前總複習", 0.08)],
    "event": [("確認時間地點與分工", 0.20), ("準備物品與資料", 0.45), ("彩排與最終確認", 0.35)],
    "other": [("規劃與確認需求", 0.25), ("執行主要工作", 0.55), ("檢查與收尾", 0.20)],
}
HORIZON_DAYS = 180
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# ---------- small helpers ----------

def parse_date(value: str) -> date:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise ValueError(f"日期格式需為 YYYY-MM-DD：{value!r}")
    return date.fromisoformat(value)


def check_time(value: str) -> str:
    if value and not TIME_RE.match(value):
        raise ValueError(f"時間格式需為 HH:MM：{value!r}")
    return value


def minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def get_today(settings: dict[str, Any]) -> date:
    return parse_date(settings["today"]) if settings.get("today") else date.today()


def to_units(hours: float) -> int:
    return max(0, round(float(hours) * 2))


def children_map(tasks: list[dict]) -> dict[str, list[str]]:
    kids: dict[str, list[str]] = defaultdict(list)
    for t in tasks:
        if t.get("parent"):
            kids[t["parent"]].append(t["id"])
    return kids


def effective_due(t: dict, by_id: dict[str, dict]) -> str | None:
    seen = set()
    while t and t["id"] not in seen:
        if t.get("due"):
            return t["due"]
        seen.add(t["id"])
        t = by_id.get(t.get("parent") or "")
    return None


def is_appointment(t: dict) -> bool:
    return bool(t.get("due") and t.get("start_time") and t.get("end_time")) and not t.get("done")


def appointment_hours(t: dict) -> float:
    return max(0, minutes(t["end_time"]) - minutes(t["start_time"])) / 60


def is_work(t: dict, kids: dict[str, list[str]]) -> bool:
    return (not kids.get(t["id"]) and t.get("kind") != "event"
            and not t.get("done") and float(t.get("hours") or 0) > 0)


def leaf_ids(tid: str, kids: dict[str, list[str]], seen: set[str] | None = None) -> list[str]:
    seen = seen if seen is not None else set()
    if tid in seen:
        return []
    seen.add(tid)
    if not kids.get(tid):
        return [tid]
    return [leaf for k in kids[tid] for leaf in leaf_ids(k, kids, seen)]


def prerequisites(t: dict, by_id: dict[str, dict], kids: dict[str, list[str]]) -> set[str]:
    """Leaf tasks that must finish first: own deps plus deps inherited from ancestors."""
    result: set[str] = set()
    node, seen = t, set()
    while node and node["id"] not in seen:
        seen.add(node["id"])
        for dep in node.get("depends_on", []):
            if dep in by_id:
                result.update(leaf_ids(dep, kids))
        node = by_id.get(node.get("parent") or "")
    result.discard(t["id"])
    return result


def capacity_hours(day: date, settings: dict, appt_hours: dict[str, float]) -> float:
    iso = day.isoformat()
    if iso in settings.get("blocked_dates", []):
        return 0.0
    base = settings["weekend_hours"] if day.weekday() >= 5 else settings["weekday_hours"]
    return max(0.0, float(base) - appt_hours.get(iso, 0.0))


# ---------- breakdown ----------

def propose_breakdown(task: dict, settings: dict, steps: list[dict] | None = None) -> list[dict]:
    """Return subtasks with milestone due dates spread between today and the task's due date."""
    total = float(task.get("hours") or 0) or DEFAULT_HOURS.get(task.get("kind", "other"), 6)
    rows: list[dict] = []
    if steps:
        for i, s in enumerate(steps[:10]):
            title = str(s.get("title", "")).strip()[:40]
            if not title:
                continue
            try:
                hours = min(40.0, max(0.5, round(float(s.get("hours") or 1) * 2) / 2))
            except (TypeError, ValueError):
                hours = 1.0
            deps = s.get("depends_on")
            deps = [int(d) for d in deps if isinstance(d, (int, float)) and 0 <= int(d) < i] \
                if isinstance(deps, list) else ([i - 1] if i else [])
            rows.append({"title": title, "hours": hours, "depends_on": deps})
    if not rows:
        for i, (title, frac) in enumerate(TEMPLATES.get(task.get("kind", "other"), TEMPLATES["other"])):
            rows.append({"title": title, "hours": max(0.5, round(total * frac * 2) / 2),
                         "depends_on": [i - 1] if i else []})

    today = get_today(settings)
    end = parse_date(task["due"]) if task.get("due") else today + timedelta(days=14)
    if task.get("kind") in ("event", "exam") and end > today:
        end -= timedelta(days=1)  # prep should be done the day before
    span = max(0, (end - today).days)
    grand = sum(r["hours"] for r in rows)
    cum = 0.0
    for r in rows:
        cum += r["hours"]
        r["due"] = (today + timedelta(days=math.ceil(span * cum / grand))).isoformat() if end >= today \
            else end.isoformat()
    rows[-1]["due"] = max(end, today).isoformat() if end >= today else end.isoformat()
    return rows


# ---------- scheduling ----------

def build_schedule(tasks: list[dict], settings: dict) -> dict[str, Any]:
    """Greedy earliest-deadline-first scheduler that respects dependencies and daily capacity."""
    today = get_today(settings)
    by_id = {t["id"]: t for t in tasks}
    kids = children_map(tasks)
    order = {t["id"]: i for i, t in enumerate(tasks)}
    appt: dict[str, float] = defaultdict(float)
    for t in tasks:
        if is_appointment(t):
            appt[t["due"]] += appointment_hours(t)

    work = [t for t in tasks if is_work(t, kids)]
    remaining = {t["id"]: to_units(t["hours"]) for t in work}
    pre = {t["id"]: {p for p in prerequisites(t, by_id, kids) if p in remaining} for t in work}
    far = date.max.isoformat()
    latest = {t["id"]: effective_due(t, by_id) or far for t in work}
    for _ in range(len(work)):  # a prerequisite inherits the tightest deadline of its dependents
        changed = False
        for tid, ps in pre.items():
            for p in ps:
                if latest[tid] < latest[p]:
                    latest[p], changed = latest[tid], True
        if not changed:
            break

    per_task_cap = max(1, to_units(settings.get("max_task_hours_per_day", 3)))
    finish: dict[str, str] = {}
    allocations: list[dict] = []
    for offset in range(HORIZON_DAYS):
        if all(r == 0 for r in remaining.values()):
            break
        day = today + timedelta(days=offset)
        iso = day.isoformat()
        cap = to_units(capacity_hours(day, settings, appt))
        used: dict[str, int] = defaultdict(int)
        while cap > 0:
            ready = [tid for tid, r in remaining.items()
                     if r > 0 and used[tid] < per_task_cap and all(p in finish for p in pre[tid])]
            if not ready:
                break
            pick = min(ready, key=lambda tid: (latest[tid], order[tid]))
            amount = min(cap, remaining[pick], per_task_cap - used[pick])
            remaining[pick] -= amount
            cap -= amount
            used[pick] += amount
            if remaining[pick] == 0:
                finish[pick] = iso
        allocations += [{"date": iso, "task_id": tid, "hours": u / 2} for tid, u in used.items() if u]

    for t in tasks:  # a parent finishes when its last leaf finishes
        leaves = [leaf for leaf in leaf_ids(t["id"], kids) if leaf in remaining]
        if kids.get(t["id"]) and leaves and all(leaf in finish for leaf in leaves):
            finish[t["id"]] = max(finish[leaf] for leaf in leaves)

    marks = [today] + [parse_date(a["date"]) for a in allocations] + \
        [parse_date(t["due"]) for t in tasks if t.get("due")]
    start = today - timedelta(days=today.weekday() + 28)
    end = max(marks) + timedelta(days=42)
    days = {}
    d = start
    while d <= end:
        days[d.isoformat()] = {"capacity": capacity_hours(d, settings, {}),
                               "free": capacity_hours(d, settings, appt),
                               "blocked": d.isoformat() in settings.get("blocked_dates", [])}
        d += timedelta(days=1)
    return {"today": today.isoformat(), "allocations": allocations, "finish": finish,
            "unscheduled": [tid for tid, r in remaining.items() if r > 0],
            "remaining_hours": {tid: r / 2 for tid, r in remaining.items() if r > 0},
            "latest": {k: v for k, v in latest.items() if v != far}, "days": days}


def weekly_plan(tasks: list[dict], schedule: dict, week_start: date) -> list[dict]:
    by_id = {t["id"]: t for t in tasks}
    out = []
    for i in range(7):
        iso = (week_start + timedelta(days=i)).isoformat()
        if iso < schedule["today"]:
            continue
        out.append({
            "date": iso,
            "free_hours": schedule["days"].get(iso, {}).get("free"),
            "work": [{"task": by_id[a["task_id"]]["title"], "hours": a["hours"]}
                     for a in schedule["allocations"] if a["date"] == iso],
            "appointments": [f'{t["start_time"]}-{t["end_time"]} {t["title"]}'
                             for t in tasks if is_appointment(t) and t["due"] == iso],
            "deadlines": [t["title"] for t in tasks if t.get("due") == iso and not t.get("done")],
        })
    return out


# ---------- checks ----------

def _issue(level: str, category: str, task_id: str | None, message: str) -> dict:
    return {"level": level, "category": category, "task_id": task_id, "message": message}


def check_deadlines(tasks: list[dict], settings: dict, schedule: dict) -> list[dict]:
    today = get_today(settings)
    by_id = {t["id"]: t for t in tasks}
    issues = []
    for t in tasks:
        if t.get("done"):
            continue
        name, due = f"「{t['title']}」", effective_due(t, by_id)
        if not due:
            issues.append(_issue("info", "deadline", t["id"], f"{name}尚未設定截止日，排程會放在最後。"))
            continue
        left = (parse_date(due) - today).days
        if left < 0:
            issues.append(_issue("error", "deadline", t["id"], f"{name}已逾期 {-left} 天（{due}）。"))
        elif left <= 3 and not t.get("parent"):
            issues.append(_issue("warn", "deadline", t["id"],
                                 f"{name}{'今天' if left == 0 else f'剩 {left} 天'}就截止（{due}）。"))
        fin = schedule["finish"].get(t["id"])
        is_sub = bool(t.get("parent"))
        if t["id"] in schedule["unscheduled"]:
            issues.append(_issue("error", "deadline", t["id"],
                                 f"{name}還有 {schedule['remaining_hours'][t['id']]} 小時在 {HORIZON_DAYS} 天內排不進去，"
                                 "請增加每日時數或檢查依賴。"))
        elif fin and fin > due and left >= 0:
            issues.append(_issue("warn" if is_sub else "error", "deadline", t["id"],
                                 f"{name}預計 {fin} 才完成，晚於截止日 {due}。"))
        elif fin and fin == due and not is_sub and t.get("kind") != "event":
            issues.append(_issue("warn", "deadline", t["id"], f"{name}要到截止當天才完成，幾乎沒有緩衝。"))
        parent = by_id.get(t.get("parent") or "")
        if parent and t.get("due") and parent.get("due") and t["due"] > parent["due"]:
            issues.append(_issue("warn", "deadline", t["id"],
                                 f"{name}的截止日 {t['due']} 晚於上層任務「{parent['title']}」({parent['due']})。"))
    return issues


def find_cycles(tasks: list[dict]) -> list[list[str]]:
    graph = {t["id"]: [d for d in t.get("depends_on", []) if d != t["id"]] for t in tasks}
    color, stack, cycles = {}, [], []

    def visit(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if color.get(nxt) == 1:
                cycles.append(stack[stack.index(nxt):] + [nxt])
            elif not color.get(nxt):
                visit(nxt)
        stack.pop()
        color[node] = 2

    for tid in graph:
        if not color.get(tid):
            visit(tid)
    return cycles


def check_dependencies(tasks: list[dict], settings: dict, schedule: dict) -> list[dict]:
    by_id = {t["id"]: t for t in tasks}
    issues = []
    for t in tasks:
        name = f"「{t['title']}」"
        for dep in t.get("depends_on", []):
            if dep == t["id"]:
                issues.append(_issue("error", "dependency", t["id"], f"{name}不能依賴自己。"))
                continue
            other = by_id.get(dep)
            if not other:
                issues.append(_issue("error", "dependency", t["id"], f"{name}依賴的任務 {dep} 不存在。"))
                continue
            own_due, dep_due = effective_due(t, by_id), effective_due(other, by_id)
            if own_due and dep_due and dep_due > own_due and not other.get("done"):
                issues.append(_issue("warn", "dependency", t["id"],
                                     f"前置任務「{other['title']}」截止 {dep_due}，比{name}({own_due}) 還晚，順序可能顛倒。"))
            if t.get("done") and not other.get("done"):
                issues.append(_issue("warn", "dependency", t["id"],
                                     f"{name}已完成，但前置任務「{other['title']}」還沒完成。"))
            dep_fin, own_due = schedule["finish"].get(dep), effective_due(t, by_id)
            if dep_fin and own_due and dep_fin >= own_due and not t.get("done") and not t.get("parent"):
                issues.append(_issue("error", "dependency", t["id"],
                                     f"前置任務「{other['title']}」預計 {dep_fin} 才完成，會卡住{name}({own_due})。"))
    for cyc in find_cycles(tasks):
        path = " → ".join(by_id[c]["title"] for c in cyc)
        issues.append(_issue("error", "dependency", cyc[0], f"循環依賴：{path}，這些任務都無法開始。"))
    return issues


def check_conflicts(tasks: list[dict], settings: dict, schedule: dict) -> list[dict]:
    today = get_today(settings)
    by_id = {t["id"]: t for t in tasks}
    blocked = set(settings.get("blocked_dates", []))
    issues = []

    appts = sorted((t for t in tasks if is_appointment(t)), key=lambda t: (t["due"], t["start_time"]))
    for i, a in enumerate(appts):
        for b in appts[i + 1:]:
            if b["due"] != a["due"]:
                break
            if minutes(b["start_time"]) < minutes(a["end_time"]):
                issues.append(_issue("error", "conflict", b["id"],
                                     f"{a['due']} 「{a['title']}」({a['start_time']}-{a['end_time']}) 與"
                                     f"「{b['title']}」({b['start_time']}-{b['end_time']}) 時間重疊。"))
        if a["due"] in blocked:
            issues.append(_issue("warn", "conflict", a["id"], f"「{a['title']}」排在你標記不可用的 {a['due']}。"))

    dues: dict[str, list[dict]] = defaultdict(list)
    for t in tasks:
        if (t.get("due") and not t.get("done") and not t.get("parent") and t.get("kind") != "event"
                and t["due"] >= today.isoformat()):
            dues[t["due"]].append(t)
    for day, items in sorted(dues.items()):
        if len(items) >= 2:
            names = "、".join(f"「{t['title']}」" for t in items)
            issues.append(_issue("warn", "conflict", items[-1]["id"], f"{day} 同時有 {len(items)} 個截止：{names}。"))

    kids = children_map(tasks)
    work = [t for t in tasks if is_work(t, kids)]
    for day in sorted(dues):  # cumulative workload vs. capacity up to each deadline
        need = sum(float(t["hours"]) for t in work if (effective_due(t, by_id) or "9999") <= day)
        have = sum(v["free"] for k, v in schedule["days"].items() if today.isoformat() <= k <= day)
        if need > have + 1e-9:
            issues.append(_issue("error", "conflict", dues[day][0]["id"],
                                 f"到 {day} 前要完成 {need:g} 小時工作，但只有 {have:g} 小時可用（不足 {need - have:g} 小時）。"))
    return issues


def run_checks(tasks: list[dict], settings: dict, schedule: dict) -> list[dict]:
    return (check_deadlines(tasks, settings, schedule) + check_dependencies(tasks, settings, schedule)
            + check_conflicts(tasks, settings, schedule))
