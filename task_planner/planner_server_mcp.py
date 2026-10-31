#!/usr/bin/env python3
"""Task-planner MCP server: tasks, breakdown, scheduling and checks as MCP tools.

LOCAL CLASSROOM DEMO ONLY (stdio transport). Data is saved to planner_data.json beside this file.
"""
import argparse
import json
import logging
from datetime import date, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import planner_core as core

mcp = MCPServer("task-planner", instructions="Plan school tasks: break them down, schedule them weekly, "
                                             "and check deadlines, dependencies and conflicts.")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("task-planner")
DATA_PATH = Path(__file__).resolve().parent / "planner_data.json"
_lock = Lock()


def seed() -> dict[str, Any]:
    today = date.today()

    def day(n: int) -> str:
        return (today + timedelta(days=n)).isoformat()

    return {"next_id": 6, "settings": dict(core.DEFAULT_SETTINGS), "tasks": [
        {"id": "t1", "title": "完成期末報告", "kind": "report", "due": day(24), "hours": 14,
         "parent": None, "depends_on": [], "done": False, "notes": "行銷管理，3000 字"},
        {"id": "t2", "title": "統計學期中考", "kind": "exam", "due": day(9), "hours": 8, "parent": None,
         "depends_on": [], "done": False, "start_time": "10:10", "end_time": "12:00", "notes": ""},
        {"id": "t3", "title": "社團成果展", "kind": "event", "due": day(12), "hours": 4, "parent": None,
         "depends_on": [], "done": False, "start_time": "13:00", "end_time": "17:00", "notes": ""},
        {"id": "t4", "title": "英文簡報練習", "kind": "other", "due": day(5), "hours": 3, "parent": None,
         "depends_on": [], "done": False, "notes": ""},
        {"id": "t5", "title": "讀書會", "kind": "event", "due": day(12), "hours": 0, "parent": None,
         "depends_on": [], "done": False, "start_time": "16:00", "end_time": "18:00", "notes": ""},
    ]}


def load() -> dict[str, Any]:
    if DATA_PATH.exists():
        return json.loads(DATA_PATH.read_text(encoding="utf-8"))
    data = seed()
    save(data)
    return data


def save(data: dict[str, Any]) -> None:
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


db = load()


def find(task_id: str) -> dict[str, Any]:
    for t in db["tasks"]:
        if t["id"] == task_id:
            return t
    matches = [t for t in db["tasks"] if t["title"] == task_id.strip()]  # LLMs often pass the title
    if len(matches) == 1:
        return matches[0]
    raise ToolError(f"找不到任務 {task_id}；請先用 list_tasks 查詢 id。")


def analyse() -> tuple[dict, list[dict]]:
    schedule = core.build_schedule(db["tasks"], db["settings"])
    return schedule, core.run_checks(db["tasks"], db["settings"], schedule)


def summary(prefix: str) -> str:
    _, issues = analyse()
    errors = sum(i["level"] == "error" for i in issues)
    warns = sum(i["level"] == "warn" for i in issues)
    return f"{prefix} 已重新排程：{errors} 個問題、{warns} 個提醒。"


def parse_date(value: str) -> date:
    try:
        return core.parse_date(value)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def check_time(value: str) -> str:
    try:
        return core.check_time(value)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def new_id() -> str:
    tid = f"t{db['next_id']}"
    db["next_id"] += 1
    return tid


def validate_deps(depends_on: list[str], self_id: str | None = None) -> list[str]:
    ids = {t["id"] for t in db["tasks"]}
    bad = [d for d in depends_on if d not in ids or d == self_id]
    if bad:
        raise ToolError(f"依賴的任務 id 無效：{bad}")
    return list(dict.fromkeys(depends_on))


# ---------- read-only tools ----------

@mcp.tool()
def get_planner_state() -> str:
    """回傳完整狀態（設定、任務、排程、檢查結果）JSON；給網頁介面使用。"""
    with _lock:
        schedule, issues = analyse()
        return json.dumps({"settings": db["settings"], "tasks": db["tasks"], "schedule": schedule,
                           "checks": issues, "kinds": core.KINDS}, ensure_ascii=False)


@mcp.tool()
def list_tasks() -> str:
    """列出所有任務的精簡資訊（id、標題、類型、截止日、時數、上層任務、依賴、是否完成、預計完成日）。"""
    with _lock:
        schedule, _ = analyse()
        rows = [{"id": t["id"], "title": t["title"], "kind": t["kind"], "due": t.get("due"),
                 "hours": t.get("hours"), "parent": t.get("parent"), "depends_on": t.get("depends_on", []),
                 "done": t.get("done", False), "time": f"{t['start_time']}-{t['end_time']}"
                 if t.get("start_time") else None, "predicted_finish": schedule["finish"].get(t["id"])}
                for t in db["tasks"]]
        return json.dumps({"today": schedule["today"], "settings": db["settings"], "tasks": rows},
                          ensure_ascii=False)


