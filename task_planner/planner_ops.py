"""Bloomly v2 資料修改與試算（純函式，不做 I/O）。

MCP server 的寫入工具和 simulate_change / propose_reschedule 共用這裡的程式：
真的寫入時改 db 本身；試算時改一份深拷貝，再比較前後的檢查結果。
每次寫入後都會重新排讀書時段（plan_sessions）。驗證失敗一律丟 ValueError，由 server 轉成 MCP ToolError。
"""
from __future__ import annotations

import copy
from datetime import date, timedelta
from typing import Any

import planner_core as core

MAX_PARTICIPANTS = 10
MAX_IMPORT = 60
WRITE_ACTIONS = ("add_event", "add_events", "update_event", "delete_event", "add_goal", "update_goal",
                 "delete_goal", "set_goal_stages", "mark_session", "reschedule_missed", "update_settings")


# ---------- 查詢 ----------

def _find(items: list[dict], ref: str, label: str, hint: str) -> dict:
    for x in items:
        if x["id"] == ref:
            return x
    matches = [x for x in items if x["title"] == str(ref).strip()]  # LLM 常直接傳標題
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"找不到{label} {ref}；請先用 {hint} 查詢 id。")


def find_event(data: dict, ref: str) -> dict:
    return _find(data["events"], ref, "行程", "get_calendar")


def find_goal(data: dict, ref: str) -> dict:
    return _find(data["goals"], ref, "目標", "list_goals")


def find_session(data: dict, ref: str) -> dict:
    for s in data["sessions"]:
        if s["id"] == ref:
            return s
    raise ValueError(f"找不到讀書時段 {ref}；請先用 get_today 查詢 id。")


def today(data: dict) -> date:
    return core.get_today(data["settings"])


def analyse(data: dict) -> list[dict]:
    return core.run_checks(data)


def replan(data: dict) -> dict:
    return core.plan_sessions(data)


# ---------- 驗證 ----------

def _new_id(data: dict, prefix: str) -> str:
    key = f"next_{prefix}"
    n = int(data.get(key, 1))
    data[key] = n + 1
    return f"{prefix}{n}"


def _title(value: Any, n: int = 40) -> str:
    text = " ".join(str(value or "").split())[:n]
    if not text:
        raise ValueError("名稱不能是空的。")
    return text


def _priority(value: str) -> str:
    if value not in core.PRIORITIES:
        raise ValueError(f"priority 必須是 {list(core.PRIORITIES)}")
    return value


def _participants(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_PARTICIPANTS:
        raise ValueError(f"participants 需是最多 {MAX_PARTICIPANTS} 個名字的清單")
    return list(dict.fromkeys(str(p).strip()[:20] for p in value if str(p).strip()))


def _hours(value: Any, lo: float, hi: float, name: str = "hours") -> float:
    try:
        hours = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 需是數字：{value!r}") from exc
    if not lo <= hours <= hi:
        raise ValueError(f"{name} 需介於 {lo:g} 到 {hi:g}。")
    return round(hours * 2) / 2


def _span(start: Any, end: Any) -> tuple[str, str]:
    if not str(start or "").strip() or not str(end or "").strip():
        raise ValueError("沒有時間，請補上開始和結束時間。")
    s, e = core.check_time(start), core.check_time(end)
    if core.minutes(e) <= core.minutes(s):
        raise ValueError("結束時間要晚於開始時間。")
    return s, e


def _weekday(value: Any) -> int:
    """0＝週一…6＝週日；也接受 1–7（1＝週一）與「一」～「日」。"""
    if isinstance(value, str) and value.strip() in core.WEEKDAYS:
        return core.WEEKDAYS.index(value.strip())
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"weekday 需是 0–6（0＝週一）：{value!r}") from exc
    if not 0 <= n <= 6:
        raise ValueError("weekday 需是 0–6（0＝週一）。")
    return n


