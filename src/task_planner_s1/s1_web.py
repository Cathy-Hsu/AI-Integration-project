"""System 1 prototype: the LLM does every planning step via prompt engineering. No MCP, no tools, no validation.

The browser keeps the task list; each feature sends it to the LLM as plain text and asks for JSON back:
  /api/breakdown  split a task into steps        /api/plan   weekly schedule for 7 days
  /api/check      deadline/dependency/conflicts  /api/chat   free chat that may change tasks/settings
  /api/timetable  read a timetable photo with a vision model (the user confirms the result before it is added)
Whatever JSON the model returns is used as-is (dates, hours and conflicts are never re-computed), which is
exactly what the mid-term flaw diagnosis examines. Compare with ../task_planner (System 2, MCP).
Every call is appended to s1_log.jsonl as raw material for the AI Verification Log.

Run:  .venv_mcp\\Scripts\\python.exe src\\task_planner_s1\\s1_web.py   ->  http://127.0.0.1:8001
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from openai import AsyncAzureOpenAI, AsyncOpenAI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent
# override：自動重新載入時沿用的是舊環境變數，要蓋掉才看得到改過的 .env（例如切換 LLM_PROVIDER）
load_dotenv(ROOT.parents[1] / ".env", override=True)  # 專案根目錄的 .env
load_dotenv(ROOT / ".env", override=True)
MODEL = os.getenv("CLOUDFLARE_MODEL", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")
VISION_MODEL = os.getenv("CLOUDFLARE_VISION_MODEL", "@cf/meta/llama-4-scout-17b-16e-instruct")
SERVER_VERSION = "2026-11-02-slots"  # 前端會比對；改了 API 格式就換一個，提醒使用者重開伺服器
MAX_IMAGE_CHARS = 8_000_000  # data-URL length; the page shrinks photos to ~1600px before sending
LOG_PATH = ROOT / "s1_log.jsonl"
HISTORY_MESSAGES = 6  # chat only sends the last few messages; older context is silently dropped
TEMPERATURE = 0.2
MAX_TOKENS = 3000  # Workers AI's default output limit is short enough to cut a weekly-plan JSON in half
MIN_SLOT = 30  # 小於 30 分鐘的空檔不拿來排工作
CALENDAR_DAYS = 42  # date/weekday lookup table given to the model so it never has to compute weekdays
KINDS = {"report": "報告", "exam": "考試", "event": "活動", "other": "其他"}
WEEKDAYS = "一二三四五六日"

SYSTEM_PROMPT = ("你是「小日子任務簿」的任務規劃助理，協助大學生安排報告、考試與活動。"
                 "你必須只輸出一個完整、合法的 JSON 物件，不要輸出任何其他文字或 Markdown。"
                 "所有中文都直接寫出中文字，絕對不要使用 \\uXXXX 跳脫；任務名稱要和使用者說的或清單上的完全一致。"
                 "日期一律用 YYYY-MM-DD，並以「日曆對照」為準，不要自己推算星期幾。")
TIMETABLE_PROMPT = (
    "這是一張大學課表的圖片或截圖。表格的欄是星期，列是節次。\n"
    "第一步：讀出最左邊每一列的節次名稱和時間，依由上到下的順序填在 period_times。"
    "節次名稱照圖上寫的（可能是 1、2、3，也可能是 D1、D2、DN、D5、E0 之類），時間寫成 HH:MM-HH:MM；圖上沒寫時間就給空物件。\n"
    "第二步：一欄一欄讀（先讀完星期一整欄，再讀星期二……），找出每一個有課的格子。注意：\n"
    "- 一個格子（或上下合併的一大格）就是一門課。格子裡常有好幾行：中文課名、英文課名、必修/選修/課、老師、教室，"
    "這些都屬於同一門課，不要拆成好幾門；英文課名不要另外列成一門。\n"
    "- title 用中文課名，逐字照抄；沒有中文才用英文。\n"
    "- place 是格子裡的教室代碼（例如 BS440、LM503）。表格標題或上方的班級名稱、班級代碼不是教室，不要拿來填。\n"
    "- periods 是這個格子從上緣到下緣涵蓋的每一節，用 period_times 裡的節次名稱，例如 [\"D2\",\"D3\",\"D4\"]。"
    "合併的格子通常跨 2～4 節，請對照左邊的節次線仔細看格子的上下邊界。\n"
    "- weekday 用 1～7 代表星期一～星期日，依格子所在的欄決定。\n"
    "如果圖上直接寫時間而不是節次，periods 給空陣列，改填 start、end（HH:MM）。"
    "所有中文直接寫出中文字，不要用 \\uXXXX 跳脫。\n"
    '只輸出 JSON：{"period_times":{"D1":"08:10-09:00","D2":"09:10-10:00"},'
    '"classes":[{"title":"...","weekday":1,"periods":["D2","D3"],"start":"","end":"","place":"..."}]}'
)
BREAKDOWN_PROMPT = (
    "{context}\n\n請把任務 [{id}]「{title}」（{kind}，截止 {due}，預估 {hours} 小時，備註：{notes}）"
    "拆成 3 到 7 個具體可執行的子步驟（例如報告可拆成研究、撰寫、修改等）。"
    "每一步給預估時數（0.5 的倍數）、建議完成日期（YYYY-MM-DD，介於今天與截止日之間），"
    "depends_on 填必須先完成的前面步驟索引（從 0 開始）。\n"
    '輸出格式：{{"steps":[{{"title":"...","hours":2,"due":"YYYY-MM-DD","depends_on":[]}}]}}'
)
PLAN_PROMPT = (
    "今天是 {today}。請把下面的工作排進這 7 天的空檔。\n"
    "【要做的工作】（剩餘時數；有子任務的只列子任務）\n{work}\n"
    "【這 7 天的空檔】（已經扣掉課表、活動、考試和睡覺時間）\n{days}\n"
    "規則：\n"
    "1. 每段工作的 start、end 必須完全落在那天列出的某一個空檔內；同一天的工作不可以重疊。\n"
    "2. 每天所有段落加起來的時數，絕對不能超過那天的「最多」（例如最多 3 小時，就只能排 19:00-21:00 加 21:00-22:00 這樣合計 3 小時）；"
    "同一個工作每天最多 {per_task} 小時；每段至少 0.5 小時，用整點或半點。\n"
    "3. 截止日之後不要再排那個工作；「要先完成」的工作要排在前面。\n"
    "4. 截止日越早的越優先；把剩餘時數平均分散到截止日之前的可用日子，不要全部擠到最後一天。\n"
    "5. 「不可用」或「已經過去」的日子 items 給空陣列。\n"
    "6. 排不完、可能來不及的事寫在 warnings，一句一項，寫工作名稱不要寫 id；沒有就給空陣列。\n"
    '輸出格式：{{"days":[{{"date":"YYYY-MM-DD","items":[{{"task_id":"t1","start":"19:00","end":"21:00"}}]}}],'
    '"summary":"一句話總結這週的重點","warnings":[]}}'
)
CHECK_PROMPT = (
    # 舊版只問結論，模型幾乎都秒回 {"issues":[]}；改成先逐日列出 scan 再下結論，才會真的去比對
    "{context}\n\n請檢查這個計畫還行得通嗎。不要憑感覺，先逐日比對，再下結論。\n"
    "第一步 scan：把【接下來 7 天 AI 排的時段】依日期分組，每一天寫出：那天所有排的時段（含任務 id）、加總時數、"
    "那天的可用時數、那天星期幾的課表和那天的活動考試。\n"
    "第二步 依照 scan 逐條檢查，找到就列進 issues：\n"
    "1. deadline（會來不及）：某個時段的日期晚於該任務的截止日；剩下的時數塞不進截止前的可用時間；未完成的任務截止日已經過去。\n"
    "2. conflict（時間衝突）：時段和那天的課、活動、考試有交集；同一天兩個時段重疊；活動或考試和那天的課有交集；活動落在不可用日期。\n"
    "3. dependency（順序錯誤）：任務 A 需要先完成 B，但 A 的時段比 B 的最後一個時段還早或同時；依賴的任務截止比較晚。\n"
    "4. overload（單日超量）：某天加總時數超過那天的可用時數；同一任務一天超過上限。\n"
    "5. postpone（一直延期）：延期 2 次以上的任務，建議拆小一點或重估時數。\n"
    "時間有交集的判斷：A 開始 < B 結束 而且 B 開始 < A 結束。\n"
    "scan 裡看得到的問題都要列出，不要省略；全部檢查過、真的沒有才給空陣列。\n"
    "level 用 error（嚴重）、warn（提醒）或 info。task_id 填相關的任務或行程 id（t、e、c 開頭）。"
    "message 用一句白話直接對使用者說明問題（寫名稱和日期，不要寫 id）；suggestion 用一句話給具體可行的建議"
    "（例如「把讀書會改到 18:00 以後」「從這週開始每天先做 2 小時」）。\n"
    '輸出格式：{{"scan":[{{"date":"YYYY-MM-DD","slots":["15:30-16:30 t3"],"total_hours":1,"limit_hours":3,'
    '"fixed":["15:40-18:30 財務管理（課）"]}}],'
    '"issues":[{{"level":"error","category":"conflict","task_id":"e1","message":"...","suggestion":"..."}}]}}'
)
CHAT_PROMPT = (
    "{context}\n\n使用者說：{message}\n\n"
    "請回答使用者。只處理「這一則」訊息裡的新要求：之前對話中已經登記或修改過的，不要再輸出一次；"
    "清單上已經有的任務或行程也不要重複新增。單純發問（例如「這週該先做什麼」）時，所有 new_ 和 changes 都必須是空的。\n"
    "使用者提到的事分三種登記：\n"
    "1. new_tasks：有截止日、要花時間完成、什麼時候做由你安排的事（報告、作業、準備考試）。只填截止日 due 和預估時數 hours，不填時段。"
    "kind 選 report（報告、作業、論文）、exam（準備考試）或 other。"
    "hours 一定大於 0：使用者有說就照用，沒說就依類型估計（報告 12、作業 6、準備考試 10、其他 4）。\n"
    "2. new_events：某一天固定時段的單次行程（活動、會議、約會、考試本身），填 date、start、end（HH:MM），"
    "kind 選 event 或 exam。如果是考試，另外在 new_tasks 加一項「準備〇〇」，kind 為 exam、due 為考試日、hours 10。\n"
    "3. new_classes：每週固定的課或行程（「每週一 10 點到 12 點有資料庫課」），weekday 用 1～7 代表星期一～星期日，填 start、end。\n"
    "title 只寫事情本身的名稱，用使用者的原字詞，不要包含日期、時間或「要交」「有」等字"
    "（例如「11/4 交 AI 語言模型系統整合報告」→「AI 語言模型系統整合報告」、「下週三晚上 7 點到 9 點有讀書會」→「讀書會」）。"
    "依「本週／下週」範圍和日曆對照把日期換算成 YYYY-MM-DD（「下週三」就是「下週」範圍裡標(三)的那一天）。"
    "reply 用一句話說明登記了什麼、哪一天。\n"
    "如果使用者要求修改既有任務（截止日、時數、名稱、完成狀態）或條件（每天可用時數、不可用日期），"
    "把修改列在 task_changes / settings_changes。沒有的項目就給空陣列 / 空物件。\n"
    'new_tasks 每一項像 {{"title":"資料庫作業","kind":"report","due":"2026-12-05","hours":6,"notes":""}}；'
    'new_events 每一項像 {{"title":"讀書會","kind":"event","date":"2026-11-04","start":"19:00","end":"21:00"}}；'
    'new_classes 每一項像 {{"title":"資料庫系統","weekday":1,"start":"10:10","end":"12:00"}}；'
    'task_changes 每一項像 {{"task_id":"t1","due":"2026-12-20"}}，可改 title、due、hours、done；'
    "settings_changes 可含 weekday_hours、weekend_hours、max_task_hours_per_day、blocked_dates（日期陣列）。\n"
    '輸出格式：{{"reply":"給使用者的回覆","new_tasks":[],"new_events":[],"new_classes":[],"task_changes":[],"settings_changes":{{}}}}'
)

llm = None
LLM_KW: dict[str, Any] = {"temperature": TEMPERATURE, "max_tokens": MAX_TOKENS}
PROVIDER = os.getenv("LLM_PROVIDER", "cloudflare").strip().lower()
if PROVIDER == "azure" and os.getenv("AZURE_OPENAI_API_KEY") and os.getenv("AZURE_OPENAI_ENDPOINT"):
    # Cloudflare 免費額度用完時改用 Azure OpenAI（.env 的 LLM_PROVIDER=azure）
    # Foundry 給的是專案網址（…/api/projects/xxx），OpenAI 介面要用前面的資源網址
    llm = AsyncAzureOpenAI(api_key=os.getenv("AZURE_OPENAI_API_KEY"),
                           api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2025-04-01-preview"),
                           azure_endpoint=re.sub(r"/api/projects/.*$", "", os.getenv("AZURE_OPENAI_ENDPOINT", "")))
    MODEL = VISION_MODEL = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-5-mini")
    # gpt-5 系列不能調 temperature，輸出上限也包含推理 token，所以給大一點
    LLM_KW = {"max_completion_tokens": 16000, "reasoning_effort": "low"}
elif os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_API_TOKEN"):
    llm = AsyncOpenAI(base_url=f"https://api.cloudflare.com/client/v4/accounts/{os.getenv('CLOUDFLARE_ACCOUNT_ID')}/ai/v1",
                      api_key=os.getenv("CLOUDFLARE_API_TOKEN"))
chat_history: list[dict[str, str]] = []


# ---------- 時間與空檔（純程式計算） ----------

def to_min(t: Any) -> int | None:
    m = re.match(r"^\s*(\d{1,2})[:：](\d{2})", str(t or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def to_date(s: Any) -> date | None:
    try:
        return date.fromisoformat(str(s))
    except ValueError:
        return None


def md(d: date) -> str:
    return f"{d.month}/{d.day}"


def wd(d: date) -> str:
    return WEEKDAYS[d.weekday()]


class Data:
    """把前端送來的整包資料整理成方便計算的樣子。"""

    def __init__(self, body: dict[str, Any]):
        self.today = to_date(body.get("today")) or date.today()
        self.s = body.get("settings") or {}
        self.tasks = [t for t in body.get("tasks") or [] if isinstance(t, dict) and t.get("id")]
        self.by_id = {t["id"]: t for t in self.tasks}
        self.events = [e for e in body.get("events") or [] if isinstance(e, dict)]
        self.classes = [c for c in body.get("classes") or [] if isinstance(c, dict)]
        self.blocked = set(self.s.get("blocked_dates") or [])
        self.day_start = to_min(self.s.get("day_start")) or 9 * 60
        self.day_end = to_min(self.s.get("day_end")) or 23 * 60
        self.per_task = float(self.s.get("max_task_hours_per_day") or 3)
        # 今天的空檔從現在（進位到半點）開始；模擬日期時不知道現在幾點，就從作息開始算
        n = datetime.now()
        self.now_min = (n.hour * 60 + n.minute + 29) // 30 * 30 if self.today == date.today() else None

    def kids(self, tid: str) -> list[dict]:
        return [t for t in self.tasks if t.get("parent") == tid]

    def name(self, t: dict) -> str:
        p = self.by_id.get(t.get("parent") or "")
        return f"{p.get('title', '')} › {t.get('title', '')}" if p else str(t.get("title", ""))

    def remaining(self, t: dict) -> float:
        """剩餘時數；有子任務的看子任務加總。"""
        kids = self.kids(t["id"])
        if kids:
            return sum(self.remaining(k) for k in kids)
        if t.get("done"):
            return 0.0
        return max(0.0, float(t.get("hours") or 0) - float(t.get("done_hours") or 0))

    def leaves(self) -> list[dict]:
        """實際要排的工作：沒有子任務的任務（有子任務的就排子任務），且還有剩餘時數。"""
        return [t for t in self.tasks if not self.kids(t["id"]) and self.remaining(t) > 0]

    def fixed(self, d: date) -> list[tuple[int, int, str]]:
        out = []
        for c in self.classes:
            if int(c.get("weekday") or 0) == d.isoweekday():
                a, b = to_min(c.get("start")), to_min(c.get("end"))
                if a is not None and b is not None and b > a:
                    out.append((a, b, str(c.get("title", ""))))
        for e in self.events:
            if e.get("date") == d.isoformat():
                a, b = to_min(e.get("start")), to_min(e.get("end"))
                if a is not None and b is not None and b > a:
                    out.append((a, b, str(e.get("title", ""))))
        return sorted(out)

    def slots(self, d: date) -> list[tuple[int, int]]:
        """作息範圍扣掉課表、活動、考試之後的空檔。"""
        if d.isoformat() in self.blocked:
            return []
        out, cur = [], self.day_start
        if d == self.today and self.now_min is not None:
            cur = max(cur, self.now_min)
        for a, b, _ in self.fixed(d):
            if a > cur:
                out.append((cur, min(a, self.day_end)))
            cur = max(cur, b)
        if self.day_end > cur:
            out.append((cur, self.day_end))
        return [(a, b) for a, b in out if b - a >= MIN_SLOT]

    def cap(self, d: date) -> float:
        """那天最多能排幾小時：設定的上限和實際空檔取小的。"""
        limit = float(self.s.get("weekend_hours" if d.weekday() >= 5 else "weekday_hours") or 0)
        return round(min(limit, sum(b - a for a, b in self.slots(d)) / 60), 1)


# ---------- 排程 ----------

def plan_prompt(db: Data, start: date, already: dict[str, float]) -> tuple[str, list[date], bool]:
    days = [start + timedelta(days=i) for i in range(7)]
    lines = []
    for t in sorted(db.leaves(), key=lambda t: str(t.get("due") or "9999")):
        left = round(db.remaining(t) - float(already.get(t["id"]) or 0), 1)
        if left <= 0:
            continue
        due = to_date(t.get("due"))
        if due and due < start:
            note = "（已逾期，盡快完成）"
        elif due and due < db.today:
            note = "（已逾期）"
        else:
            note = ""
        line = f"- [{t['id']}] {db.name(t)}：剩 {left:g} 小時，截止 {t.get('due') or '未定'}{note}"
        deps = [f"[{d}]" for d in t.get("depends_on") or [] if d in db.by_id and db.remaining(db.by_id[d]) > 0]
        if deps:
            line += f"，要先完成 {'、'.join(deps)}"
        lines.append(line)
    day_lines = []
    for d in days:
        head = f"- {d.isoformat()}({wd(d)})："
        if d < db.today:
            day_lines.append(head + "已經過去")
        elif not db.slots(d):
            day_lines.append(head + "不可用")
        else:
            day_lines.append(head + f"最多 {db.cap(d):g} 小時；空檔 " + "、".join(f"{hhmm(a)}-{hhmm(b)}" for a, b in db.slots(d)))
    prompt = PLAN_PROMPT.format(today=f"{db.today.isoformat()}（星期{wd(db.today)}）", work="\n".join(lines) or "（沒有要做的工作）",
                                days="\n".join(day_lines), per_task=f"{db.per_task:g}")
    return prompt, days, bool(lines)


def take(free: list[list[int]], a: int, b: int) -> None:
    """從空檔清單挖掉 [a, b)。"""
    out = []
    for s, e in free:
        if b <= s or e <= a:
            out.append([s, e])
            continue
        if s < a:
            out.append([s, a])
        if b < e:
            out.append([b, e])
    free[:] = [x for x in out if x[1] - x[0] >= MIN_SLOT]


def validate_plan(db: Data, days: list[date], data: dict[str, Any], already: dict[str, float] | None = None) -> list[dict[str, Any]]:
    """AI 決定每天做哪些事、先後和大概多久；程式負責讓它一定合法：
    超過每天上限或同任務上限就縮短，撞到課表或其他段落就挪到最近的空檔，真的放不下才略過（標 bad）。
    有被程式動過的段落標 fixed，說明原本 AI 怎麼排。"""
    by_date: dict[str, list] = {}
    for dd in data.get("days") or []:
        if isinstance(dd, dict) and isinstance(dd.get("items"), list):
            by_date.setdefault(str(dd.get("date")), []).extend(i for i in dd["items"] if isinstance(i, dict))
    leaves = {t["id"] for t in db.leaves()}
    # 每個任務這週最多還能排幾分鐘（剩餘時數扣掉前幾週已經排的），AI 排超過的部分略過
    left = {t["id"]: max(0.0, db.remaining(t) - float((already or {}).get(t["id"]) or 0)) * 60 for t in db.leaves()}
    out = []
    for d in days:
        slots = db.slots(d)
        free = [list(s) for s in slots]
        budget, per_task, items = db.cap(d) * 60, {}, []
        for it in sorted(by_date.get(d.isoformat(), []), key=lambda i: to_min(i.get("start")) or 0):
            tid = str(it.get("task_id") or "")
            t = db.by_id.get(tid)
            a, b = to_min(it.get("start")), to_min(it.get("end"))
            item = {"task_id": tid, "title": db.name(t) if t else str(it.get("title") or tid),
                    "start": hhmm(a) if a is not None else "", "end": hhmm(b) if b is not None else "",
                    "hours": round((b - a) / 60, 2) if a is not None and b is not None and b > a else 0}
            due = to_date(t.get("due")) if t else None
            if not t:
                item["bad"] = "清單上沒有這個任務"
            elif tid not in leaves:
                item["bad"] = "這個任務已完成或已拆成子任務"
            elif not item["hours"]:
                item["bad"] = "時間格式不對"
            elif d < db.today:
                item["bad"] = "排在已經過去的日子"
            elif not slots:
                item["bad"] = "這天不可用"
            elif due and d > due:
                item["bad"] = "排在截止日之後"
            if "bad" in item:
                items.append(item)
                continue
            want = b - a
            # 每天上限、同任務上限，取 30 分鐘的倍數
            allow = min(want, budget, db.per_task * 60 - per_task.get(tid, 0), left.get(tid, 0))
            allow = int(allow // 30 * 30)
            if allow < 30:
                item["bad"] = ("這個任務需要的時數已經排滿，程式略過" if left.get(tid, 0) < 30
                               else f"超過這天最多 {db.cap(d):g} 小時，程式略過" if budget < 30
                               else f"同一任務一天超過 {db.per_task:g} 小時，程式略過")
                items.append(item)
                continue
            # 先試 AI 指定的開始時間，不行就找最接近的空檔
            seg = next((s for s in free if s[0] <= a and a + allow <= s[1]), None)
            start = a
            if not seg:
                fits = [s for s in free if s[1] - s[0] >= 30]
                if not fits:
                    item["bad"] = "這天的空檔已經排滿，程式略過"
                    items.append(item)
                    continue
                seg = min(fits, key=lambda s: abs(s[0] - a))
                start = min(max(a, seg[0]), seg[1] - 30)
                allow = min(allow, int((seg[1] - start) // 30 * 30))
            end = start + allow
            if (start, end) != (a, b):
                item["fixed"] = f"AI 原本排 {hhmm(a)}–{hhmm(b)}，程式調整成合法的時段"
            item.update(start=hhmm(start), end=hhmm(end), hours=round(allow / 60, 2))
            take(free, start, end)
            budget -= allow
            per_task[tid] = per_task.get(tid, 0) + allow
            left[tid] = left.get(tid, 0) - allow
            items.append(item)
        items.sort(key=lambda i: to_min(i.get("start")) or 0)
        out.append({"date": d.isoformat(), "free_hours": db.cap(d) if d >= db.today else 0,
                    "slots": [[hhmm(a), hhmm(b)] for a, b in slots], "items": items})
    return out


# ---------- 原本的 prompt 背景（拆解、檢查、聊天用） ----------

def describe(t: dict[str, Any], by_id: dict[str, dict]) -> str:
    """One task as a prompt line; notes go in verbatim (unescaped)."""
    line = f"[{t['id']}] {t.get('title', '')}（{KINDS.get(t.get('kind'), '其他')}）截止 {t.get('due') or '未定'}，預估 {t.get('hours') or 0} 小時"
    deps = [f"[{d}]{by_id[d].get('title', '')}" for d in t.get("depends_on") or [] if d in by_id]
    if deps:
        line += f"，需要先完成 {'、'.join(deps)}"
    if t.get("notes"):
        line += f"，備註：{t['notes']}"
    if t.get("postponed"):
        line += f"，已經延期 {t['postponed']} 次"
    if t.get("done"):
        line += "（已完成）"
    return line


def context(body: dict[str, Any]) -> str:
    tasks = body.get("tasks") or []
    s = body.get("settings") or {}
    by_id = {t["id"]: t for t in tasks if "id" in t}
    lines = []
    for t in tasks:
        if t.get("parent"):
            continue
        lines.append("- " + describe(t, by_id))
        lines += ["    - 子任務 " + describe(k, by_id) for k in tasks if k.get("parent") == t["id"]]
    classes = [f"- [{c.get('id')}] 每週{WEEKDAYS[(int(c.get('weekday') or 1) - 1) % 7]} {c.get('start')}-{c.get('end')} {c.get('title', '')}"
               + (f"（{c['place']}）" if c.get("place") else "")
               for c in sorted(body.get("classes") or [], key=lambda c: (int(c.get("weekday") or 1), str(c.get("start"))))]
    events = [f"- [{e.get('id')}] {e.get('date')} {e.get('start')}-{e.get('end')} {e.get('title', '')}"
              f"（{'考試' if e.get('kind') == 'exam' else '活動'}）" + (f"，備註：{e['notes']}" if e.get("notes") else "")
              for e in sorted(body.get("events") or [], key=lambda e: (str(e.get("date")), str(e.get("start"))))]
    today = date.fromisoformat(body.get("today") or date.today().isoformat())
    calendar = "、".join(f"{d.isoformat()}({WEEKDAYS[d.weekday()]})"
                        for d in (today + timedelta(days=i) for i in range(-7, CALENDAR_DAYS)))
    this_mon = today - timedelta(days=today.weekday())
    week = lambda mon: f"{mon.isoformat()}(一) 到 {(mon + timedelta(days=6)).isoformat()}(日)"
    return (f"今天：{today.isoformat()}（星期{WEEKDAYS[today.weekday()]}）\n"
            f"本週：{week(this_mon)}；下週：{week(this_mon + timedelta(days=7))}；下下週：{week(this_mon + timedelta(days=14))}\n"
            f"日曆對照：{calendar}\n"
            f"每天可用時數：平日 {s.get('weekday_hours', 3)} 小時、週末 {s.get('weekend_hours', 5)} 小時；"
            f"同一任務每天最多 {s.get('max_task_hours_per_day', 3)} 小時\n"
            f"不可用日期：{'、'.join(s.get('blocked_dates') or []) or '無'}\n"
            f"【任務清單】（有截止日，由你安排什麼時候做）\n" + ("\n".join(lines) or "（沒有任務）") + "\n"
            f"【課表】（每週固定）\n" + ("\n".join(classes) or "（沒有課表）") + "\n"
            f"【活動與考試】（單次固定行程）\n" + ("\n".join(events) or "（沒有活動）")
            + ("\n【接下來 7 天 AI 排的時段】\n" + "\n".join(
                f"- {s.get('date')} {s.get('start')}-{s.get('end')} [{s.get('task_id')}] {s.get('title', '')}"
                for s in body.get("schedule") if isinstance(s, dict)) if body.get("schedule") else ""))


def log(entry: dict[str, Any]) -> None:
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def parse_json(raw: str) -> tuple[dict | None, str | None]:
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        return None, "AI 回傳的不是 JSON"
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        return None, f"AI 回傳的 JSON 格式錯誤：{exc}"
    return (data, None) if isinstance(data, dict) else (None, "AI 回傳的不是 JSON 物件")


async def ask_json(feature: str, prompt: str, history: list[dict[str, str]] | None = None,
                   image: str | None = None) -> dict[str, Any]:
    """Call the LLM and parse its JSON (one retry if the JSON is malformed).

    Only the *syntax* is fixed up here; the values (dates, hours, ids, conflicts) are used exactly as the model says.
    With `image` (a data URL) the vision model reads it instead of the planning model.
    """
    if llm is None:
        return {"ok": False, "error": "還沒有設定 Cloudflare 金鑰（.env），System 1 原型無法運作。"}
    if image:
        model = VISION_MODEL
        messages = [{"role": "user", "content": [{"type": "text", "text": prompt},
                                                 {"type": "image_url", "image_url": {"url": image}}]}]
    else:
        model = MODEL
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, *(history or []), {"role": "user", "content": prompt}]
    started = time.perf_counter()
    raw, data, error, attempts = "", None, None, 0
    for attempts in (1, 2):
        try:
            completion = await llm.chat.completions.create(model=model, messages=messages, **LLM_KW)
            raw = completion.choices[0].message.content or ""
        except Exception as exc:
            response = getattr(exc, "response", None)
            text = f"{exc} {getattr(exc, 'body', '') or ''} {getattr(response, 'text', '') if response is not None else ''}"
            if "4006" in text or "daily free allocation" in text:
                error = "今天的 Cloudflare 免費額度（每天 10,000 neurons）已經用完，明天會重置；或到 Cloudflare 升級 Workers Paid 方案。"
            elif getattr(exc, "status_code", None) == 429:
                error = "Cloudflare 回報請求太頻繁（429），請稍等一下再試。"
            else:
                error = f"LLM 呼叫失敗：{type(exc).__name__}: {text}"
            raw, data = "", None
            break
        data, error = parse_json(raw)
        if not error:
            break
        messages += [{"role": "assistant", "content": raw},
                     {"role": "user", "content": f"上一個回覆無法解析（{error}）。請重新輸出完整、合法的 JSON，不要其他文字。"}]
    latency = round(time.perf_counter() - started, 2)
    log({"time": datetime.now().isoformat(timespec="seconds"), "model": model, "feature": feature, "attempts": attempts,
         "prompt": prompt, "image_attached": bool(image), "raw_reply": raw, "parse_error": error, "latency_s": latency})
    return {"ok": error is None, "data": data, "raw": raw, "error": error, "latency_s": latency}


async def index(_: Request) -> FileResponse:
    # 不讓瀏覽器快取，改了 index.html 重新整理就看得到
    return FileResponse(ROOT / "static" / "index.html", headers={"Cache-Control": "no-store"})


async def status(_: Request) -> JSONResponse:
    return JSONResponse({"ai": llm is not None, "model": MODEL, "today": date.today().isoformat(), "version": SERVER_VERSION})


async def breakdown(request: Request) -> JSONResponse:
    body = await request.json()
    task = next((t for t in body.get("tasks") or [] if t.get("id") == body.get("task_id")), None)
    if not task:
        return JSONResponse({"ok": False, "error": "找不到任務"}, status_code=404)
    prompt = BREAKDOWN_PROMPT.format(context=context(body), id=task["id"], title=task.get("title", ""),
                                     kind=KINDS.get(task.get("kind"), "其他"), due=task.get("due") or "未定",
                                     hours=task.get("hours") or "自行估計", notes=task.get("notes") or "無")
    return JSONResponse(await ask_json("breakdown", prompt))


async def plan(request: Request) -> JSONResponse:
    body = await request.json()
    db = Data(body)
    start = to_date(body.get("week_start"))
    if not start:
        return JSONResponse({"ok": False, "error": "缺少 week_start"}, status_code=400)
    already = {str(k): float(v or 0) for k, v in (body.get("already") or {}).items()}
    prompt, days, has_work = plan_prompt(db, start, already)
    if not has_work or all(d < db.today or not db.slots(d) for d in days):
        # 沒有工作要排或整週都不能排，就不用叫 AI
        return JSONResponse({"ok": True, "days": validate_plan(db, days, {}), "summary": "這週沒有需要安排的工作。",
                             "warnings": [], "raw": "", "latency_s": 0, "skipped": True})
    result = await ask_json("weekly_plan", prompt)
    if not result["ok"]:
        return JSONResponse(result)
    data = result["data"]
    warnings = [str(w) for w in data.get("warnings") or [] if w] if isinstance(data.get("warnings"), list) else []
    return JSONResponse({"ok": True, "days": validate_plan(db, days, data, already), "summary": str(data.get("summary") or ""),
                         "warnings": warnings, "raw": result["raw"], "latency_s": result["latency_s"],
                         "tokens": result.get("tokens")})


async def check(request: Request) -> JSONResponse:
    body = await request.json()
    return JSONResponse(await ask_json("check", CHECK_PROMPT.format(context=context(body))))


async def chat(request: Request) -> JSONResponse:
    body = await request.json()
    message = str(body.get("message", ""))[:1000].strip()
    if not message:
        return JSONResponse({"ok": False, "error": "請輸入訊息"}, status_code=400)
    prompt = CHAT_PROMPT.format(context=context(body), message=message)
    result = await ask_json("chat", prompt, chat_history[-HISTORY_MESSAGES:])
    chat_history.append({"role": "user", "content": message})
    chat_history.append({"role": "assistant", "content": (result.get("data") or {}).get("reply") or result["raw"]})
    return JSONResponse(result)


async def timetable(request: Request) -> JSONResponse:
    image = str((await request.json()).get("image") or "")
    if not re.match(r"^data:image/(png|jpe?g|webp);base64,", image):
        return JSONResponse({"ok": False, "error": "請上傳 PNG、JPG 或 WebP 圖片"}, status_code=400)
    if len(image) > MAX_IMAGE_CHARS:
        return JSONResponse({"ok": False, "error": "圖片太大，請裁切或縮小後再試"}, status_code=413)
    return JSONResponse(await ask_json("timetable", TIMETABLE_PROMPT, image=image))


async def reset(_: Request) -> JSONResponse:
    chat_history.clear()
    return JSONResponse({"ok": True})


app = Starlette(routes=[
    Route("/", index),
    Route("/api/status", status),
    Route("/api/breakdown", breakdown, methods=["POST"]),
    Route("/api/plan", plan, methods=["POST"]),
    Route("/api/check", check, methods=["POST"]),
    Route("/api/chat", chat, methods=["POST"]),
    Route("/api/timetable", timetable, methods=["POST"]),
    Route("/api/reset", reset, methods=["POST"]),
])

if __name__ == "__main__":
    port = int(os.getenv("S1_PORT", "8001"))
    url = f"http://127.0.0.1:{port}"
    print(f"[LLM] {MODEL if llm else '未設定'}")
    print(f"打開瀏覽器：{url}")
    threading.Timer(1.5, webbrowser.open, args=[url]).start()  # open the page once the server is up
    # reload：改了 .py 存檔就自動重新載入，不用手動重開伺服器
    uvicorn.run("s1_web:app", host="127.0.0.1", port=port, reload=True, app_dir=str(ROOT), reload_dirs=[str(ROOT)])
