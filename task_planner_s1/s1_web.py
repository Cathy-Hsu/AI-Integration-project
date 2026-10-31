"""System 1 prototype: the LLM does every planning step via prompt engineering. No MCP, no tools, no validation.

The browser keeps the task list; each feature sends it to the LLM as plain text and asks for JSON back:
  /api/breakdown  split a task into steps        /api/plan   weekly schedule for 7 days
  /api/check      deadline/dependency/conflicts  /api/chat   free chat that may change tasks/settings
  /api/timetable  read a timetable photo with a vision model (the user confirms the result before it is added)
Whatever JSON the model returns is used as-is (dates, hours and conflicts are never re-computed), which is
exactly what the mid-term flaw diagnosis examines. Compare with ../task_planner (System 2, MCP).
Every call is appended to s1_log.jsonl as raw material for the AI Verification Log.

Run:  .venv_mcp\\Scripts\\python.exe task_planner_s1\\s1_web.py   ->  http://127.0.0.1:8001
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
from openai import AsyncOpenAI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT.parent / ".env")
load_dotenv(ROOT / ".env")
MODEL = os.getenv("CLOUDFLARE_MODEL", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")
VISION_MODEL = os.getenv("CLOUDFLARE_VISION_MODEL", "@cf/meta/llama-4-scout-17b-16e-instruct")
MAX_IMAGE_CHARS = 8_000_000  # data-URL length; the page shrinks photos to ~1600px before sending
LOG_PATH = ROOT / "s1_log.jsonl"
HISTORY_MESSAGES = 6  # chat only sends the last few messages; older context is silently dropped
TEMPERATURE = 0.2
MAX_TOKENS = 3000  # Workers AI's default output limit is short enough to cut a weekly-plan JSON in half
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
    "{context}\n\n請排出這 7 天每天要做哪些【任務清單】的工作：{days}。days 陣列要剛好 7 項，依序對應這 7 個日期。"
    "未完成的任務如果有子任務，就以子任務為單位安排。"
    "課表、活動、考試是固定行程，不要放進 items；但有活動或考試的那天，可用時數要扣掉它的時數（課表時間已經不算在可用時數裡）。"
    "把每個未完成任務的時數，平均分散到「今天到它的截止日」之間的可用日子，這 7 天裡分到的部分都要排出來；"
    "只要這 7 天在某個未完成任務的截止日之前，就不應該整週都是空的。今天以前的日子 items 給空陣列；依賴的任務要先做；"
    "每天所有工作加起來不能超過那天的可用時數，同一任務每天不能超過上限；不可用日期不要排。"
    "free_hours 是那天扣掉活動、考試之後的可用時數（不可用日期為 0）。\n"
    '輸出格式：{{"days":[{{"date":"YYYY-MM-DD","weekday":"一","free_hours":3,'
    '"items":[{{"task_id":"t1","title":"...","hours":2}}]}}],"summary":"一句話總結"}}'
)
CHECK_PROMPT = (
    "{context}\n\n請檢查所有未完成任務與固定行程，找出：\n"
    "1. deadline：任務來不及在截止日前完成、快到期、子任務日期晚於上層任務。\n"
    "2. dependency：依賴的任務截止比較晚、順序不合理、循環依賴。\n"
    "3. conflict：活動、考試、課表之間時間重疊；活動或考試落在不可用日期；截止前需要的總時數超過可用時數。\n"
    "請逐一比對：同一天的每兩個活動／考試，以及每個活動／考試和那天星期幾的課表，時段有交集就是重疊。\n"
    "每一個發現的問題都要列出；真的完全沒有問題才給空陣列。\n"
    "level 用 error（嚴重）、warn（提醒）或 info。task_id 填相關的任務或行程 id（t、e、c 開頭）。"
    "message 用一句白話直接對使用者說明問題（寫名稱和日期，不要寫 id）；suggestion 用一句話給具體可行的建議"
    "（例如「把讀書會改到 18:00 以後」「從這週開始每天先做 2 小時」）。\n"
    '輸出格式：{{"issues":[{{"level":"error","category":"conflict","task_id":"e1","message":"...","suggestion":"..."}}]}}'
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
if os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_API_TOKEN"):
    llm = AsyncOpenAI(base_url=f"https://api.cloudflare.com/client/v4/accounts/{os.getenv('CLOUDFLARE_ACCOUNT_ID')}/ai/v1",
                      api_key=os.getenv("CLOUDFLARE_API_TOKEN"))
chat_history: list[dict[str, str]] = []


def describe(t: dict[str, Any], by_id: dict[str, dict]) -> str:
    """One task as a prompt line; notes go in verbatim (unescaped)."""
    line = f"[{t['id']}] {t.get('title', '')}（{KINDS.get(t.get('kind'), '其他')}）截止 {t.get('due') or '未定'}，預估 {t.get('hours') or 0} 小時"
    deps = [f"[{d}]{by_id[d].get('title', '')}" for d in t.get("depends_on") or [] if d in by_id]
    if deps:
        line += f"，需要先完成 {'、'.join(deps)}"
    if t.get("notes"):
        line += f"，備註：{t['notes']}"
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
            f"【活動與考試】（單次固定行程）\n" + ("\n".join(events) or "（沒有活動）"))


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
            completion = await llm.chat.completions.create(model=model, messages=messages, temperature=TEMPERATURE,
                                                           max_tokens=MAX_TOKENS)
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
    return FileResponse(ROOT / "static" / "index.html")


async def status(_: Request) -> JSONResponse:
    return JSONResponse({"ai": llm is not None, "model": MODEL, "today": date.today().isoformat()})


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
    start = date.fromisoformat(body["week_start"])
    days = "、".join(f"{d.isoformat()}(星期{WEEKDAYS[d.weekday()]})" for d in (start + timedelta(days=i) for i in range(7)))
    prompt = PLAN_PROMPT.format(context=context(body), days=days)
    return JSONResponse(await ask_json("weekly_plan", prompt))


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
    uvicorn.run(app, host="127.0.0.1", port=port)