def build_event(data: dict | None, raw: dict[str, Any]) -> dict:
    """驗證並整理一個行程（新增、截圖匯入共用）。"""
    kind = str(raw.get("kind") or "event")
    if kind not in core.EVENT_KINDS:
        raise ValueError(f"kind 必須是 {list(core.EVENT_KINDS)}（課、考試、活動）")
    start, end = _span(raw.get("start"), raw.get("end"))
    e: dict[str, Any] = {"title": _title(raw.get("title")), "kind": kind, "start": start, "end": end,
                         "place": str(raw.get("place") or "").strip()[:40],
                         "participants": _participants(raw.get("participants") or []),
                         "priority": _priority(raw.get("priority") or "normal"),
                         "notes": str(raw.get("notes") or "").strip()[:300]}
    if kind == "class":
        e["weekday"] = _weekday(raw.get("weekday"))
        for k in ("from", "until"):
            if raw.get(k):
                e[k] = core.parse_date(raw[k]).isoformat()
    else:
        e["date"] = core.parse_date(raw.get("date")).isoformat()
    return e


# ---------- 行事曆 ----------

def add_event(data: dict, title: str, kind: str = "event", date: str = "", start: str = "", end: str = "",
              weekday: int | None = None, place: str = "", participants: list[str] | None = None,
              priority: str = "normal", notes: str = "") -> str:
    e = build_event(data, {"title": title, "kind": kind, "date": date, "start": start, "end": end, "weekday": weekday,
                           "place": place, "participants": participants or [], "priority": priority, "notes": notes})
    e = {"id": _new_id(data, "e"), **e}
    data["events"].append(e)
    when = f"每週{core.WEEKDAYS[e['weekday']]}" if kind == "class" else core.md(e["date"])
    return f"已加入行事曆 {e['id']}「{e['title']}」（{when} {e['start']}–{e['end']}）。"


def add_events(data: dict, events: list[dict[str, Any]]) -> str:
    """一次加入多個行程（截圖匯入確認後使用）。重複的（同名、同時間）會略過。"""
    if not isinstance(events, list) or not events:
        raise ValueError("events 需是非空清單")
    if len(events) > MAX_IMPORT:
        raise ValueError(f"一次最多匯入 {MAX_IMPORT} 筆")
    built = [build_event(data, raw) for raw in events]
    added = skipped = 0
    for e in built:
        dup = any(x["title"] == e["title"] and x["start"] == e["start"] and x.get("date") == e.get("date")
                  and x.get("weekday") == e.get("weekday") for x in data["events"])
        if dup:
            skipped += 1
            continue
        data["events"].append({"id": _new_id(data, "e"), **e})
        added += 1
    return f"已加入 {added} 個行程" + (f"，略過 {skipped} 個重複的" if skipped else "") + "。"


def update_event(data: dict, event_id: str, title: str | None = None, kind: str | None = None,
                 date: str | None = None, start: str | None = None, end: str | None = None,
                 weekday: int | None = None, place: str | None = None, participants: list[str] | None = None,
                 priority: str | None = None, notes: str | None = None) -> str:
    e = find_event(data, event_id)
    raw = {**e}
    for k, v in {"title": title, "kind": kind, "date": date, "start": start, "end": end, "weekday": weekday,
                 "place": place, "participants": participants, "priority": priority, "notes": notes}.items():
        if v is not None:
            raw[k] = v
    new = build_event(data, raw)
    e.clear()
    e.update({"id": raw["id"], **new})
    return f"已更新 {e['id']}「{e['title']}」。"


def delete_event(data: dict, event_id: str) -> str:
    e = find_event(data, event_id)
    data["events"].remove(e)
    return f"已從行事曆刪除「{e['title']}」。"


# ---------- 目標 ----------

def _stages(raw: Any, goal: dict, start: date, history: list[dict] | None = None) -> list[dict]:
    """驗證使用者或 LLM 給的階段；日期缺漏時依時數比例自動分配。"""
    if goal["type"] == "weekly":
        return []
    if not isinstance(raw, list) or not raw:
        return core.propose_stages(goal["title"], "deadline", goal["due"], goal["total_hours"], start,
                                   plan_from_scope(history or [], goal), goal.get("kind"))
    if not 1 <= len(raw) <= 5:
        raise ValueError("階段需要 1～5 個。")
    if all(isinstance(s, dict) and s.get("start") and s.get("end") for s in raw):
        out = []
        for s in raw:
            st, en = core.parse_date(s["start"]).isoformat(), core.parse_date(s["end"]).isoformat()
            if en < st:
                raise ValueError(f"階段「{s.get('title')}」的結束日早於開始日。")
            out.append({"title": _title(s.get("title"), 30), "start": st, "end": en,
                        "hours": _hours(s.get("hours") or 1, 0.5, 300)})
        out.sort(key=lambda s: s["start"])
        return out
    return core.propose_stages(goal["title"], "deadline", goal["due"], goal["total_hours"], start, raw, goal.get("kind"))


