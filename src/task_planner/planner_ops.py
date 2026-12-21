"""Bloomly v2 資料修改與試算（純函式，不做 I/O）。

MCP server 的寫入工具和 simulate_change / propose_reschedule 共用這裡的程式：
真的寫入時改 db 本身；試算時改一份深拷貝，再比較前後的檢查結果。
每次寫入後都會重新排讀書時段（plan_sessions）。驗證失敗一律丟 ValueError，由 server 轉成 MCP ToolError。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

import planner_core as core
import schedule_memory

MAX_PARTICIPANTS = 10
MAX_IMPORT = 60
WRITE_ACTIONS = ("add_event", "add_events", "update_event", "delete_event", "add_goal", "update_goal",
                 "delete_goal", "set_goal_stages", "mark_session", "report_session", "reschedule_missed",
                 "update_settings")
SESSION_NOTE_MAX = 200
REPORT_FIELDS = ("done_minutes", "progress_percent", "remaining_minutes", "actual_minutes", "miss_reason")  # 重新回報時先清掉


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


def replan(data: dict, cause: str = "", stable: bool = True) -> dict:
    """重排並記下這次讀書時段的變動（data["changes"]），讓畫面和回覆都能說出「挪到哪裡」。
    stable=False 是「一鍵重排」：沒固定的未來時段全部重新分配。"""
    before = [dict(s) for s in data["sessions"]]
    plan = core.plan_sessions(data, stable=stable)
    ch = core.diff_sessions(before, data["sessions"], data["goals"], today(data))
    if ch["moves"] or ch["added"] or ch["removed"]:
        seq = int((data.get("changes") or {}).get("seq", 0)) + 1
        data["changes"] = {"seq": seq, "cause": cause, "on": today(data).isoformat(), **ch}
    return plan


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


def _whole_number(value: Any, minimum: int, maximum: int, label: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label}需是 {minimum} 到 {maximum} 之間的整數。")
    return value


def build_event(data: dict | None, raw: dict[str, Any]) -> dict:
    """驗證並整理一個行程（新增、截圖匯入共用）。"""
    kind = str(raw.get("kind") or "event")
    if kind not in core.EVENT_KINDS:
        raise ValueError(f"kind 必須是 {list(core.EVENT_KINDS)}（課、考試、活動）")
    pending = raw.get("time_pending") is True
    if pending and (kind != "exam" or raw.get("repeat") == "weekly"):
        raise ValueError("只有單次考試可以先保留日期，時間待補。")
    start, end = ("", "") if pending else _span(raw.get("start"), raw.get("end"))
    e: dict[str, Any] = {"title": _title(raw.get("title")), "kind": kind, "start": start, "end": end,
                         "place": str(raw.get("place") or "").strip()[:40],
                         "participants": _participants(raw.get("participants") or []),
                         "priority": _priority(raw.get("priority") or "normal"),
                         "notes": str(raw.get("notes") or "").strip()[:300]}
    buffer = _whole_number(raw.get("buffer_minutes", 0), 0, 180, "行程後保留的分鐘數")
    if pending:
        e["time_pending"] = True
    elif buffer:
        e["buffer_minutes"] = buffer
    if kind == "event" and raw.get("in_class") is True:
        e["in_class"] = True  # 在課堂上進行（例如上課報告），跟課重疊不算撞期
    repeat = raw.get("repeat") or "none"
    if repeat not in ("none", "weekly"):
        raise ValueError("repeat 必須是 none 或 weekly。")
    if kind == "class" or repeat == "weekly":
        e["weekday"] = _weekday(raw.get("weekday"))
        if kind != "class":
            e["repeat"] = "weekly"
        for k in ("from", "until"):
            if raw.get(k):
                e[k] = core.parse_date(raw[k]).isoformat()
    else:
        e["date"] = core.parse_date(raw.get("date")).isoformat()
    return e


# ---------- 行事曆 ----------

def add_event(data: dict, title: str, kind: str = "event", date: str = "", start: str = "", end: str = "",
              weekday: int | None = None, place: str = "", participants: list[str] | None = None,
              priority: str = "normal", notes: str = "", repeat: str = "none", buffer_minutes: int = 0,
              time_pending: bool = False, prep_hours: str = "", link_goal_id: str = "", in_class: bool = False) -> str:
    e = build_event(data, {"title": title, "kind": kind, "date": date, "start": start, "end": end, "weekday": weekday,
                           "place": place, "participants": participants or [], "priority": priority, "notes": notes,
                           "repeat": repeat, "buffer_minutes": buffer_minutes, "time_pending": time_pending,
                           "in_class": in_class})
    if kind == "exam" and "date" in e and any(
        old["kind"] == "exam" and old.get("date") == e["date"] and old["title"] == e["title"]
        and (old.get("time_pending") or e.get("time_pending") or old["start"] == e["start"])
        for old in data["events"]
    ):
        raise ValueError("這場考試已在行事曆，請開啟原本的考試補時間或連結目標。")
    e = {"id": _new_id(data, "e"), **e}
    _sync_exam_goal(data, e, prep_hours, link_goal_id)
    data["events"].append(e)
    when = f"每週{core.WEEKDAYS[e['weekday']]}" if core.is_weekly(e) else core.md(e["date"])
    time_label = "時間待補" if e.get("time_pending") else f"{e['start']}–{e['end']}"
    return f"已加入行事曆 {e['id']}「{e['title']}」（{when} {time_label}）。"


def _sync_exam_goal(data: dict, event: dict, prep_hours: str = "", link_goal_id: str = "") -> None:
    linked = next((g for g in data["goals"] if g.get("exam_event_id") == event["id"]), None)
    if event["kind"] != "exam" or "date" not in event:
        if prep_hours or link_goal_id or linked:
            raise ValueError("讀書目標只能連結到單次考試。")
        return
    if prep_hours and (link_goal_id or linked):
        raise ValueError("這場考試只能連結一個讀書目標。")
    goal = find_goal(data, link_goal_id) if link_goal_id else linked
    if goal is not None:
        if linked and goal is not linked:
            raise ValueError("這場考試已經連結讀書目標。")
        if goal["type"] != "deadline" or goal.get("reminder_only") or goal.get("exam_event_id") not in (None, event["id"]):
            raise ValueError("請選尚未連結考試的讀書目標。")
        _move_goal_due(goal, core.parse_date(event["date"]))
        goal.update(exam_event_id=event["id"], fixed_due=True, kind="exam", due_time=event["start"])
    elif prep_hours:
        hours = None if prep_hours == "auto" else _hours(prep_hours, 0.5, 300, "準備時數")
        add_goal(data, event["title"], due=event["date"], due_time=event["start"], total_hours=hours, kind="exam")
        data["goals"][-1]["exam_event_id"] = event["id"]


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
                 priority: str | None = None, notes: str | None = None, repeat: str | None = None,
                 buffer_minutes: int | None = None, time_pending: bool | None = None,
                 prep_hours: str = "", link_goal_id: str = "", in_class: bool | None = None) -> str:
    e = find_event(data, event_id)
    if e.get("block_range_id"):
        raise ValueError("請到「什麼時候可以讀書」修改這段不能讀書的日期與行程名稱。")
    raw = {**e}
    for k, v in {"title": title, "kind": kind, "date": date, "start": start, "end": end, "weekday": weekday,
                 "place": place, "participants": participants, "priority": priority, "notes": notes,
                 "repeat": repeat, "buffer_minutes": buffer_minutes, "time_pending": time_pending,
                 "in_class": in_class}.items():
        if v is not None:
            raw[k] = v
    if time_pending is None and (start and end or kind is not None and kind != "exam"):
        raw["time_pending"] = False
    new = build_event(data, raw)
    _sync_exam_goal(data, {"id": e["id"], **new}, prep_hours, link_goal_id)
    e.clear()
    e.update({"id": raw["id"], **new})
    return f"已更新 {e['id']}「{e['title']}」。"


def sync_schedule_note(data: dict, note: dict) -> dict | None:
    """把有明確星期與起訖時間的筆記同步成每週活動；同一行程只建立一次。"""
    event = schedule_memory.parse_weekly_event(note["text"])
    if not event:
        return None
    found = next((e for e in data["events"] if core.is_weekly(e) and e.get("weekday") == event["weekday"]
                  and e["start"] == event["start"] and e["end"] == event["end"]
                  and schedule_memory.normalize(e["title"]) == event["title"]), None)
    if found is None:
        add_event(data, **event)
        found = data["events"][-1]
        found["from"] = today(data).isoformat()
    note["calendar_event_id"] = found["id"]
    return found


def sync_schedule_notes(data: dict) -> None:
    for note in data.get("notes", []):
        # 使用者刪除行程後，原筆記仍保留連結；重新啟動不會擅自把刪掉的行程生回來。
        if "calendar_event_id" not in note and note.get("calendar_sync") is not False:
            sync_schedule_note(data, note)


def delete_event(data: dict, event_id: str) -> str:
    e = find_event(data, event_id)
    if e.get("block_range_id"):
        ranges = [r for r in data["settings"].get("blocked_ranges") or [] if r["id"] != e["block_range_id"]]
        set_blocked_ranges(data, ranges)
        return f"已取消「{e['title']}」與這段不能讀書的日期。"
    data["events"].remove(e)
    for goal in data["goals"]:
        if goal.get("exam_event_id") == e["id"]:
            goal.pop("exam_event_id")
    data.get("reschedule_proposals", {}).pop(e["id"], None)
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
            if goal.get("due") and en >= goal["due"]:
                raise ValueError(f"階段「{s.get('title')}」要在截止日 {core.md(goal['due'])} 之前結束。")
            out.append({"title": _title(s.get("title"), 30), "start": st, "end": en,
                        "hours": _hours(s.get("hours") or 1, 0.5, 300), "done": bool(s.get("done"))})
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
             scope: str = "", familiarity: str = "normal", days_per_week: int | None = None,
             due_time: str = "", reminder_only: bool = False) -> str:
    if type not in core.GOAL_TYPES:
        raise ValueError("type 必須是 deadline（有截止日）或 weekly（每週目標）")
    g: dict[str, Any] = {"id": _new_id(data, "g"), "title": _title(title), "type": type,
                         "priority": _priority(priority), "notes": str(notes or "").strip()[:300], "done": False}
    t = today(data)
    if type == "deadline":
        due_d = core.parse_date(due)
        if due_time:
            g["due_time"] = core.check_time(due_time)
        if due_d < t or (due_d == t and not (reminder_only or core.minutes(due_time or "00:00") > (core.now_minute(data["settings"]) or 0))):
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
        if reminder_only:
            g.update(reminder_only=True, total_hours=0)
        if days_per_week:
            raise ValueError("「每週幾天」只能用在每週目標。")
    else:
        if due_time or reminder_only:
            raise ValueError("每週目標沒有截止時間。")
        g["weekly_hours"] = _hours(weekly_hours if weekly_hours is not None else 3, 0.5, 40, "weekly_hours")
        _set_days(g, days_per_week)
    # 有截止日的目標一律分階段（沒給就依範圍章節或範本自動分），之後排程會把階段對齊到實際時段
    g["stages"] = _stages(stages, g, t, data.get("history")) if type == "deadline" and not reminder_only and due_d > t else []
    data["goals"].append(g)
    if type == "weekly":
        return f"已新增每週目標 {g['id']}「{g['title']}」：{weekly_text(g)}。"
    when = f"{core.md(g['due'])} {due_time}".strip()
    if reminder_only:
        return f"已記下「{g['title']}」的截止時間（{when}）。"
    names = "→".join(s["title"] for s in g["stages"])
    return f"已新增目標 {g['id']}「{g['title']}」（{when} 截止，共 {g['total_hours']:g} 小時）" + (f"：{names}。" if names else "。")


def _set_days(g: dict, days: Any) -> None:
    """每週目標的「每週幾天」：1–7 天、每次至少 30 分鐘；0 或空白＝不限天數（只看每週總時數）。"""
    if days in (None, "", 0, "0"):
        g.pop("days_per_week", None)
        return
    try:
        n = int(days)
    except (TypeError, ValueError):
        raise ValueError("days_per_week 要是 1–7 的整數（0＝不限天數）") from None
    if not 1 <= n <= 7:
        raise ValueError("days_per_week 要是 1–7 的整數（0＝不限天數）")
    if float(g["weekly_hours"]) / n < 0.5:
        raise ValueError(f"每週 {g['weekly_hours']:g} 小時分成 {n} 天，每次不到 30 分鐘；請減少天數或增加時數。")
    g["days_per_week"] = n


def weekly_text(g: dict) -> str:
    if g.get("days_per_week"):
        n = int(g["days_per_week"])
        return f"{'每天' if n == 7 else f'每週 {n} 天'}、每次 {core.per_day_hours(g) * 60:g} 分鐘"
    return f"每週 {g['weekly_hours']:g} 小時"


def update_goal(data: dict, goal_id: str, title: str | None = None, due: str | None = None,
                total_hours: float | None = None, weekly_hours: float | None = None, priority: str | None = None,
                notes: str | None = None, done: bool | None = None, fixed_due: bool | None = None,
                kind: str | None = None, scope: str | None = None, familiarity: str | None = None,
                days_per_week: int | None = None, due_time: str | None = None) -> str:
    g = find_goal(data, goal_id)
    if g.get("exam_event_id") and ((due is not None and due != g["due"]) or
                                   (due_time is not None and due_time != g.get("due_time", ""))):
        raise ValueError("請在行事曆修改連結的考試時間。")
    if due_time is not None:
        if g["type"] != "deadline":
            raise ValueError("每週目標沒有截止時間。")
        g["due_time"] = core.check_time(due_time) if due_time else ""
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
        if days_per_week is not None or weekly_hours is not None:
            before = (g.get("days_per_week"), g["weekly_hours"])
            _set_days(g, g.get("days_per_week") if days_per_week is None else days_per_week)
            if g.get("days_per_week") and (g.get("days_per_week"), g["weekly_hours"]) != before or \
                    before[0] and not g.get("days_per_week"):
                # 分配方式改了：這個目標未來沒固定的時段拿掉，重排時照新的方式（每天一段／每週總量）排
                t_iso = today(data).isoformat()
                data["sessions"] = [s for s in data["sessions"] if not (
                    s["goal_id"] == g["id"] and s["status"] == "planned" and s["date"] > t_iso and not s.get("pinned"))]
        if due or total_hours is not None:
            raise ValueError("每週目標沒有截止日與總時數，請改 weekly_hours。")
    else:
        if weekly_hours is not None or days_per_week:
            raise ValueError("有截止日的目標請改 total_hours 或 due。")
        if total_hours is not None:
            g["total_hours"] = _hours(total_hours, 0.5, 300, "total_hours")
        if due is not None and due != g["due"]:
            due_d = core.parse_date(due)
            if due_d < today(data) or (due_d == today(data) and not (g.get("due_time") or g.get("reminder_only"))):
                raise ValueError("截止日要在今天之後。")
            _move_goal_due(g, due_d)
    return f"已更新目標「{g['title']}」。"


def _move_goal_due(goal: dict, due: date) -> None:
    if goal["due"] == due.isoformat():
        return
    old_last = (core.parse_date(goal["due"]) - timedelta(days=1)).isoformat()
    goal["due"] = due.isoformat()
    if stages := goal.get("stages"):
        last = (due - timedelta(days=1)).isoformat()
        if stages[-1]["end"] == old_last or stages[-1]["end"] > last:
            stages[-1]["end"] = max(last, stages[-1]["start"])
        for stage in stages:
            stage["start"], stage["end"] = min(stage["start"], last), min(stage["end"], last)


def delete_goal(data: dict, goal_id: str) -> str:
    g = find_goal(data, goal_id)
    data["goals"].remove(g)
    data["sessions"] = [s for s in data["sessions"] if s["goal_id"] != g["id"]]
    return f"已刪除目標「{g['title']}」和它的讀書時段。"


def record_history(data: dict, g: dict) -> None:
    """目標完成時記下「範圍幾個單元、實際花了幾小時」，之後估時數就用自己的速度。同一個目標只留最新一筆。"""
    units = len(core.parse_scope(g.get("scope", "")))
    hours, measured = core.actual_total([s for s in data["sessions"] if s["goal_id"] == g["id"]], core.credited_hours(g))
    if units and hours:
        rows = [h for h in data.get("history") or [] if h.get("goal_id") != g["id"]]
        rows.append({"goal_id": g["id"], "title": g["title"], "kind": g.get("kind", "other"), "units": units,
                     "hours": round(hours, 1), "measured": round(measured, 2),
                     "familiarity": g.get("familiarity", "normal"), "date": today(data).isoformat()})
        data["history"] = rows[-50:]


def set_goal_stages(data: dict, goal_id: str, stages: list[Any], sync_total: bool = False) -> str:
    """重新設定階段。sync_total=True（在編輯畫面直接改階段時）：總時數＝已完成＋各階段剩下的時數。"""
    g = find_goal(data, goal_id)
    if g["type"] == "weekly":
        raise ValueError("每週目標不分階段。")
    if sync_total and isinstance(stages, list) and stages and all(isinstance(s, dict) and s.get("hours") for s in stages):
        # 在編輯畫面改階段：總時數＝各階段時數加總（先改，自動分配日期時才會照使用者填的時數）
        g["total_hours"] = _hours(max(0.5, sum(float(s["hours"]) for s in stages)), 0.5, 300, "total_hours")
    g["stages"] = _stages(stages, g, today(data), data.get("history"))
    done_titles = {str(r.get("title") or "").strip() for r in stages if isinstance(r, dict) and r.get("done")} \
        if isinstance(stages, list) else set()
    for st in g["stages"]:  # 自動分配日期時保留「已讀完」的勾
        if st["title"] in done_titles:
            st["done"] = True
    _credit_done_stages(data, g)
    if sync_total:
        g["total_hours"] = _hours(max(0.5, sum(s["hours"] for s in g["stages"])), 0.5, 300, "total_hours")
    return f"「{g['title']}」分成 {len(g['stages'])} 個階段：" + "→".join(s["title"] for s in g["stages"]) + "。"


def _credit_done_stages(data: dict, g: dict) -> None:
    """打勾完成的階段：讀書時段裡沒做到的那部分時數，當作自己在別的時間做完了（算進進度、不再排）。"""
    for st in g.get("stages") or []:
        if not st.get("done"):
            st.pop("credited", None)
            continue
        spent = sum(core.credit(s) for s in data["sessions"] if s["goal_id"] == g["id"] and s.get("stage") == st["title"])
        st["credited"] = core.round_half(max(0.0, float(st["hours"]) - spent))


def finish_stage(data: dict, g: dict, title: str) -> str:
    """階段提早做完：標成完成，沒用到的時數從總時數扣掉，之後的時段改排下一個階段。"""
    stage = next((x for x in g.get("stages") or [] if x["title"] == title), None)
    if not stage or stage.get("done"):
        return ""
    stage["done"] = True
    spent = sum(core.credit(s) for s in data["sessions"] if s["goal_id"] == g["id"] and s.get("stage") == title)
    saved = core.round_half(max(0.0, stage["hours"] - spent)) if spent else 0.0
    if not spent:  # 沒在讀書時段裡做（自己找時間做完了）：整段時數算已完成
        _credit_done_stages(data, g)
        return f"「{title}」完成了"
    if saved >= 0.5:
        stage["hours"] = max(0.5, stage["hours"] - saved)
        g["total_hours"] = max(0.5, float(g["total_hours"]) - saved)
        return f"「{title}」提早完成，省下 {saved:g} 小時，總時數改成 {g['total_hours']:g} 小時"
    return f"「{title}」完成了"


# ---------- 讀書時段 ----------

def mark_session(data: dict, session_id: str, status: str = "done") -> str:
    if status not in ("done", "planned", "skipped"):
        raise ValueError("status 必須是 done（做完）、planned（還沒做）或 skipped（略過）")
    s = find_session(data, session_id)
    t_iso = today(data).isoformat()
    if status == "done" and s["date"] > t_iso:
        raise ValueError("還沒到的時段不能先打勾。")
    s["status"] = status
    for key in REPORT_FIELDS:
        s.pop(key, None)
    s["pinned"] = True  # 使用者動過的就固定下來，重排時不會被換掉
    if status == "done":
        s["done_at"] = t_iso
    else:
        s.pop("done_at", None)
    g = next(x for x in data["goals"] if x["id"] == s["goal_id"])
    word = {"done": "做完了 ✿", "planned": "改回還沒做", "skipped": "略過（不補）"}[status]
    return f"「{g['title']}」{core.md(s['date'])} {s['start']} 這段{word}。"


def report_session(data: dict, session_id: str, status: str, minutes: int | None = None, note: str = "",
                   stage_done: bool = False, progress_percent: int | None = None,
                   remaining_minutes: int | None = None, actual_minutes: int | None = None,
                   miss_reason: str = "") -> str:
    """回報部分進度時，可填完成比例及預估剩餘時間。舊的實際分鐘數回報仍可使用。
    actual_minutes 是這段真的花了幾分鐘（只影響之後的估時，不改進度）；miss_reason 是沒做到的原因（core.MISS_REASONS）。
    note 寫做到哪（例如「Ch5 讀到 5.3」）；stage_done=True 表示這段的階段已經全部讀完。
    沒做完的時數不用另外補排：重排時會自動把剩下的時數放進之後的空檔，並回報挪到哪裡。"""
    if status not in ("done", "partial", "missed"):
        raise ValueError("status 必須是 done（做完）、partial（做了一部分）或 missed（沒做）")
    s = find_session(data, session_id)
    if s["date"] > today(data).isoformat():
        raise ValueError("還沒到的時段不能回報。")
    if s["status"] not in ("planned", "done", "partial", "missed"):
        raise ValueError("這段已經補排或略過了，不能再回報。")
    length = core.minutes(s["end"]) - core.minutes(s["start"])
    if (progress_percent is not None or remaining_minutes is not None) and status != "partial":
        raise ValueError("只有「部分完成」需要填完成比例和預估剩餘時間。")
    if actual_minutes is not None:
        if status == "missed":
            raise ValueError("沒做的時段不用填實際時間。")
        actual_minutes = _whole_number(actual_minutes, 5, 600, "實際分鐘數")
    if miss_reason:
        if status != "missed":
            raise ValueError("只有「沒做」需要填原因。")
        if miss_reason not in core.MISS_REASONS:
            raise ValueError("miss_reason 必須是 tired（太累）、busy（臨時有事）或 underestimated（時間估太少）")
    if status == "partial":
        if progress_percent is not None:
            progress_percent = _whole_number(progress_percent, 1, 99, "完成比例")
            if minutes is not None:
                raise ValueError("回報完成比例時請省略實際分鐘數。")
            if length < 2:
                raise ValueError("這段太短，請選「做完」或「沒做」。")
            m = max(1, min(length - 1, round(length * progress_percent / 100)))
        else:
            try:
                m = int(minutes or 0)
            except (TypeError, ValueError) as exc:
                raise ValueError("minutes 需是分鐘數") from exc
            if not 5 <= m < length:
                raise ValueError(f"做了一部分的話，分鐘數要介於 5 到 {length - 1} 之間；做滿就選「做完」。")
        if remaining_minutes is not None:
            remaining_minutes = _whole_number(remaining_minutes, 5, 120, "預估剩餘分鐘數")
        if stage_done:
            remaining_minutes = None
    s["status"], s["pinned"] = status, True
    for key in REPORT_FIELDS:
        s.pop(key, None)
    if actual_minutes is not None:
        s["actual_minutes"] = actual_minutes
    if miss_reason:
        s["miss_reason"] = miss_reason
    if status == "partial":
        s["done_minutes"] = m
        if progress_percent is not None:
            s["progress_percent"] = progress_percent
        if remaining_minutes is not None:
            s["remaining_minutes"] = remaining_minutes
    if status in ("done", "partial"):
        s["done_at"] = today(data).isoformat()
    else:
        s.pop("done_at", None)
    note = " ".join(str(note or "").split())[:SESSION_NOTE_MAX]
    if note:
        s["note"] = note
    g = next(x for x in data["goals"] if x["id"] == s["goal_id"])
    extra = finish_stage(data, g, s.get("stage") or "") if stage_done and status != "missed" else ""
    if g.get("done"):  # 目標已完成才補填時間：更新估時用的紀錄
        record_history(data, g)
    word = {"done": "做完了 ✿", "partial": f"做了 {s.get('done_minutes')} 分鐘", "missed": "沒做到"}[status]
    if miss_reason:
        word += f"（{core.MISS_REASONS[miss_reason]}）"
    if progress_percent is not None:
        word = f"約完成 {progress_percent}%"
    if remaining_minutes is not None:
        word += f"，預估還需 {remaining_minutes} 分鐘"
    if actual_minutes is not None:
        word += f"，實際花了 {actual_minutes} 分鐘"
    tail = "，剩下的時數會排到之後的空檔" if status != "done" else ""
    return f"「{g['title']}」{core.md(s['date'])} {s['start']} 這段{word}{tail}" + (f"；{extra}" if extra else "") + "。"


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


# 補排先在副本上預覽；確認時重新驗證同一份資料與使用者選定的時段，再一次寫入。
def makeup_revision(data: dict) -> str:
    snapshot = {k: data.get(k) for k in ("settings", "events", "goals", "sessions", "next_session")}
    snapshot["today"] = today(data).isoformat()
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _fit_slot(data: dict, g: dict, length: int, d: date, start: int) -> dict:
    """使用者自己選的時段能不能放：可讀書時間、截止日、不重疊、每日上限。補排與排程預覽共用。"""
    st, end = data["settings"], start + length
    if end > core.deadline_end(g, d.isoformat()):
        raise ValueError("這段需在目標截止時間之前，請換一個日期或時間。")
    if not core.within_study_window(st, d, start, end) or end > 24 * 60:
        raise ValueError("選定時段不在可讀書的時間內。")
    occupied = core.day_busy(data, d, include_study_windows=True)
    sessions = [s for s in data["sessions"] if s["date"] == d.isoformat() and s["status"] in ("planned", "done", "partial")]
    occupied += [(core.minutes(s["start"]), core.minutes(s["end"])) for s in sessions]
    if any(a < end and start < b for a, b in occupied):
        raise ValueError("這個時段和行程或其他讀書時段重疊，請換一個時間。")
    used = sum(core.minutes(s["end"]) - core.minutes(s["start"]) for s in sessions)
    mine = sum(core.minutes(s["end"]) - core.minutes(s["start"]) for s in sessions if s["goal_id"] == g["id"])
    if used + length > core.capacity_minutes(st, d) or mine + length > float(st["max_goal_hours_per_day"]) * 60:
        raise ValueError("這天超過可讀書時數或單一目標每日上限，請換一天。")
    return {"date": d.isoformat(), "start": core.hhmm(start), "end": core.hhmm(end)}


def _makeup_slot(data: dict, source: dict, length: int, slot: dict, another_day: bool = False) -> dict:
    g, st = find_goal(data, source["goal_id"]), data["settings"]
    d = core.parse_date(slot.get("date", ""))
    t = today(data)
    if not t <= d <= t + timedelta(days=14):
        raise ValueError("補排日期需在今天到未來兩週內。")
    if another_day and d.isoformat() <= source["date"]:
        raise ValueError("重複排程請補排到原日期之後的其他日期。")
    start = core.minutes(core.check_time(slot.get("start", "")))
    floor = core.now_minute(st) if d == t else None
    if (floor is not None and start < floor) or (d.isoformat() == source["date"] and start < core.minutes(source["end"])):
        raise ValueError("不能補排到已經過去或原本回報的時段之前。")
    if another_day and any(s["goal_id"] == g["id"] and s["date"] == d.isoformat()
                           and s["status"] in ("planned", "done", "partial") for s in data["sessions"]):
        raise ValueError("這天已經安排了同一個目標，請選沒有這個目標的日期。")
    return _fit_slot(data, g, length, d, start)


def _open_starts(data: dict, g: dict, length: int, d: date, near: int) -> list[str]:
    """這天放得下 length 分鐘的開始時間（每 30 分鐘一格），挑離 near 最近的 4 個。"""
    floor, out = (core.now_minute(data["settings"]) or 0) if d == today(data) else 0, []
    for start in range(0, 24 * 60, core.STEP):
        try:
            if start >= floor:
                _fit_slot(data, g, length, d, start)
                out.append(start)
        except ValueError:
            continue
    return [core.hhmm(x) for x in sorted(sorted(out, key=lambda x: abs(x - near))[:4])]


PLAN_STEPS = ("add_goal", "update_goal", "set_goal_stages", "update_settings", "add_events")  # 會動到排程、要先給使用者看的操作


def _prepare_plan(data: dict, args: dict, slots: list[dict] | None) -> tuple[dict, dict]:
    """排程預覽：在副本上執行 steps 並排好時段，使用者看過（也可以改時間）、按確認後才寫入。
    args={"steps": [{"name", "args"}]}，steps 可以是空的（只改已排好時段的時間）；
    slots=[{"id", "date", "start"}] 是使用者改過的時段，改過的會固定下來，之後重排不會動。"""
    steps = args.get("steps") if isinstance(args, dict) else None
    if not isinstance(steps, list) or set(args) != {"steps"} or len(steps) > 5 or any(
            not isinstance(s, dict) or s.get("name") not in PLAN_STEPS for s in steps):
        raise ValueError("不支援的排程預覽。")
    slots = slots or []
    if not isinstance(slots, list) or len(slots) > 100 or any(
            not isinstance(s, dict) or set(s) != {"id", "date", "start"} for s in slots) or len({s["id"] for s in slots}) != len(slots):
        raise ValueError("時段格式有誤，請重新預覽。")
    trial, t = copy.deepcopy(data), today(data)
    message = "\n".join([apply(trial, s["name"], s.get("args")) for s in steps]).split("\n讀書時段調整")[0]

    def layout() -> list[tuple]:
        return [(s["id"], s["goal_id"], s["date"], s["start"], s["end"]) for s in trial["sessions"]
                if s["status"] == "planned" and s["date"] >= t.isoformat()]

    # 版本包含排好的結果：從預覽到確認之間時間過了、今天的空檔變了，就請使用者重看，不會存進沒看過的安排
    revision = makeup_revision(data) + "." + hashlib.sha256(json.dumps(layout()).encode()).hexdigest()[:16]
    ids = {row[0] for row in layout()}
    if any(s["id"] not in ids for s in slots):
        raise ValueError("排程已更新，請重新預覽。")
    picked = [(find_session(trial, s["id"]), s) for s in slots]
    trial["sessions"] = [s for s in trial["sessions"] if s["id"] not in {x["id"] for x in slots}]  # 先全部拿起來再放，才能互換
    for s, slot in picked:
        g, d = find_goal(trial, s["goal_id"]), core.parse_date(slot["date"])
        start = core.minutes(core.check_time(slot["start"]))
        if d < t or (d == t and start < (core.now_minute(trial["settings"]) or 0)):
            raise ValueError("不能排到已經過去的時間。")
        if g["type"] == "weekly" and core.week_range(d) != core.week_range(core.parse_date(s["date"])):
            raise ValueError("每週目標請選同一週的日子。")
        length = core.minutes(s["end"]) - core.minutes(s["start"])
        try:
            s.update(_fit_slot(trial, g, length, d, start), pinned=True)
        except ValueError as exc:  # 直接說這天哪些時間可以，不用一直猜
            free = _open_starts(trial, g, length, d, start)
            raise ValueError(str(exc) + (f"{core.md(d.isoformat())} 可以從 {'、'.join(free)} 開始。" if free else
                                         f"{core.md(d.isoformat())} 沒有放得下的空檔，請換一天。")) from exc
        trial["sessions"].append(s)
    if picked:
        replan(trial, cause="plan")
        for s, slot in picked:
            if not any(x["id"] == s["id"] and x["date"] == slot["date"] and x["start"] == slot["start"] for x in trial["sessions"]):
                raise ValueError("這個時段放不進目前的排程，請換一個時間。")
    changes = core.diff_sessions(data["sessions"], trial["sessions"], trial["goals"], t)
    if changes["moves"] or changes["added"] or changes["removed"]:
        trial["changes"] = {"seq": int((data.get("changes") or {}).get("seq", 0)) + 1, "cause": steps[-1]["name"] if steps else "plan",
                            "on": t.isoformat(), "message": message, **changes}
    titles = {g["id"]: g["title"] for g in trial["goals"]}
    short = [{"goal": titles[k], "hours": v} for k, v in ((trial.get("plan") or {}).get("shortfall") or {}).items() if k in titles]
    return trial, {"revision": revision, "message": message or "已更新讀書時段。", "changes": changes, "shortfall": short,
                   "edited": [s["id"] for s in slots], "placements": []}


def _free_makeup_hours(data: dict, source: dict, length: int) -> None:
    """未完成的工作已包含在目標剩餘時數：挪用尚未固定的未來時段，避免再加一次。"""
    mine = [s for s in data["sessions"] if s["goal_id"] == source["goal_id"] and s["id"] != source["id"]]
    t_iso = today(data).isoformat()
    if source.get("remaining_minutes") is not None:
        goal = find_goal(data, source["goal_id"])
        weekly = goal["type"] == "weekly"
        if weekly:
            week = core.session_week(source)
            mine = [s for s in mine if core.session_week(s) == week]
        target = goal["weekly_hours" if weekly else "total_hours"]
        other_hours = sum(core.session_hours(s) if s["status"] == "planned" and s["date"] >= t_iso
                          else core.planning_credit(s) for s in mine)
        # 只有未來時段已經涵蓋這份工作時，才用它換掉相同時數。
        covered = round((other_hours + core.planning_credit(source) - target) * 60) + length
        length = min(length, covered)
    if length <= 0:
        return
    candidates = sorted((s for s in mine if s["status"] == "planned" and s["date"] >= t_iso and not s.get("pinned")),
                        key=lambda s: (s["date"], s["start"]))
    for s in candidates:
        if length <= 0:
            break
        size = core.minutes(s["end"]) - core.minutes(s["start"])
        take = min(size, length)
        if take == size:
            data["sessions"].remove(s)
        else:
            s["start"] = core.hhmm(core.minutes(s["start"]) + take)
        length -= take


def _prepare_makeup(data: dict, action: str, args: dict, slots: list[dict] | None) -> tuple[dict, dict]:
    if action == "plan":
        return _prepare_plan(data, args, slots)
    if not isinstance(args, dict) or action not in ("report_session", "reschedule_missed", "move_sessions", "optimize"):
        raise ValueError("不支援的補排操作。")
    trial = copy.deepcopy(data)
    t = today(trial)
    original = []
    if action == "report_session":
        original = [copy.deepcopy(find_session(trial, args.get("session_id", "")))]
        if original[0].get("makeup_ids"):
            raise ValueError("這段已回報並補排，請到行事曆查看。")
        try:
            message = report_session(trial, **args)
        except TypeError as exc:
            raise ValueError("回報參數有誤。") from exc
    elif action == "move_sessions":
        ids = args.get("session_ids")
        if set(args) != {"session_ids"} or not isinstance(ids, list) or not 1 <= len(ids) <= 60 or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
            raise ValueError("請選擇要移到其他日期的重複時段。")
        eligible = {sid for group in core.repeated_sessions(trial, t) for sid in group["session_ids"]}
        if not set(ids) <= eligible:
            raise ValueError("這些時段已改變或沒有重複排程，請重新查看行事曆。")
        original = [copy.deepcopy(find_session(trial, sid)) for sid in ids]
        for sid in ids:
            s = find_session(trial, sid)
            s["status"], s["pinned"] = "moved", True
            s["split_same_day"] = True
        message = f"已把 {len(ids)} 段重複的目標時段補排到其他日期。"
    elif action == "optimize":
        if args:
            raise ValueError("一鍵重排不需要參數。")
        message = "已重新整理未來的讀書時段。"
    else:
        if set(args) - {"session_id", "goal_id"}:
            raise ValueError("補排參數有誤。")
        missed = core.missed_sessions(trial, t)
        if args.get("session_id"):
            s = find_session(trial, args["session_id"])
            if s not in missed:
                raise ValueError("這段已處理或不是待補排的時段。")
            missed = [s]
        elif args.get("goal_id"):
            g = find_goal(trial, args["goal_id"])
            missed = [s for s in missed if s["goal_id"] == g["id"]]
        if not missed:
            raise ValueError("沒有需要補排的時段。")
        original = copy.deepcopy(missed)
        for s in missed:
            s["status"], s["pinned"] = "moved", True
        message = f"已補排 {len(missed)} 段讀書時段。"

    work = []
    for source in original:
        s = find_session(trial, source["id"])
        g = find_goal(trial, s["goal_id"])
        length = core.minutes(s["end"]) - core.minutes(s["start"])
        if action == "report_session":
            if s["status"] == "done" or args.get("stage_done") or g.get("done"):
                continue
            length = s.get("remaining_minutes", length - int(s.get("done_minutes", 0)))
        work.append((source, length))
        if action != "move_sessions":
            _free_makeup_hours(trial, s, length)
    if slots is not None:
        if not isinstance(slots, list) or any(not isinstance(s, dict) for s in slots):
            raise ValueError("補排時段格式有誤。")
        if len(slots) != len(work) or {s.get("source_id") for s in slots} != {s["id"] for s, _ in work}:
            raise ValueError("補排時段不完整，請重新預覽。")
    placements = []
    for source, length in work:
        if slots is not None:
            chosen = next(s for s in slots if s["source_id"] == source["id"])
            chosen = _makeup_slot(trial, source, length, chosen, action == "move_sessions")
        else:
            chosen = None
            for i in range(15):
                d = t + timedelta(days=i)
                lo, hi = core.window(trial["settings"], d)
                occupied = core.day_busy(trial, d, include_study_windows=True) + [(core.minutes(s["start"]), core.minutes(s["end"]))
                    for s in trial["sessions"] if s["date"] == d.isoformat() and s["status"] in ("planned", "done", "partial")]
                floor = core.now_minute(trial["settings"]) if d == t else None
                lo = max(lo, floor or 0, core.minutes(source["end"]) if source["date"] == d.isoformat() else 0)
                start = core.first_fit(lo, hi, occupied, length)
                if start is None:
                    continue
                try:
                    chosen = _makeup_slot(trial, source, length, {"date": d.isoformat(), "start": core.hhmm(start)}, action == "move_sessions")
                    break
                except ValueError:
                    continue
            if chosen is None:
                if action == "move_sessions":
                    raise ValueError("接下來兩週內找不到能把這些時段分開的日期，原安排會保留。")
                raise ValueError("未來兩週、截止日前找不到足夠的空檔，請先調整可讀書時間或目標。")
        n = int(trial.get("next_session", 1))
        trial["next_session"] = n + 1
        new = {"id": f"s{n}", "goal_id": source["goal_id"], **chosen, "stage": source.get("stage"),
               "status": "planned", "pinned": True, "from": source["id"]}
        if (action == "move_sessions" or args.get("remaining_minutes") is not None) and find_goal(trial, source["goal_id"])["type"] == "weekly":
            # 跨週補排仍屬於原週的安排，不能在原週自動再生出同一份工作。
            new["makeup_week"] = core.session_week(source)
        trial["sessions"].append(new)
        find_session(trial, source["id"]).setdefault("makeup_ids", []).append(new["id"])
        g = find_goal(trial, source["goal_id"])
        placements.append({"source_id": source["id"], "goal": g["title"], "from": source, "to": dict(new), "minutes": length})
    replan(trial, cause=action, stable=action != "optimize")
    # 原始回報是過去的時段，不會包含在一般的未來排程 diff 裡，另外保留明確的前後日期。
    changes = core.diff_sessions(data["sessions"], trial["sessions"], trial["goals"], t)
    preview = {"revision": makeup_revision(data), "message": message, "placements": placements,
               "changes": changes, "sessions": trial["sessions"],
               "min_date": t.isoformat(), "max_date": (t + timedelta(days=14)).isoformat()}
    if action == "optimize":
        preview.update(optimize_reasons(data, trial, changes))
    return trial, preview


def plan_metrics(data: dict) -> dict:
    """排程好不好的幾個指標：排不進去的時數、最滿那天的時數、同一天重複讀同一目標的次數、用到幾天。"""
    t_iso = today(data).isoformat()
    per_day: dict[str, float] = {}
    per_goal_day: dict[tuple, int] = {}
    for s in data["sessions"]:
        if s["status"] == "planned" and s["date"] >= t_iso:
            per_day[s["date"]] = per_day.get(s["date"], 0) + core.session_hours(s)
            per_goal_day[(s["goal_id"], s["date"])] = per_goal_day.get((s["goal_id"], s["date"]), 0) + 1
    busiest = max(per_day.items(), key=lambda kv: kv[1], default=(None, 0))
    return {"shortfall": round(sum((data.get("plan") or {}).get("shortfall", {}).values()), 1),
            "busiest": round(busiest[1], 1), "busiest_day": busiest[0],
            "repeats": sum(1 for n in per_goal_day.values() if n > 1), "days": len(per_day)}


def optimize_reasons(before_data: dict, after_data: dict, changes: dict) -> dict:
    """一鍵重排的「為什麼」：比較重排前後的指標，用規則寫成白話理由（不用 LLM）。"""
    b, a = plan_metrics(before_data), plan_metrics(after_data)
    reasons, warnings = [], []
    if a["shortfall"] < b["shortfall"]:
        reasons.append(f"原本有 {b['shortfall']:g} 小時排不進截止日前，重排後"
                       + ("全部排得進去" if not a["shortfall"] else f"只差 {a['shortfall']:g} 小時"))
    elif a["shortfall"] > b["shortfall"]:
        warnings.append(f"排不進去的時數會從 {b['shortfall']:g} 變成 {a['shortfall']:g} 小時")
    if a["busiest"] < b["busiest"] - 0.25:
        reasons.append(f"最滿的一天從 {b['busiest']:g} 小時降到 {a['busiest']:g} 小時，不會擠在同一天")
    elif a["busiest"] > b["busiest"] + 0.25:
        warnings.append(f"最滿的一天會從 {b['busiest']:g} 變成 {a['busiest']:g} 小時")
    if a["repeats"] < b["repeats"]:
        reasons.append(f"同一天重複讀同一個目標從 {b['repeats']} 次減到 {a['repeats']} 次")
    if a["days"] > b["days"] and a["shortfall"] <= b["shortfall"]:
        reasons.append(f"讀書時間分散到 {a['days']} 天（原本 {b['days']} 天），每天都有一點")
    moved = bool(changes["moves"] or changes["added"] or changes["removed"])
    if not moved:
        verdict = "same"
    elif reasons and not warnings:
        verdict = "better"
    elif reasons:
        verdict = "mixed"
    else:
        verdict = "no_gain"
        reasons.append("主要是依截止日先後重新排列，指標沒有明顯變好，可以不用改")
    return {"verdict": verdict, "reasons": reasons, "warnings": warnings, "metrics": {"before": b, "after": a},
            "kept_note": "你固定過、已完成或補排過的時段不會動。"}


def preview_makeup(data: dict, action: str, args: dict, slots: list[dict] | None = None) -> dict:
    return _prepare_makeup(data, action, args, slots)[1]


def confirm_makeup(data: dict, action: str, args: dict, revision: str, slots: list[dict]) -> dict:
    if action != "plan" and revision != makeup_revision(data):
        raise ValueError("行事曆已更新，請重新預覽補排時間再確認。")
    trial, result = _prepare_makeup(data, action, args, slots)
    if revision != result["revision"]:
        raise ValueError("行事曆已更新，請重新預覽再確認。")
    data.clear()
    data.update(trial)
    return result


def set_blocked_ranges(data: dict, ranges: list[dict]) -> None:
    if not isinstance(ranges, list) or len(ranges) > 100:
        raise ValueError("不能讀書的日期需是日期區間清單，一次最多 100 段。")
    normalized, days, ids = [], set(), set()
    for raw in ranges:
        if not isinstance(raw, dict):
            raise ValueError("日期區間格式有誤。")
        start = core.parse_date(raw.get("start"))
        end = core.parse_date(raw.get("end") or raw.get("start"))
        if end < start or (end - start).days >= 366:
            raise ValueError("結束日期不可早於開始日期，每段日期區間最多一年。")
        rid = str(raw.get("id") or uuid4().hex[:12])[:80]
        if rid in ids:
            raise ValueError("日期區間重複，請重新加入。")
        ids.add(rid)
        title = " ".join(str(raw.get("title") or "").split())[:40]
        normalized.append({"id": rid, "start": start.isoformat(), "end": end.isoformat(), "title": title})
        days.update((start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1))
    events = [e for e in data["events"] if not e.get("block_range_id")]
    for r in normalized:
        if r["title"]:
            events.append({"id": f"blocked-{r['id']}", "title": r["title"], "kind": "event", "date": r["start"],
                           "end_date": r["end"], "start": "00:00", "end": "23:59", "all_day": True,
                           "block_range_id": r["id"], "place": "", "participants": [], "priority": "normal", "notes": ""})
    data["settings"]["blocked_ranges"] = normalized
    data["settings"]["blocked_dates"] = sorted(days)
    data["events"] = events


def _ranges_from_dates(data: dict, dates: list[str]) -> list[dict]:
    """兼容舊的單日 API：保留仍在範圍內的行程名稱，移除的日期不再占住行事曆。"""
    remaining = set(dates)
    ranges = []
    for old in data["settings"].get("blocked_ranges") or []:
        days = sorted(d for d in remaining if old["start"] <= d <= old["end"])
        blocks = []
        for day in days:
            if blocks and core.parse_date(day) == core.parse_date(blocks[-1][1]) + timedelta(days=1):
                blocks[-1][1] = day
            else:
                blocks.append([day, day])
        for i, (start, end) in enumerate(blocks):
            ranges.append({"id": old["id"] if i == 0 else f"{old['id']}-{i}", "start": start, "end": end, "title": old["title"]})
        remaining.difference_update(days)
    ranges.extend({"id": f"date-{d}", "start": d, "end": d, "title": ""} for d in sorted(remaining))
    return ranges


def update_settings(data: dict, weekday_hours: float | None = None, weekend_hours: float | None = None,
                    max_goal_hours_per_day: float | None = None, session_minutes: int | None = None,
                    weekday_window: list[str] | None = None, weekend_window: list[str] | None = None,
                    blocked_dates: list[str] | None = None, today: str | None = None,
                    checkin_time: str | None = None, weekday_windows: list[list[str]] | None = None,
                    weekend_windows: list[list[str]] | None = None, blocked_ranges: list[dict] | None = None) -> str:
    trial = copy.deepcopy(data)
    s = trial["settings"]
    if checkin_time is not None:
        s["checkin_time"] = core.check_time(checkin_time)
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
            s[key] = core.normalize_windows([val])[0]
            s[key + "s"] = None
    for key, val in (("weekday_windows", weekday_windows), ("weekend_windows", weekend_windows)):
        if val is not None:
            s[key] = core.normalize_windows(val)
            if s[key]:
                s[key[:-1]] = [s[key][0][0], s[key][-1][1]]
    if blocked_ranges is not None:
        set_blocked_ranges(trial, blocked_ranges)
    elif blocked_dates is not None:
        dates = sorted({core.parse_date(d).isoformat() for d in blocked_dates})
        set_blocked_ranges(trial, _ranges_from_dates(trial, dates))
    if today is not None:
        s["today"] = core.parse_date(today).isoformat() if today else None
    data["settings"] = s
    data["events"] = trial["events"]
    return "排程條件已更新。"


ACTIONS = {"add_event": add_event, "add_events": add_events, "update_event": update_event,
           "delete_event": delete_event, "add_goal": add_goal, "update_goal": update_goal,
           "delete_goal": delete_goal, "set_goal_stages": set_goal_stages, "mark_session": mark_session,
           "report_session": report_session,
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
    seq = (data.get("changes") or {}).get("seq")
    replan(data, cause=action)
    ch = data.get("changes") or {}
    if ch.get("seq") != seq:  # 這次操作讓讀書時段變了：直接寫進回覆，不會默默挪走
        ch["message"] = message
        focus = args.get("goal_id") or (data["goals"][-1]["id"] if action == "add_goal" else None)
        text = core.describe_changes(ch, focus_goal=focus)
        if text:
            message += f"\n讀書時段調整：{text}。"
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
    ch = core.diff_sessions(data["sessions"], trial["sessions"], trial["goals"], today(trial))
    out = {"valid": True, "message": message, "verdict": verdict, "new_issues": new, "resolved_issues": resolved,
           "sessions_added": len(fa - fb), "sessions_removed": len(fb - fa), "moves": ch["moves"],
           "added": ch["added"], "removed": ch["removed"]}
    # 新增目標／改階段：附上這個目標每個階段實際會排在哪幾天（階段視窗可以即時預覽日期）
    gid = args.get("goal_id") if action == "set_goal_stages" else trial["goals"][-1]["id"] if action == "add_goal" else None
    if gid:
        g = next(x for x in trial["goals"] if x["id"] == gid)
        out["goal_plan"] = {
            "stages": [{"title": st["title"], "hours": st.get("hours"), "start": st.get("start"), "end": st.get("end")}
                       for st in g.get("stages") or []],
            "sessions": [{"stage": x.get("stage"), "date": x["date"], "start": x["start"], "end": x["end"]}
                         for x in trial["sessions"] if x["goal_id"] == gid and x["status"] == "planned" and x["date"] >= t_iso],
            "shortfall": (trial.get("plan") or {}).get("shortfall", {}).get(gid, 0)}
    return out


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
    others = [m for m in sim["moves"]]  # 存檔前就告訴使用者：哪幾段讀書時間會挪到哪裡
    return {"valid": True, "conflicts": conflicts, "sessions_moved": len(others) + len(sim["removed"]),
            "moves": others, "removed": sim["removed"], "slots": slots}


# ---------- 匯入驗證（截圖辨識結果先過這裡，再給使用者確認） ----------

def _import_clashes(data: dict, e: dict) -> list[str]:
    s, t = core.minutes(e["start"]), core.minutes(e["end"])
    out = []
    for x in data["events"]:
        if x.get("time_pending") or core.overlaps_ok(x, e):
            continue
        same_day = core.occurs_on(x, core.parse_date(e["date"])) if e.get("date") else x.get("weekday") == e.get("weekday")
        if same_day and core.minutes(x["start"]) < t and s < core.minutes(x["end"]):
            out.append(x["title"])
    return out


# 輔大節次時間；截圖上讀不到節次時間表時才用（圖上有的會蓋過這裡）
DEFAULT_PERIODS = {"D1": ("08:10", "09:00"), "D2": ("09:10", "10:00"), "D3": ("10:10", "11:00"),
                   "D4": ("11:10", "12:00"), "DN": ("12:40", "13:30"), "D5": ("13:40", "14:30"),
                   "D6": ("14:40", "15:30"), "D7": ("15:40", "16:30"), "D8": ("16:40", "17:30"),
                   "E0": ("17:40", "18:30")}
_ROOM_CODE = re.compile(r"^[A-Z]{1,3}\s?\d{3,4}[A-Z]?$")  # BS440、ES601、LM411 這類教室代號
_CJK = re.compile(r"[一-鿿]")


def _period_table(periods: Any) -> dict[str, tuple[str, str]]:
    table = dict(DEFAULT_PERIODS)
    if isinstance(periods, dict):
        for code, span in periods.items():
            if isinstance(span, (list, tuple)) and len(span) == 2:
                try:
                    table[str(code).strip().upper()] = _span(span[0], span[1])
                except ValueError:
                    continue
    return table


def _apply_periods(raw: dict, table: dict[str, tuple[str, str]]) -> tuple[dict, str]:
    """課表寫節次（D2～D4）時，時間由程式查節次表換算，不讓模型自己猜。"""
    codes = raw.get("periods")
    if isinstance(codes, str):
        codes = re.findall(r"[A-Za-z]+\d*|\d+", codes)
    if not isinstance(codes, list) or not codes:
        return raw, ""
    codes = [str(c).strip().upper() for c in codes]
    first, last = codes[0], codes[-1]
    if first not in table or last not in table:
        return raw, ""
    start, end = table[first][0], table[last][1]
    if core.minutes(end) <= core.minutes(start):
        return raw, ""
    label = first if first == last else f"{first}–{last}"
    return {**raw, "start": start, "end": end}, f"依節次 {label} 換算"


def _same_slot(a: dict, b: dict) -> bool:
    if a.get("weekday") != b.get("weekday") or a.get("date") != b.get("date"):
        return False
    return core.minutes(a["start"]) < core.minutes(b["end"]) and core.minutes(b["start"]) < core.minutes(a["end"])


def validate_events(data: dict, items: list[Any], periods: dict | None = None) -> dict[str, Any]:
    """把 LLM 從截圖讀到的行程逐筆驗證；合格的整理好，不合格的說明原因。不寫入。
    periods 是圖上的節次時間表（例如 {"D2": ["09:10", "10:00"]}），行程有寫節次時用它換算時間。"""
    if not isinstance(items, list):
        raise ValueError("items 需是清單")
    table = _period_table(periods)
    valid, rejected = [], []
    for raw in items[:MAX_IMPORT]:
        if not isinstance(raw, dict):
            rejected.append({"item": raw, "reason": "格式不是物件"})
            continue
        if _ROOM_CODE.match(str(raw.get("title") or "").strip()):
            rejected.append({"item": raw, "reason": "看起來是教室代號，不是行程名稱"})
            continue
        raw, note = _apply_periods(raw, table)
        try:
            e = build_event(data, raw)
        except ValueError as exc:
            rejected.append({"item": raw, "reason": str(exc)})
            continue
        valid.append((e, note))
    # 同一門課的中英文名稱常被讀成兩筆：同一時段有中文名的就保留中文名，英文那筆併掉（仍列出，使用者可以勾回來）
    kept: list[tuple[dict, str]] = []
    for e, note in valid:
        twin = next((k for k, _ in valid if k is not e and _same_slot(k, e)
                     and _CJK.search(k["title"]) and not _CJK.search(e["title"])), None)
        if twin is not None:
            rejected.append({"item": e, "reason": f"英文課名，已併入「{twin['title']}」"})
        elif any(k["title"] == e["title"] and k["start"] == e["start"] and _same_slot(k, e) for k, _ in kept):
            rejected.append({"item": e, "reason": "同一張圖重複讀到"})
        else:
            kept.append((e, note))
    out = []
    for e, note in kept:
        dup = any(x["title"] == e["title"] and x["start"] == e["start"] and x.get("date") == e.get("date")
                  and x.get("weekday") == e.get("weekday") for x in data["events"])
        clash = [] if dup else _import_clashes(data, e)  # 和現有行程撞期的先標出來，確認畫面就看得到
        # 同一張圖裡互相重疊，通常是讀錯時間或節次，也要標出來
        batch = [k["title"] for k, _ in kept if k is not e and _same_slot(k, e)]
        out.append({**e, "duplicate": dup, "conflicts": clash[:3], "batch_conflicts": batch[:3], "note": note})
    return {"valid": out, "rejected": rejected}


# ---------- 改期協調（Coordinator 用） ----------

def propose_reschedule(data: dict, event_id: str, candidates: list[dict]) -> dict[str, Any]:
    """對每個候選時段試算「把行程移過去」的影響，依新增問題數排序。不寫入。"""
    e = find_event(data, event_id)
    if core.is_weekly(e) or e.get("all_day"):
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
        slot = {k: c[k] for k in ("date", "start_time", "end_time", "available_from", "available_until") if k in c}
        options.append({"slot": slot,
                        "apply": {"tool": "update_event", "args": args},
                        "new_issues": [i["message"] for i in sim["new_issues"]],
                        "resolved": [i["message"] for i in sim["resolved_issues"]],
                        "sessions_moved": len(sim["moves"]) + len(sim["removed"]),
                        "moves": sim["moves"], "removed": sim["removed"]})
    options.sort(key=lambda o: (len(o["new_issues"]), -len(o["resolved"]), o["sessions_moved"]))
    return {"event": {"id": e["id"], "title": e["title"], "participants": e.get("participants", [])},
            "original": original, "options": options[:5]}


def get_reschedule_proposal(data: dict, event_id: str) -> dict | None:
    event = find_event(data, event_id)
    proposal = data.get("reschedule_proposals", {}).get(event["id"])
    if proposal is None:
        return None
    public = {k: v for k, v in proposal.items() if k != "source"}
    return {**public, "stale": proposal["source"] != event}


def save_reschedule_proposal(data: dict, event_id: str, expected_event: dict, slots: list[dict],
                             reason: str = "", replace_id: str = "", replace_revision: int = 0) -> dict:
    event = find_event(data, event_id)
    if event != expected_event:
        raise ValueError("原行程已更新，請重新開啟改期協調。")
    if event["kind"] != "event" or core.is_weekly(event) or event.get("all_day"):
        raise ValueError("固定的課或考試不能用改期協調移動。")
    current = get_reschedule_proposal(data, event["id"])
    if ((current or {}).get("id", "") != replace_id
            or (current or {}).get("revision", 0) != replace_revision):
        raise ValueError("改期單已更新，請重新開啟後再建立新方案。")
    original = {"date": event["date"], "start_time": event["start"], "end_time": event["end"]}
    candidates = []
    for slot in slots[:10]:
        if all(slot.get(key) == value for key, value in original.items()) or slot in candidates:
            continue
        try:
            _check_reschedule_slot(data, event, slot, whole_window=True)
        except (KeyError, ValueError):
            continue
        candidates.append(slot)
    if not candidates:
        raise ValueError("沒有可用的新時段，請重新尋找。")
    suggested = propose_reschedule(data, event["id"], candidates)
    proposal = {"id": uuid4().hex, "revision": 0, "source": copy.deepcopy(event),
                "event": suggested["event"], "members": list(dict.fromkeys(event.get("participants") or [])),
                "original": original, "options": suggested["options"][:3], "reason": reason.strip()[:60],
                "replies": {}}
    data.setdefault("reschedule_proposals", {})[event["id"]] = proposal
    return {k: v for k, v in proposal.items() if k != "source"}


def _current_proposal(data: dict, event_id: str, proposal_id: str, revision: int) -> dict:
    proposal = data.get("reschedule_proposals", {}).get(event_id)
    if not proposal or proposal["id"] != proposal_id or proposal["revision"] != revision:
        raise ValueError("改期單已變更或已套用，請重新開啟後確認。")
    if proposal["source"] != find_event(data, event_id):
        raise ValueError("原行程已更新，請重新找候選時段並向組員確認。")
    return proposal


def save_reschedule_replies(data: dict, event_id: str, proposal_id: str,
                            revision: int, replies: dict[str, list[int]]) -> dict:
    proposal = _current_proposal(data, event_id, proposal_id, revision)
    if set(replies) - set(proposal["members"]):
        raise ValueError("回覆中有不在這張改期單的參與者。")
    for options in replies.values():
        if not isinstance(options, list) or any(type(n) is not int or not 1 <= n <= len(proposal["options"])
                                                for n in options):
            raise ValueError("回覆含有無效的方案編號。")
    proposal["replies"] = {name: sorted(set(options)) for name, options in replies.items()}
    proposal["revision"] += 1
    return {k: v for k, v in proposal.items() if k != "source"}


def _check_reschedule_slot(data: dict, event: dict, slot: dict, *, whole_window: bool = False) -> None:
    day = core.parse_date(slot["date"])
    start = core.minutes(core.check_time(slot["start_time"]))
    end = core.minutes(core.check_time(slot["end_time"]))
    duration = core.minutes(event["end"]) - core.minutes(event["start"])
    if end - start != duration:
        raise ValueError("候選時段的長度與原行程不符。")
    current_day = today(data)
    now = core.now_minute(data["settings"])
    if day < current_day or (day == current_day and now is not None and start <= now):
        raise ValueError("這個時段已經過了，請重新選時間。")
    if whole_window:
        available_from, available_until = core.reschedule_window(slot)
        lower = core.minutes(core.check_time(available_from))
        upper = core.minutes(core.check_time(available_until))
        if not lower <= start < end <= upper:
            raise ValueError("試算時間須在候選空檔內。")
        start, end = lower, upper
    if any(lo < end and start < hi for lo, hi in core.day_busy(data, day, event["id"])):
        raise ValueError("這個時段現在已被占用，請重新找候選時段。")


def apply_reschedule(data: dict, event_id: str, proposal_id: str, revision: int, option: int) -> str:
    proposal = _current_proposal(data, event_id, proposal_id, revision)
    if not 1 <= option <= len(proposal["options"]):
        raise ValueError("找不到這個改期方案。")
    if any(option not in proposal["replies"].get(name, []) for name in proposal["members"]):
        raise ValueError("這個時段還沒有所有組員確認可以出席。")
    slot = proposal["options"][option - 1]["slot"]
    _check_reschedule_slot(data, proposal["source"], slot)
    message = apply(data, "update_event", {"event_id": event_id, "date": slot["date"],
                                           "start": slot["start_time"], "end": slot["end_time"]})
    del data["reschedule_proposals"][event_id]
    return message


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