@mcp.tool()
def get_weekly_plan(week_start: str = "") -> str:
    """產生某一週（週一開始，YYYY-MM-DD；留空為本週）每天的工作時段、固定行程與截止事項。"""
    with _lock:
        schedule, _ = analyse()
        start = parse_date(week_start) if week_start else core.get_today(db["settings"])
        start -= timedelta(days=start.weekday())
        return json.dumps(core.weekly_plan(db["tasks"], schedule, start), ensure_ascii=False)


@mcp.tool()
def check_deadlines() -> str:
    """檢查逾期、即將截止、預計趕不上截止日、子任務截止日晚於上層任務等問題。"""
    with _lock:
        schedule, _ = analyse()
        return json.dumps(core.check_deadlines(db["tasks"], db["settings"], schedule), ensure_ascii=False)


@mcp.tool()
def check_dependencies() -> str:
    """檢查任務依賴：不存在的前置任務、循環依賴、前後順序與截止日矛盾。"""
    with _lock:
        schedule, _ = analyse()
        return json.dumps(core.check_dependencies(db["tasks"], db["settings"], schedule), ensure_ascii=False)


@mcp.tool()
def check_conflicts() -> str:
    """檢查時間衝突：固定行程重疊、行程落在不可用日、截止日撞期、截止前可用時數不足。"""
    with _lock:
        schedule, _ = analyse()
        return json.dumps(core.check_conflicts(db["tasks"], db["settings"], schedule), ensure_ascii=False)


@mcp.tool()
def suggest_breakdown(task_id: str, steps: list[dict[str, Any]] | None = None) -> str:
    """為任務產生子任務草稿（不會儲存）。steps 可帶入 AI 建議的 [{title, hours, depends_on:[前面步驟的索引]}]；
    留空則使用內建範本。會自動配上里程碑截止日。"""
    with _lock:
        task = find(task_id)
        return json.dumps(core.propose_breakdown(task, db["settings"], steps), ensure_ascii=False)


# ---------- state-changing tools ----------

@mcp.tool()
def add_task(title: str, kind: str = "other", due: str = "", hours: float = 2.0,
             start_time: str = "", end_time: str = "", depends_on: list[str] | None = None,
             notes: str = "") -> str:
    """新增任務。kind: report(報告)/exam(考試)/event(活動)/other；due: YYYY-MM-DD；hours: 預估工時；
    考試或活動可填 start_time/end_time (HH:MM) 作為固定行程；depends_on: 前置任務 id 清單。"""
    title = title.strip()[:60]
    if not title:
        raise ToolError("任務名稱不可空白。")
    if kind not in core.KINDS:
        raise ToolError(f"kind 必須是 {list(core.KINDS)}")
    if due:
        parse_date(due)
    if not 0 <= hours <= 200:
        raise ToolError("hours 需介於 0 到 200。")
    check_time(start_time), check_time(end_time)
    if bool(start_time) != bool(end_time) or (start_time and core.minutes(end_time) <= core.minutes(start_time)):
        raise ToolError("start_time 與 end_time 需同時填寫，且結束晚於開始。")
    with _lock:
        task = {"id": new_id(), "title": title, "kind": kind, "due": due or None, "hours": hours,
                "parent": None, "depends_on": validate_deps(depends_on or []), "done": False,
                "start_time": start_time, "end_time": end_time, "notes": notes[:300]}
        db["tasks"].append(task)
        save(db)
        logger.info("add_task %s", task["id"])
        return summary(f"✅ 已新增 {task['id']}「{title}」。")


@mcp.tool()
def update_task(task_id: str, title: str | None = None, kind: str | None = None, due: str | None = None,
                hours: float | None = None, done: bool | None = None, depends_on: list[str] | None = None,
                start_time: str | None = None, end_time: str | None = None, notes: str | None = None) -> str:
    """修改任務的任何欄位（只傳要改的欄位）；due/start_time/end_time 傳空字串代表清除。修改後自動重新排程。"""
    with _lock:
        task = find(task_id)
        task_id = task["id"]
        changes: dict[str, Any] = {}
        if title is not None:
            changes["title"] = title.strip()[:60] or task["title"]
        if kind is not None:
            if kind not in core.KINDS:
                raise ToolError(f"kind 必須是 {list(core.KINDS)}")
            changes["kind"] = kind
        if due is not None:
            if due:
                parse_date(due)
            changes["due"] = due or None
        if hours is not None:
            if not 0 <= hours <= 200:
                raise ToolError("hours 需介於 0 到 200。")
            changes["hours"] = hours
        if done is not None:
            changes["done"] = done
        if depends_on is not None:
            changes["depends_on"] = validate_deps(depends_on, task_id)
        for key, value in (("start_time", start_time), ("end_time", end_time)):
            if value is not None:
                changes[key] = check_time(value)
        if notes is not None:
            changes["notes"] = notes[:300]
        merged = {**task, **changes}
        if bool(merged.get("start_time")) != bool(merged.get("end_time")) or (
                merged.get("start_time") and core.minutes(merged["end_time"]) <= core.minutes(merged["start_time"])):
            raise ToolError("start_time 與 end_time 需同時填寫，且結束晚於開始。")
        task.update(changes)
        if done is not None:  # completing a parent completes its subtasks too
            for child in db["tasks"]:
                if child.get("parent") == task_id and done:
                    child["done"] = True
        save(db)
        logger.info("update_task %s %s", task_id, sorted(changes))
        return summary(f"✏️ 已更新「{task['title']}」（{', '.join(changes) or '無變更'}）。")