def _kind(value: Any, title: str) -> str:
    if value in (None, ""):
        return core.guess_kind(title)
    if value not in core.KIND_FLAVOR:
        raise ValueError("kind 必須是 exam（考試）、report（報告或作業）或 other（其他）")
    return value


def _familiarity(value: Any) -> str:
    value = value or "normal"
    if value not in core.FAMILIARITY:
        raise ValueError("familiarity 必須是 good（很熟）、normal（普通）或 weak（不太熟）")
    return value


def plan_from_scope(history: list[dict], goal: dict) -> list[dict] | None:
    """目標有範圍時，用章節分組產生階段；沒有範圍回 None（改用 LLM 或範本）。"""
    units = core.parse_scope(goal.get("scope", ""))
    est = core.estimate_hours(history, goal["title"], goal.get("kind"), units, goal.get("familiarity", "normal"))
    return core.stages_from_units(goal["title"], goal.get("kind"), units, est) if est else None


def estimate_goal(data: dict, title: str, kind: str | None, scope: str, familiarity: str) -> dict | None:
    units = core.parse_scope(scope)
    est = core.estimate_hours(data.get("history", []), title, kind, units, familiarity)
    if est:
        est["unit_names"] = units
    return est


def add_goal(data: dict, title: str, type: str = "deadline", due: str = "", total_hours: float | None = None,
             weekly_hours: float | None = None, priority: str = "normal", notes: str = "",
             stages: list[Any] | None = None, fixed_due: bool | None = None, kind: str | None = None,
             scope: str = "", familiarity: str = "normal") -> str:
    if type not in core.GOAL_TYPES:
        raise ValueError("type 必須是 deadline（有截止日）或 weekly（每週目標）")
    g: dict[str, Any] = {"id": _new_id(data, "g"), "title": _title(title), "type": type,
                         "priority": _priority(priority), "notes": str(notes or "").strip()[:300], "done": False}
    t = today(data)
    if type == "deadline":
        due_d = core.parse_date(due)
        if due_d <= t:
            raise ValueError("截止日要在今天之後。")
        g["due"] = due_d.isoformat()
        g["kind"] = _kind(kind, g["title"])
        g["scope"] = str(scope or "").strip()[:300]
        g["familiarity"] = _familiarity(familiarity)
        est = estimate_goal(data, g["title"], g["kind"], g["scope"], g["familiarity"])
        default = est["hours"] if est else core.DEFAULT_TOTAL[core.goal_flavor(g["title"], g["kind"])]
        g["total_hours"] = _hours(total_hours if total_hours is not None else default, 0.5, 300, "total_hours")
        # 考試類的日期通常改不了（多益、期中考），每週回顧就不會建議延後
        g["fixed_due"] = bool(g["kind"] == "exam" if fixed_due is None else fixed_due)
    else:
        g["weekly_hours"] = _hours(weekly_hours if weekly_hours is not None else 3, 0.5, 40, "weekly_hours")
    g["stages"] = _stages(stages, g, t, data.get("history"))
    data["goals"].append(g)
    if type == "weekly":
        return f"已新增每週目標 {g['id']}「{g['title']}」：每週 {g['weekly_hours']:g} 小時。"
    names = "→".join(s["title"] for s in g["stages"])
    return f"已新增目標 {g['id']}「{g['title']}」（{core.md(g['due'])} 截止，共 {g['total_hours']:g} 小時）：{names}。"


