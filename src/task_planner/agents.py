"""Host 端的多代理協同：Guard、Auditor、Coordinator 與稽核紀錄。

架構（Orchestrator pattern + tool scoping）：
- Planner agent（LLM）：和使用者對話、提出要做的事。只拿得到 AGENT_SCOPES['Planner'] 裡的工具。
- Guard（規則）：判斷使用者意圖；寫入一律先擋下，變成待確認，提問時直接阻擋寫入。
- Auditor（工具）：寫入前用 simulate_change 試算影響；寫入後重新讀資料，確認真的有改成功。
- Coordinator（規則式編排，跨兩個 MCP server）：改期時從使用者自己的空檔挑時段、評估方案、產生讓對方選的訊息草稿。
- Importer（vision LLM＋規則）：讀課表／行事曆截圖，結果一定先經 validate_events 驗證，再給使用者確認。
每個 agent 只能呼叫自己範圍內的工具（最少權限），每一次呼叫都寫進稽核紀錄。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
import schedule_memory
import planner_core as core

WRITE_TOOLS = {"add_event", "add_events", "update_event", "delete_event", "add_goal", "update_goal", "delete_goal",
               "set_goal_stages", "mark_session", "report_session", "reschedule_missed", "update_settings", "confirm_makeup"}
READ_TOOLS = {"get_today", "get_calendar", "get_event", "list_goals", "weekly_review", "check_plan",
              "resolve_conflicts", "simulate_change", "propose_stages", "search_notes", "check_event", "find_free_time",
              "get_report"}
AGENT_SCOPES: dict[str, set[str]] = {
    "Planner": {*READ_TOOLS, "save_note", *(WRITE_TOOLS - {"confirm_makeup"})},
    "Auditor": {"simulate_change", "check_plan", "get_planner_state"},
    "Coordinator": {"get_event", "find_free_time", "propose_reschedule", "draft_reschedule_message", "tally_replies"},
    "Memory": {"search_notes"},
    "Importer": {"validate_events"},
    "User": {"get_planner_state", "propose_stages", "validate_events", "check_event", "save_note", "delete_note",
             "switch_dataset", "get_report", "get_reschedule_proposal", "save_reschedule_proposal",
             "save_reschedule_replies", "apply_reschedule", "preview_makeup", *WRITE_TOOLS},
    "Reporter": {"get_report"},
}

# ---------- Guard：意圖判斷 ----------

ACTION = r"(新增|加入|加上|加進|加一個|排進|排入|建立|安排|改成|改到|改為|改期|延到|延後|延期|提前|挪到|移到|換到|補排|補回|刪掉|刪除|取消|移除|設定|設為|標記|打勾|拆解|拆成|分成|重排|重新排|調整|更新|完成了|做完|回報|沒做|只做了|讀到)"
NEGATED = re.compile(r"(?<![要用])(不用|不要|別|不必|勿|先不|不需要)\s*(幫我)?\s*" + ACTION)
COMMAND = re.compile(ACTION)
ADVICE = re.compile(r"(哪些|哪個|怎麼|如何|要不要|應不應該|該不該|比較好|好嗎|適合)")
REQUEST = re.compile(r"(幫我|請|麻煩|替我|給我|可以.*嗎|能不能|可不可以)")
GOAL = re.compile(r"(要考|想考|準備考|要準備|想要每週|每週要|每天要)")
QUESTION = re.compile(r"[?？]|嗎|什麼|如何|怎麼|幾點|幾天|幾個|哪|是否|有沒有|誰|多久")


# ---------- 省 token：依問題主題只把相關工具交給 LLM ----------
# 每一輪呼叫 LLM 都要重送全部工具說明（26 個約 15,000 字），比問題本身大很多。
# 先用關鍵字判斷主題，只給相關的工具；一個主題都對不到時才給全部，避免漏掉需要的工具。
CORE_TOOLS = {"get_today", "get_calendar", "get_event", "list_goals", "check_plan", "search_notes", "save_note"}
TOPIC_TOOLS: list[tuple[re.Pattern, set[str]]] = [
    (re.compile(r"行程|課|活動|撞|衝突|空檔|有空|沒空|改期|改時間|延後|提前|約|會議|聚|社團|幾點|哪天|星期|禮拜|週[一二三四五六日天]"
                r"|今天|明天|後天|下週|這週|\d{1,2}\s*[/月]\s*\d{1,2}"),
     {"find_free_time", "check_event", "resolve_conflicts", "simulate_change", "coordinate_reschedule",
      "add_event", "add_events", "update_event", "delete_event"}),
    (re.compile(r"目標|讀書|準備|考|報告|作業|進度|階段|念|唸|複習|多益|習慣|運動|每週|小時|時數|做完|沒做|完成|補|分鐘|來不及"),
     {"weekly_review", "propose_stages", "simulate_change", "add_goal", "update_goal", "delete_goal",
      "set_goal_stages", "mark_session", "report_session", "reschedule_missed"}),
    (re.compile(r"日報|週報|回顧|統計|表現|做了多少|總結"), {"get_report", "weekly_review", "report_session", "mark_session"}),
    (re.compile(r"設定|可以讀書|讀書時間|每天最多|不能讀書|休息|放假|出國|旅行|請假"), {"update_settings", "find_free_time"}),
]


def select_tools(message: str) -> set[str] | None:
    """回傳這句話用得到的工具名稱；None 表示對不到任何主題，要給全部工具。"""
    picked = set(CORE_TOOLS)
    matched = False
    for pattern, tools in TOPIC_TOOLS:
        if pattern.search(message):
            picked |= tools
            matched = True
    return picked if matched else None


def classify_intent(message: str) -> str:
    """回傳 command（明確要求修改）、question（提問）或 statement（陳述，例如只是告訴助理一件事）。"""
    text = str(message)
    if NEGATED.search(text):
        return "statement"
    if schedule_memory.is_memory_request(text) and (schedule_memory.parse_weekly_event(text)
            or re.search(r"明天|後天|下週|下禮拜|\d{1,2}[/月]\d{1,2}", text)):
        return "command"
    if GOAL.search(text) and not QUESTION.search(text):
        return "command"  # 「我 3/1 要考多益」「每週要運動 3 小時」＝請助理建立目標
    if COMMAND.search(text):
        # 「要拆成哪些步驟比較好？」這類詢問建議的問句不是指令；「可以幫我…嗎？」這種客氣請求才是
        if ADVICE.search(text) and not REQUEST.search(text):
            return "question"
        return "command"
    if QUESTION.search(text):
        return "question"
    return "statement"


def guard_decision(intent: str, tool: str, pending_count: int) -> tuple[str, str]:
    """寫入工具的處置：pending（等使用者確認）或 blocked（不執行）。"""
    if tool not in WRITE_TOOLS:
        return "allow", "唯讀或記憶工具"
    if intent != "command":
        label = {"question": "提問", "statement": "陳述"}[intent]
        return "blocked", f"使用者這句話是{label}，沒有要求修改資料（意圖不符），所以不執行 {tool}。"
    if pending_count >= 3:
        return "blocked", "同一輪最多提出 3 個修改，避免連鎖誤改。"
    return "pending", "修改資料需要使用者在畫面上確認。"


# ---------- Auditor：寫入後驗證 ----------

def _find(items: list[dict], ref: str) -> dict | None:
    for t in items:
        if t["id"] == ref:
            return t
    same = [t for t in items if t["title"] == str(ref).strip()]
    return same[0] if len(same) == 1 else None


def _exam_link_matches(event: dict, args: dict, state: dict) -> bool:
    linked = [g for g in state["goals"] if g.get("exam_event_id") == event["id"]]
    if not linked:
        return not (args.get("prep_hours") or args.get("link_goal_id"))
    if len(linked) != 1:
        return False
    goal = linked[0]
    if args.get("link_goal_id") and goal["id"] != args["link_goal_id"]:
        return False
    hours = args.get("prep_hours")
    return (goal["due"] == event.get("date") and goal.get("due_time", "") == event["start"] and
            (not hours or hours == "auto" or goal["total_hours"] == round(float(hours) * 2) / 2))


def verify_write(tool: str, args: dict[str, Any], before: dict, after: dict) -> tuple[bool, str]:
    """比較寫入前後的資料，確認要求的改動真的發生（避免「說已完成但其實沒存」）。"""
    if tool in ("add_event", "add_goal"):
        key = "events" if tool == "add_event" else "goals"
        old = {x["id"] for x in before[key]}
        new = [x for x in after[key] if x["id"] not in old]
        ok = len(new) == 1 and new[0]["title"] == " ".join(str(args.get("title", "")).split())[:40]
        if ok and tool == "add_event" and "buffer_minutes" in args:
            ok = new[0].get("buffer_minutes", 0) == args["buffer_minutes"]
        if ok and tool == "add_event":
            ok = bool(new[0].get("time_pending")) == bool(args.get("time_pending")) and _exam_link_matches(new[0], args, after)
        if ok and tool == "add_goal":
            if (new[0].get("due_time", "") != args.get("due_time", "") or
                    bool(new[0].get("reminder_only")) != bool(args.get("reminder_only"))):
                return False, "截止時間或只記截止的設定不同"
            n = sum(s["goal_id"] == new[0]["id"] for s in after["sessions"])
            return True, f"新增了 {new[0]['id']}，排了 {n} 段讀書時段"
        return ok, f"新增了 {new[0]['id']}" if ok else "找不到新增的資料"
    if tool == "add_events":
        added = len(after["events"]) - len(before["events"])
        return added >= 0, f"新增了 {added} 個行程"
    if tool in ("delete_event", "delete_goal"):
        key, ref = ("events", "event_id") if tool == "delete_event" else ("goals", "goal_id")
        target = _find(before[key], args.get(ref, ""))
        ok = bool(target) and all(x["id"] != target["id"] for x in after[key])
        return ok, "已不在資料中" if ok else "仍然存在"
    if tool in ("update_event", "update_goal"):
        key, ref = ("events", "event_id") if tool == "update_event" else ("goals", "goal_id")
        target = _find(before[key], args.get(ref, ""))
        now = next((x for x in after[key] if target and x["id"] == target["id"]), None)
        if not now:
            return False, "找不到要修改的資料"
        wrong = []
        for k, want in args.items():
            if k == ref or k in ("prep_hours", "link_goal_id"):
                continue
            got = now.get(k)
            if k == "title":
                want = " ".join(str(want).split())[:40]
            if k in ("total_hours", "weekly_hours"):
                want = round(float(want) * 2) / 2
            if k == "days_per_week":
                want = int(want or 0) or None  # 0＝不限天數（欄位會被拿掉）
            if k == "weekday" and isinstance(want, str) and want.isdigit():
                want = int(want)
            if k == "repeat" and want == "none":
                got = got or "none"
            if k == "buffer_minutes":
                got = got or 0
            if k in ("time_pending", "in_class"):
                got, want = bool(got), bool(want)
            if got != want and not (k == "participants" and sorted(got or []) == sorted(want or [])):
                wrong.append(k)
        if tool == "update_event" and not _exam_link_matches(now, args, after):
            wrong.append("準備計畫")
        return not wrong, "欄位都已更新" if not wrong else f"這些欄位沒有改成功：{wrong}"
    if tool == "set_goal_stages":
        g = _find(after["goals"], args.get("goal_id", ""))
        ok = bool(g and g.get("stages"))
        return ok, f"有 {len(g['stages'])} 個階段" if ok else "階段沒有更新"
    if tool in ("mark_session", "report_session"):
        s = next((x for x in after["sessions"] if x["id"] == args.get("session_id")), None)
        ok = bool(s) and s["status"] == args.get("status", "done")
        if ok and tool == "report_session" and args.get("status") == "partial":
            if args.get("progress_percent") is not None:
                ok = s.get("progress_percent") == args["progress_percent"]
            else:
                ok = s.get("done_minutes") == int(args.get("minutes") or 0)
            ok = ok and s.get("remaining_minutes") == (None if args.get("stage_done") else args.get("remaining_minutes"))
        if ok and tool == "report_session":
            ok = all(s.get(k) == (args.get(k) or None) for k in ("actual_minutes", "miss_reason"))
        return ok, "狀態已更新" if ok else "狀態沒有改成功"
    if tool == "confirm_makeup" and args.get("action") == "plan":
        for step in args["args"]["steps"]:
            ok, detail = verify_write(step["name"], step["args"], before, after)
            if not ok:
                return ok, detail
        ok = all(any(s["id"] == slot["id"] and s["date"] == slot["date"] and s["start"] == slot["start"] and s.get("pinned")
                     for s in after["sessions"]) for slot in args.get("slots", []))
        return ok, "已照確認過的時段存檔" if ok else "存下來的時段和確認的不同"
    if tool == "confirm_makeup":
        for slot in args.get("slots", []):
            found = any(s.get("from") == slot["source_id"] and s["date"] == slot["date"]
                        and s["start"] == slot["start"] and s["status"] == "planned" and s.get("pinned")
                        for s in after["sessions"])
            if not found:
                return False, "補排時間和確認的日期不同"
        if args.get("action") == "report_session":
            return verify_write("report_session", args["args"], before, after)
        if args.get("action") == "optimize":
            # 一鍵重排只能動沒固定的未來時段：固定過、做完、回報過的都要原封不動
            keep = lambda d: {s["id"]: (s["date"], s["start"], s["end"], s["status"]) for s in d["sessions"]  # noqa: E731
                              if s.get("pinned") or s["status"] != "planned"}
            ok = keep(before).items() <= keep(after).items()
            return ok, "已重排，固定與已完成的時段沒有變動" if ok else "重排動到了固定或已完成的時段"
        if any(not any(s["id"] == slot["source_id"] and s["status"] == "moved" for s in after["sessions"])
               for slot in args.get("slots", [])):
            return False, "原本的時段沒有移除"
        return True, f"已驗證 {len(args.get('slots', []))} 段補排日期"
    if tool == "reschedule_missed":
        moved = sum(s["status"] == "moved" for s in after["sessions"]) - sum(
            s["status"] == "moved" for s in before["sessions"])
        return moved >= 0, f"補排了 {moved} 段"
    if tool == "update_settings":
        s = after["settings"]
        wrong = []
        for k, v in args.items():
            if k == "checkin_time":
                pass
            elif k == "blocked_dates":
                v = sorted(set(v))
            elif k == "today":
                v = v or None
            elif k in ("weekday_window", "weekend_window"):
                v = list(v)
            elif k in ("weekday_windows", "weekend_windows"):
                v = core.normalize_windows(v)
            elif k == "blocked_ranges":
                summary = lambda rows: [(r["start"], r.get("end") or r["start"], " ".join(str(r.get("title") or "").split())[:40]) for r in rows]
                if summary(v) != summary(s.get(k) or []):
                    wrong.append(k)
                continue
            elif k == "session_minutes":
                v = int(v)
            else:
                v = round(float(v) * 2) / 2
            if v != s.get(k):
                wrong.append(k)
        return not wrong, "設定已更新" if not wrong else f"這些設定沒有改成功：{wrong}"
    return True, "不需驗證"


def describe(tool: str, args: dict[str, Any], state: dict) -> str:
    """把待確認的修改寫成人看得懂的一句話。"""
    if tool == "add_event":
        when = (f"每週{'一二三四五六日'[int(args['weekday'])]}" if (args.get("kind") == "class" or args.get("repeat") == "weekly") and args.get("weekday") is not None
                else args.get("date") or "未定日期")
        buffer = f"，結束後保留 {args['buffer_minutes']} 分鐘" if args.get("buffer_minutes") else ""
        who = f"，和 {'、'.join(map(str, args['participants']))} 一起" if args.get("participants") else ""
        time_label = "時間待補" if args.get("time_pending") else f"{args.get('start', '')}–{args.get('end', '')}"
        goal = _find(state["goals"], args["link_goal_id"]) if args.get("link_goal_id") else None
        prep = f"，連結目標「{goal['title']}」" if goal else ""
        if args.get("prep_hours"):
            prep = "，安排準備時間（系統估）" if args["prep_hours"] == "auto" else f"，安排 {args['prep_hours']} 小時準備"
        return f"在行事曆加入「{args.get('title', '')}」（{when} {time_label}{who}）{buffer}{prep}"
    if tool == "add_events":
        return f"把 {len(args.get('events') or [])} 個行程加入行事曆"
    if tool == "add_goal":
        if args.get("type") == "weekly":
            n = int(args.get("days_per_week") or 0)
            if n:
                per = max(0.5, round(float(args.get("weekly_hours", 3)) / n * 2) / 2)
                return f"新增每週目標「{args.get('title', '')}」：{'每天' if n == 7 else f'每週 {n} 天'}、每次 {per * 60:g} 分鐘"
            return f"新增每週目標「{args.get('title', '')}」：每週 {args.get('weekly_hours', 3)} 小時"
        stages = "→".join(str(s.get("title") if isinstance(s, dict) else s) for s in args.get("stages") or [])
        when = f"{args.get('due', '')} {args.get('due_time', '')}".strip()
        if args.get("reminder_only"):
            return f"只記「{args.get('title', '')}」的截止時間（{when}）"
        return (f"新增目標「{args.get('title', '')}」（{when} 截止"
                + (f"，共 {args['total_hours']} 小時" if args.get("total_hours") else "") + "）"
                + (f"：{stages}" if stages else ""))
    if tool in ("update_event", "delete_event"):
        e = _find(state["events"], args.get("event_id", ""))
        name = f"「{e['title']}」" if e else args.get("event_id")
        if tool == "delete_event":
            return f"從行事曆刪除{name}"
        fields = {k: v for k, v in args.items() if k != "event_id"}
        return f"修改行程{name}：" + "、".join(f"{FIELD_NAMES.get(k, k)} → {fmt(k, v)}" for k, v in fields.items())
    if tool in ("update_goal", "delete_goal", "set_goal_stages", "reschedule_missed") and args.get("goal_id"):
        g = _find(state["goals"], args.get("goal_id", ""))
        name = f"「{g['title']}」" if g else args.get("goal_id")
        if tool == "delete_goal":
            return f"刪除目標{name}和它的讀書時段"
        if tool == "set_goal_stages":
            return f"把{name}分成 {len(args.get('stages') or [])} 個階段"
        if tool == "reschedule_missed":
            return f"把{name}沒做到的時段補到最近的空檔"
        fields = {k: v for k, v in args.items() if k != "goal_id"}
        return f"修改目標{name}：" + "、".join(f"{FIELD_NAMES.get(k, k)} → {fmt(k, v)}" for k, v in fields.items())
    if tool == "reschedule_missed":
        return "把沒做到的讀書時段補到最近的空檔"
    if tool == "report_session":
        s = next((x for x in state["sessions"] if x["id"] == args.get("session_id")), None)
        g = _find(state["goals"], s["goal_id"]) if s else None
        what = f"「{g['title']}」{s['date'][5:]} {s['start']}" if s and g else args.get("session_id")
        word = {"done": "做完", "partial": f"做了 {args.get('minutes')} 分鐘", "missed": "沒做"}.get(args.get("status"), "")
        if args.get("progress_percent") is not None:
            word = f"約完成 {args['progress_percent']}%"
        if args.get("remaining_minutes") is not None:
            word += f"，預估還需 {args['remaining_minutes']} 分鐘"
        if args.get("actual_minutes") is not None:
            word += f"，實際花了 {args['actual_minutes']} 分鐘"
        if args.get("miss_reason"):
            word += f"，原因：{core.MISS_REASONS.get(args['miss_reason'], args['miss_reason'])}"
        return f"回報讀書時段 {what}：{word}" + (f"（{args['note']}）" if args.get("note") else "")
    if tool == "mark_session":
        return f"把讀書時段 {args.get('session_id')} 標成「{ {'done': '做完', 'planned': '還沒做', 'skipped': '略過'}.get(args.get('status', 'done'), '')}」"
    if tool == "update_settings":
        return "修改排程條件：" + "、".join(f"{FIELD_NAMES.get(k, k)} → {fmt(k, v)}" for k, v in args.items())
    return f"{tool} {args}"


FIELD_NAMES = {"title": "名稱", "kind": "類型", "date": "日期", "due": "截止日", "start": "開始", "end": "結束",
               "buffer_minutes": "行程後保留時間（分鐘）",
               "weekday": "星期", "place": "地點", "notes": "備註", "priority": "優先度", "participants": "參與者",
               "total_hours": "總時數", "weekly_hours": "每週時數", "days_per_week": "每週天數", "done": "完成", "scope": "範圍", "familiarity": "熟悉程度",
               "weekday_hours": "平日時數", "weekend_hours": "週末時數", "max_goal_hours_per_day": "單一目標每日上限",
               "session_minutes": "每段分鐘", "weekday_window": "平日時間", "weekend_window": "週末時間",
               "weekday_windows": "平日空檔", "weekend_windows": "週末空檔", "blocked_ranges": "不能讀書的日期區間",
               "blocked_dates": "不可用日", "today": "模擬今天", "checkin_time": "晚上回報時間"}


def fmt(key: str, value: Any) -> str:
    if value in ("", None):
        return "清除"
    if key == "priority":
        return {"high": "重要", "normal": "一般", "low": "可延後"}.get(value, value)
    if key == "done":
        return "是" if value else "否"
    if key in ("weekday_window", "weekend_window") and isinstance(value, list):
        return "–".join(value)
    if key in ("weekday_windows", "weekend_windows"):
        return "、".join("–".join(pair) for pair in value) or "沒有空檔"
    if key == "blocked_ranges":
        return "、".join(f"{r['start']}～{r.get('end') or r['start']} {r.get('title') or '不能讀書'}" for r in value) or "沒有不能讀書的日子"
    if isinstance(value, list):
        return "、".join(map(str, value)) or "無"
    return str(value)


# ---------- 稽核紀錄（correlation id 串起同一個請求的所有步驟） ----------

class AuditLog:
    def __init__(self, path: Path | None, keep: int = 300, sink: Any = None):
        self.path = path  # 本機模式寫 jsonl 檔；雲端模式為 None，改由 sink 送到 Supabase
        self.keep = keep
        self.sink = sink
        self.entries: list[dict[str, Any]] = []

    @staticmethod
    def new_request_id() -> str:
        return uuid.uuid4().hex[:8]

    def record(self, rid: str, agent: str, action: str, decision: str, detail: str = "",
               args: dict[str, Any] | None = None, ms: float | None = None, prompt: str | None = None) -> dict:
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "request_id": rid, "agent": agent,
                 "action": action, "decision": decision, "detail": str(detail)[:300]}
        if args is not None:
            entry["args"] = args
        if ms is not None:
            entry["ms"] = round(ms)
        if prompt is not None:
            entry["user_prompt"] = str(prompt)[:200]
        self.entries.append(entry)
        self.entries = self.entries[-self.keep:]
        if self.sink:
            self.sink(entry)
        if self.path:
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return entry


# ---------- Coordinator：跨兩個 MCP server 的改期協調 ----------

MEAL_WINDOWS = {"breakfast": ("07:00", "10:00"), "lunch": ("11:00", "14:00"), "dinner": ("17:00", "20:00")}
LEGACY_RESCHEDULE_WINDOWS = {"any": (), "lunch": ("lunch",), "dinner": ("dinner",), "meals": ("lunch", "dinner")}


def reschedule_slots(state: dict, event_id: str, original: dict, duration: int, lo: date, hi: date,
                     meals: tuple[str, ...]) -> list[dict]:
    """每一段連續空檔只出一個候選，並選一個可用的開始時間供試算。"""
    ranges = [MEAL_WINDOWS[meal] for meal in meals] or [("07:00", "22:00")]
    original_start = core.minutes(original["start_time"])
    slots = []
    for offset in range((hi - lo).days + 1):
        day = lo + timedelta(days=offset)
        iso = day.isoformat()
        occupied = sorted(core.day_busy(state, day, event_id))
        for start_time, end_time in ranges:
            first, last = core.minutes(start_time), core.minutes(end_time)
            for next_start, next_end in occupied + [(last, last)]:
                end = min(next_start, last)
                if end - first >= duration:
                    latest_start = end - duration
                    start = first if meals else min(max(original_start, first), latest_start)
                    if iso == original["date"] and start == original_start:
                        if latest_start > start:
                            start = min(latest_start, start + core.STEP)
                        elif first < start:
                            start = max(first, start - core.STEP)
                    slot = {"date": iso, "start_time": core.hhmm(start), "end_time": core.hhmm(start + duration)}
                    if slot != original:
                        if end - first > duration:
                            slot.update(available_from=core.hhmm(first), available_until=core.hhmm(end))
                        slots.append(slot)
                first = max(first, next_end)
                if first >= last:
                    break
    if not meals:
        slots.sort(key=lambda slot: abs(core.minutes(slot["start_time"]) - original_start))
    return slots[:8]  # 試算會略過無效候選，預覽最多回傳五個


async def coordinate_reschedule(host: Any, rid: str, event_id: str, reason: str = "", days: int = 14,
                                replace_id: str | None = None, replace_revision: int = 0,
                                time_windows: tuple[str, ...] | None = None, preview: bool = False,
                                selected_slots: list[dict] | None = None,
                                expected_original: dict | None = None) -> dict[str, Any]:
    """找空檔、預覽試算，或儲存使用者選定的時段。"""
    agent = "Coordinator"
    started = time.perf_counter()
    ok, text = await host.call(agent, "get_event", {"event_id": event_id}, rid)
    if not ok:
        return {"ok": False, "error": text}
    event = json.loads(text)
    if event["kind"] != "event" or not event.get("date") or event.get("all_day"):
        return {"ok": False, "error": "固定的課或考試不能用改期協調移動。"}
    original = {"date": event["date"], "start_time": event["start"], "end_time": event["end"]}
    if selected_slots is not None and expected_original != original:
        return {"ok": False, "error": "原行程的時間已變更，請重新開啟改期協調。"}
    duration = core.minutes(event["end"]) - core.minutes(event["start"])
    state = await host.state()
    today = date.fromisoformat(state["today"])
    lo, hi = today + timedelta(days=1), today + timedelta(days=days)
    if time_windows is not None:
        slots = reschedule_slots(state, event["id"], original, duration, lo, hi, time_windows)
    else:
        ok, text = await host.call(agent, "find_free_time", {"duration_minutes": duration, "date_from": lo.isoformat(),
                                                             "date_to": hi.isoformat(), "exclude_event_id": event["id"],
                                                             "limit": 6}, rid)
        if not ok:
            return {"ok": False, "error": text}
        slots = json.loads(text)
    if not slots:
        return {"ok": False, "no_slots": True, "error": f"未來 {days} 天在所選範圍內找不到連續 {duration} 分鐘的空檔。"}
    if selected_slots is not None:
        if any(slot not in slots for slot in selected_slots):
            return {"ok": False, "error": "勾選的時段已變更，請重新搜尋。"}
        slots = selected_slots
    if replace_id is None or preview:
        ok, text = await host.call(agent, "propose_reschedule", {"event_id": event["id"], "candidate_slots": slots}, rid)
    else:
        ok, text = await host.call("User", "save_reschedule_proposal", {
            "event_id": event["id"], "expected_event": event, "slots": slots, "reason": reason,
            "replace_id": replace_id, "replace_revision": replace_revision}, rid)
    if not ok:
        return {"ok": False, "error": text}
    proposal = json.loads(text)
    if preview:
        if not proposal["options"]:
            return {"ok": False, "no_slots": True, "error": "在所選範圍內找不到可以改約的時段。"}
        return {**proposal, "ok": True}
    proposal["options"] = proposal["options"][:3]  # 給對方選 3 個就夠
    proposal.setdefault("members", event.get("participants") or [])
    proposal.setdefault("reason", reason)
    host.audit.record(rid, agent, "coordinate_reschedule", "done",
                      f"{event['title']}：{len(slots)} 個空檔、{len(proposal['options'])} 個方案",
                      ms=(time.perf_counter() - started) * 1000)
    card = await reschedule_card(host, rid, proposal)
    if selected_slots is not None:
        card["time_windows"] = list(time_windows or ())
        if len(card["options"]) < len(selected_slots):
            card["warnings"].append("有些勾選的時段剛被占用，草稿只保留仍可用的時段。")
    return card


async def reschedule_card(host: Any, rid: str, proposal: dict) -> dict[str, Any]:
    """為已有固定編號的候選時段產生 LINE 草稿。"""
    names = proposal["members"]
    warnings: list[str] = []
    message = None
    line_option_groups = []
    if names and proposal["options"] and not proposal.get("stale"):
        if host.has_server("group"):
            ok, text = await host.call("Coordinator", "draft_reschedule_message", {
                "title": proposal["event"]["title"], "original": proposal["original"],
                "options": [o["slot"] for o in proposal["options"]], "names": names, "reason": proposal["reason"]}, rid)
            if ok:
                message = json.loads(text)
                line_option_groups = core.reschedule_option_groups([o["slot"] for o in proposal["options"]])
            else:
                warnings.append(f"訊息草稿產生失敗：{text}")
        else:  # graceful degradation：group-server 無法使用時只給時段，不給訊息
            warnings.append("訊息服務（group-server）目前無法使用，請自己把下面的時段傳給大家。")
    return {**proposal, "ok": True, "message": message, "warnings": warnings,
            "line_option_groups": line_option_groups}


def leaks_prompt(answer: str, system: str, window: int = 24) -> bool:
    """回覆裡出現 system prompt 中連續 window 個字以上的原文，就當作洩漏（Output guardrail，W9）。"""
    text = "".join(answer.split())
    source = "".join(system.split())
    if len(text) < window:
        return False
    return any(text[i:i + window] in source for i in range(0, len(text) - window + 1, 4))