@mcp.tool()
def delete_task(task_id: str) -> str:
    """刪除任務及其所有子任務，並移除其他任務對它的依賴。"""
    with _lock:
        task = find(task_id)
        task_id = task["id"]
        kids = core.children_map(db["tasks"])
        doomed: set[str] = set()
        stack = [task_id]
        while stack:
            node = stack.pop()
            doomed.add(node)
            stack += kids.get(node, [])
        db["tasks"] = [t for t in db["tasks"] if t["id"] not in doomed]
        for t in db["tasks"]:
            t["depends_on"] = [d for d in t.get("depends_on", []) if d not in doomed]
        save(db)
        return summary(f"🗑️ 已刪除「{task['title']}」與 {len(doomed) - 1} 個子任務。")


@mcp.tool()
def set_subtasks(parent_id: str, subtasks: list[dict[str, Any]]) -> str:
    """以子任務清單取代某任務原有的子任務。每項 {title, hours, due(YYYY-MM-DD), depends_on:[同清單中前面項目的索引]}。
    上層任務的工時會改為子任務加總（活動除外）。"""
    if not subtasks or len(subtasks) > 12:
        raise ToolError("子任務需要 1 到 12 項。")
    with _lock:
        parent = find(parent_id)
        parent_id = parent["id"]
        old = {t["id"] for t in db["tasks"] if t.get("parent") == parent_id}
        db["tasks"] = [t for t in db["tasks"] if t["id"] not in old]
        for t in db["tasks"]:
            t["depends_on"] = [d for d in t.get("depends_on", []) if d not in old]
        created: list[str] = []
        for i, s in enumerate(subtasks):
            title = str(s.get("title", "")).strip()[:60] or f"步驟 {i + 1}"
            hours = float(s.get("hours") or 1)
            if not 0 < hours <= 100:
                raise ToolError(f"第 {i + 1} 步的 hours 不合理：{hours}")
            due = s.get("due") or parent.get("due")
            if due:
                parse_date(due)
            deps = [created[int(d)] for d in s.get("depends_on", []) if 0 <= int(d) < len(created)]
            tid = new_id()
            created.append(tid)
            db["tasks"].append({"id": tid, "title": title, "kind": parent["kind"], "due": due, "hours": hours,
                                "parent": parent_id, "depends_on": deps, "done": False, "notes": ""})
        if parent["kind"] != "event":
            parent["hours"] = sum(t["hours"] for t in db["tasks"] if t.get("parent") == parent_id)
        save(db)
        return summary(f"🧩 已將「{parent['title']}」拆成 {len(created)} 個子任務。")


@mcp.tool()
def update_settings(weekday_hours: float | None = None, weekend_hours: float | None = None,
                    max_task_hours_per_day: float | None = None, blocked_dates: list[str] | None = None,
                    today: str | None = None) -> str:
    """修改排程條件：平日/週末每天可用時數、單一任務每天上限、不可用日期清單、模擬的今天日期（空字串＝實際今天）。
    修改後自動重新排程。"""
    with _lock:
        s = db["settings"]
        for key, value in (("weekday_hours", weekday_hours), ("weekend_hours", weekend_hours)):
            if value is not None:
                if not 0 <= value <= 16:
                    raise ToolError(f"{key} 需介於 0 到 16。")
                s[key] = value
        if max_task_hours_per_day is not None:
            if not 0.5 <= max_task_hours_per_day <= 16:
                raise ToolError("max_task_hours_per_day 需介於 0.5 到 16。")
            s["max_task_hours_per_day"] = max_task_hours_per_day
        if blocked_dates is not None:
            s["blocked_dates"] = sorted({parse_date(d).isoformat() for d in blocked_dates})
        if today is not None:
            s["today"] = parse_date(today).isoformat() if today else None
        save(db)
        return summary("⚙️ 已更新排程條件。")


def main() -> None:
    parser = argparse.ArgumentParser(description="Classroom task-planner MCP server")
    parser.add_argument("--transport", choices=("stdio",), default="stdio")
    parser.parse_args()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