def update_goal(data: dict, goal_id: str, title: str | None = None, due: str | None = None,
                total_hours: float | None = None, weekly_hours: float | None = None, priority: str | None = None,
                notes: str | None = None, done: bool | None = None, fixed_due: bool | None = None,
                kind: str | None = None, scope: str | None = None, familiarity: str | None = None) -> str:
    g = find_goal(data, goal_id)
    if kind is not None and g["type"] == "deadline":
        g["kind"] = _kind(kind, g["title"])
        g["fixed_due"] = g["kind"] == "exam" if fixed_due is None else g.get("fixed_due", False)
    if scope is not None and g["type"] == "deadline":
        g["scope"] = str(scope).strip()[:300]
    if familiarity is not None and g["type"] == "deadline":
        g["familiarity"] = _familiarity(familiarity)
    if done and not g.get("done"):
        record_history(data, g)
    if title is not None:
        g["title"] = _title(title)
    if priority is not None:
        g["priority"] = _priority(priority)
    if notes is not None:
        g["notes"] = str(notes).strip()[:300]
    if done is not None:
        g["done"] = bool(done)
    if fixed_due is not None and g["type"] == "deadline":
        g["fixed_due"] = bool(fixed_due)
    if g["type"] == "weekly":
        if weekly_hours is not None:
            g["weekly_hours"] = _hours(weekly_hours, 0.5, 40, "weekly_hours")
        if due or total_hours is not None:
            raise ValueError("每週目標沒有截止日與總時數，請改 weekly_hours。")
    else:
        if weekly_hours is not None:
            raise ValueError("有截止日的目標請改 total_hours 或 due。")
        if total_hours is not None:
            g["total_hours"] = _hours(total_hours, 0.5, 300, "total_hours")
        if due is not None and due != g["due"]:
            due_d = core.parse_date(due)
            if due_d <= today(data):
                raise ValueError("截止日要在今天之後。")
            old_last = core.parse_date(g["due"]) - timedelta(days=1)
            g["due"] = due_d.isoformat()
            if g.get("stages"):  # 截止日改了：最後一個階段跟著延伸或縮短
                last = (due_d - timedelta(days=1)).isoformat()
                if g["stages"][-1]["end"] == old_last.isoformat() or g["stages"][-1]["end"] > last:
                    g["stages"][-1]["end"] = max(last, g["stages"][-1]["start"])
                for s in g["stages"]:
                    s["start"], s["end"] = min(s["start"], last), min(s["end"], last)
    return f"已更新目標「{g['title']}」。"


def delete_goal(data: dict, goal_id: str) -> str:
    g = find_goal(data, goal_id)
    data["goals"].remove(g)
    data["sessions"] = [s for s in data["sessions"] if s["goal_id"] != g["id"]]
    return f"已刪除目標「{g['title']}」和它的讀書時段。"


def record_history(data: dict, g: dict) -> None:
    """目標完成時記下「範圍幾個單元、實際讀了幾小時」，之後估時數就用自己的速度。"""
    units = len(core.parse_scope(g.get("scope", "")))
    hours = sum(core.session_hours(s) for s in data["sessions"] if s["goal_id"] == g["id"] and s["status"] == "done")
    if units and hours:
        data.setdefault("history", []).append({"title": g["title"], "kind": g.get("kind", "other"), "units": units,
                                               "hours": round(hours, 1), "date": today(data).isoformat()})
        data["history"] = data["history"][-50:]


def set_goal_stages(data: dict, goal_id: str, stages: list[Any]) -> str:
    g = find_goal(data, goal_id)
    if g["type"] == "weekly":
        raise ValueError("每週目標不分階段。")
    g["stages"] = _stages(stages, g, today(data), data.get("history"))
    return f"「{g['title']}」分成 {len(g['stages'])} 個階段：" + "→".join(s["title"] for s in g["stages"]) + "。"


# ---------- 讀書時段 ----------

def mark_session(data: dict, session_id: str, status: str = "done") -> str:
    if status not in ("done", "planned", "skipped"):
        raise ValueError("status 必須是 done（做完）、planned（還沒做）或 skipped（略過）")
    s = find_session(data, session_id)
    t_iso = today(data).isoformat()
    if status == "done" and s["date"] > t_iso:
        raise ValueError("還沒到的時段不能先打勾。")
    s["status"] = status
    s["pinned"] = True  # 使用者動過的就固定下來，重排時不會被換掉
    if status == "done":
        s["done_at"] = t_iso
    else:
        s.pop("done_at", None)
    g = next(x for x in data["goals"] if x["id"] == s["goal_id"])
    word = {"done": "做完了 ✿", "planned": "改回還沒做", "skipped": "略過（不補）"}[status]
    return f"「{g['title']}」{core.md(s['date'])} {s['start']} 這段{word}。"


def reschedule_missed(data: dict, session_id: str = "", goal_id: str = "") -> str:
    """把沒做到的時段補到最近的空檔：舊的標成 moved，新的固定在找到的時間。
    只給 session_id 補一段；只給 goal_id 補這個目標所有沒做的；都不給就全部補。"""
    t = today(data)
    missed = core.missed_sessions(data, t)
    if session_id:
        s = find_session(data, session_id)
        if s not in missed:
            raise ValueError("這段不是「沒做到」的時段（已經做完、已處理或還沒到）。")
        missed = [s]
    elif goal_id:
        g = find_goal(data, goal_id)
        missed = [s for s in missed if s["goal_id"] == g["id"]]
    if not missed:
        return "沒有需要補排的時段。"
    moved = []
    after = core.now_minute(data["settings"])
    for s in missed:
        length = core.minutes(s["end"]) - core.minutes(s["start"])
        slot = core.earliest_slot(data, length, t, t + timedelta(days=14), after)
        if not slot:
            raise ValueError("未來兩週找不到放得下的空檔，可以調整每天可讀書的時間。")
        s["status"] = "moved"
        n = int(data.get("next_session", 1))
        data["next_session"] = n + 1
        new = {"id": f"s{n}", "goal_id": s["goal_id"], "date": slot["date"], "start": slot["start"],
               "end": slot["end"], "stage": s.get("stage"), "status": "planned", "pinned": True, "from": s["id"]}
        data["sessions"].append(new)
        moved.append(f"{core.md(slot['date'])} {slot['start']}")
    data["sessions"].sort(key=lambda x: (x["date"], x["start"]))
    return f"已補排 {len(moved)} 段：" + "、".join(moved) + "。"


def update_settings(data: dict, weekday_hours: float | None = None, weekend_hours: float | None = None,
                    max_goal_hours_per_day: float | None = None, session_minutes: int | None = None,
                    weekday_window: list[str] | None = None, weekend_window: list[str] | None = None,
                    blocked_dates: list[str] | None = None, today: str | None = None) -> str:
    s = data["settings"]
    if weekday_hours is not None:
        s["weekday_hours"] = _hours(weekday_hours, 0, 16, "weekday_hours")
    if weekend_hours is not None:
        s["weekend_hours"] = _hours(weekend_hours, 0, 16, "weekend_hours")
    if max_goal_hours_per_day is not None:
        s["max_goal_hours_per_day"] = _hours(max_goal_hours_per_day, 0.5, 16, "max_goal_hours_per_day")
    if session_minutes is not None:
        m = int(session_minutes)
        if not 30 <= m <= 180 or m % 30:
            raise ValueError("session_minutes 需是 30～180 之間、30 的倍數。")
        s["session_minutes"] = m
    for key, val in (("weekday_window", weekday_window), ("weekend_window", weekend_window)):
        if val is not None:
            if not isinstance(val, list) or len(val) != 2:
                raise ValueError(f"{key} 需是 [開始, 結束]，例如 [\"18:00\", \"23:00\"]")
            s[key] = list(_span(val[0], val[1]))
    if blocked_dates is not None:
        s["blocked_dates"] = sorted({core.parse_date(d).isoformat() for d in blocked_dates})
    if today is not None:
        s["today"] = core.parse_date(today).isoformat() if today else None
    return "排程條件已更新。"


ACTIONS = {"add_event": add_event, "add_events": add_events, "update_event": update_event,
           "delete_event": delete_event, "add_goal": add_goal, "update_goal": update_goal,
           "delete_goal": delete_goal, "set_goal_stages": set_goal_stages, "mark_session": mark_session,
           "reschedule_missed": reschedule_missed, "update_settings": update_settings}


def apply(data: dict, action: str, args: dict[str, Any]) -> str:
    if action not in ACTIONS:
        raise ValueError(f"不支援的動作：{action}")
    if not isinstance(args, dict):
        raise ValueError("args 需是物件")
    try:
        message = ACTIONS[action](data, **args)
    except TypeError as exc:
        raise ValueError(f"{action} 的參數有誤：{exc}") from exc
    replan(data)
    return message


# ---------- 試算（Auditor 用） ----------

def _key(issue: dict) -> str:
    return f"{issue['category']}|{issue['ref']}|{issue['message']}"


def simulate(data: dict, action: str, args: dict[str, Any]) -> dict[str, Any]:
    """在資料副本上執行修改，回報會新增哪些問題、解決哪些問題、讀書時段怎麼變，不寫入。"""
    before = analyse(data)
    trial = copy.deepcopy(data)
    try:
        message = apply(trial, action, args)
    except ValueError as exc:
        return {"valid": False, "error": str(exc)}
    after = analyse(trial)
    b, a = {_key(i): i for i in before}, {_key(i): i for i in after}
    new = [a[k] for k in a if k not in b]
    resolved = [b[k] for k in b if k not in a]
    t_iso = today(trial).isoformat()

    def future(d: dict) -> set[tuple]:
        return {(s["goal_id"], s["date"], s["start"]) for s in d["sessions"]
                if s["status"] == "planned" and s["date"] >= t_iso}

    fb, fa = future(data), future(trial)
    errors = [i for i in new if i["level"] == "error"]
    verdict = "ok" if not new else "worse" if errors else "warn"
    return {"valid": True, "message": message, "verdict": verdict, "new_issues": new, "resolved_issues": resolved,
            "sessions_added": len(fa - fb), "sessions_removed": len(fb - fa)}


# ---------- 存檔前檢查（新增／修改行程的當下就告訴使用者撞到什麼） ----------

def _overlaps_for(trial: dict, new: dict, days: list[date]) -> list[dict]:
    out, seen = [], set()
    for d in days:
        for a, b in core.overlapping_events(trial, d):
            if new["id"] not in (a["id"], b["id"]):
                continue
            other = b if a["id"] == new["id"] else a
            if other["id"] in seen:
                continue
            seen.add(other["id"])
            dec = core.conflict_decision(new, other)
            out.append({"event": {"id": other["id"], "title": other["title"], "kind": other["kind"],
                                  "date": d.isoformat(), "start": other["start"], "end": other["end"],
                                  "participants": other.get("participants", [])},
                        "move": "this" if dec["move"] == new["id"] else "other" if dec["move"] else None,
                        "needs_user": dec["needs_user"], "reason": dec["reason"]})
    return out


def check_event(data: dict, event: dict, event_id: str = "") -> dict[str, Any]:
    """存檔前檢查：這個行程（新增，或修改 event_id）會撞到哪些行程、依優先政策誰該讓、
    要挪開幾段讀書時段，撞期時再附上附近 3 個你有空的時段。不寫入。"""
    if not isinstance(event, dict):
        raise ValueError("event 需是物件")
    action, args = ("update_event", {**event, "event_id": event_id}) if event_id else ("add_event", dict(event))
    sim = simulate(data, action, args)
    if not sim["valid"]:
        return {"valid": False, "error": sim["error"]}
    trial = copy.deepcopy(data)
    apply(trial, action, args)
    new = find_event(trial, event_id) if event_id else trial["events"][-1]
    t = today(data)
    if new.get("date"):
        days = [core.parse_date(new["date"])]
    else:  # 每週的課：看接下來兩週
        days = [t + timedelta(days=i) for i in range(14) if (t + timedelta(days=i)).weekday() == new["weekday"]]
    conflicts = _overlaps_for(trial, new, days)
    slots: list[dict] = []
    if conflicts and new.get("date"):
        start = max(core.parse_date(new["date"]), t + timedelta(days=1))
        dur = core.minutes(new["end"]) - core.minutes(new["start"])
        busy = core.busy_intervals(data, start, start + timedelta(days=13), event_id or None)
        slots = core.find_free_slots(busy, dur, start, start + timedelta(days=13), "09:00", "22:00",
                                     limit=3, weekday_earliest="18:00")
    return {"valid": True, "conflicts": conflicts, "sessions_moved": sim["sessions_removed"], "slots": slots}


# ---------- 匯入驗證（截圖辨識結果先過這裡，再給使用者確認） ----------

def _import_clashes(data: dict, e: dict) -> list[str]:
    s, t = core.minutes(e["start"]), core.minutes(e["end"])
    out = []
    for x in data["events"]:
        if {x["kind"], e["kind"]} in ({"class"}, {"class", "exam"}):
            continue
        same_day = core.occurs_on(x, core.parse_date(e["date"])) if e.get("date") else x.get("weekday") == e.get("weekday")
        if same_day and core.minutes(x["start"]) < t and s < core.minutes(x["end"]):
            out.append(x["title"])
    return out


def validate_events(data: dict, items: list[Any]) -> dict[str, Any]:
    """把 LLM 從截圖讀到的行程逐筆驗證；合格的整理好，不合格的說明原因。不寫入。"""
    if not isinstance(items, list):
        raise ValueError("items 需是清單")
    valid, rejected = [], []
    for raw in items[:MAX_IMPORT]:
        if not isinstance(raw, dict):
            rejected.append({"item": raw, "reason": "格式不是物件"})
            continue
        try:
            e = build_event(data, raw)
        except ValueError as exc:
            rejected.append({"item": raw, "reason": str(exc)})
            continue
        dup = any(x["title"] == e["title"] and x["start"] == e["start"] and x.get("date") == e.get("date")
                  and x.get("weekday") == e.get("weekday") for x in data["events"])
        clash = [] if dup else _import_clashes(data, e)  # 和現有行程撞期的先標出來，確認畫面就看得到
        valid.append({**e, "duplicate": dup, "conflicts": clash[:3]})
    return {"valid": valid, "rejected": rejected}


# ---------- 改期協調（Coordinator 用） ----------

def propose_reschedule(data: dict, event_id: str, candidates: list[dict]) -> dict[str, Any]:
    """對每個候選時段試算「把行程移過去」的影響，依新增問題數排序。不寫入。"""
    e = find_event(data, event_id)
    if e["kind"] == "class":
        raise ValueError("每週的課不能用改期協調移動。")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("candidate_slots 需是非空清單")
    original = {"date": e["date"], "start_time": e["start"], "end_time": e["end"]}
    options = []
    for c in candidates[:10]:
        args = {"event_id": e["id"], "date": c["date"], "start": c["start_time"], "end": c["end_time"]}
        sim = simulate(data, "update_event", args)
        if not sim["valid"]:
            continue
        options.append({"slot": {"date": c["date"], "start_time": c["start_time"], "end_time": c["end_time"]},
                        "apply": {"tool": "update_event", "args": args},
                        "new_issues": [i["message"] for i in sim["new_issues"]],
                        "resolved": [i["message"] for i in sim["resolved_issues"]],
                        "sessions_moved": sim["sessions_removed"]})
    options.sort(key=lambda o: (len(o["new_issues"]), -len(o["resolved"]), o["sessions_moved"]))
    return {"event": {"id": e["id"], "title": e["title"], "participants": e.get("participants", [])},
            "original": original, "options": options[:5]}


def conflict_report(data: dict) -> list[dict]:
    """目前所有撞期，以及依優先政策的建議。"""
    out = []
    for i in analyse(data):
        if i["category"] == "conflict" and i.get("policy"):
            out.append({"date": i["date"], "message": i["message"], **i["policy"]})
    return out


def busy_times(data: dict, date_from: str, date_to: str, exclude_event_id: str = "") -> list[dict]:
    exclude = find_event(data, exclude_event_id)["id"] if exclude_event_id else None
    return core.busy_intervals(data, core.parse_date(date_from), core.parse_date(date_to), exclude)
