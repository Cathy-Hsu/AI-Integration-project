#!/usr/bin/env python3
"""Web host for the task planner: browser UI <-> (Cloudflare LLM + MCP client) <-> planner MCP server.

The LLM breaks tasks down and chats; every fact and change goes through MCP tools.
Without Cloudflare credentials the app still works with built-in breakdown templates.
LOCAL CLASSROOM DEMO ONLY: binds to 127.0.0.1, no authentication.
"""
import asyncio
import contextlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from mcp import Client, StdioServerParameters
from mcp.types import TextContent
from openai import AsyncOpenAI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT.parent / ".env")
load_dotenv(ROOT / ".env")
SERVER_PATH = ROOT / "planner_server_mcp.py"
MODEL = os.getenv("CLOUDFLARE_MODEL", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")
MAX_ROUNDS = 6
MAX_CALLS = 12
UI_TOOLS = {"add_task", "update_task", "delete_task", "set_subtasks", "update_settings", "suggest_breakdown"}
CHAT_TOOLS = {"list_tasks", "get_weekly_plan", "check_deadlines", "check_dependencies", "check_conflicts",
              "add_task", "update_task", "delete_task", "update_settings", "suggest_breakdown", "set_subtasks"}
SYSTEM_PROMPT = (
    "你是「小日子任務簿」的任務規劃助理，協助大學生安排報告、考試與活動。今天是 {today}。"
    "一律先用工具查詢事實（list_tasks、get_weekly_plan、check_*），不要猜測日期或工時。"
    "使用者要求修改條件（截止日、工時、可用時數、不可用日期）時，用 update_task 或 update_settings 修改，"
    "系統會自動重新排程；修改後再用 check_* 工具確認並回報結果。"
    "需要任務 id 時先呼叫 list_tasks。同一個修改只做一次，完成需要的工具呼叫後就直接回覆。"
    "工具失敗時說明實際狀況，不要假裝已完成。"
    "用繁體中文、親切簡潔地回答，條列重點即可。"
)
BREAKDOWN_PROMPT = (
    "把以下任務拆成 3 到 7 個具體、可執行的子步驟，並估計每步所需小時數（0.5 的倍數）。"
    "總時數約 {hours} 小時。depends_on 填必須先完成的前面步驟索引（從 0 開始）。\n"
    "任務：{title}\n類型：{kind}\n截止日：{due}\n備註：{notes}\n"
    '只輸出 JSON，不要其他文字，格式：{{"steps":[{{"title":"...","hours":2,"depends_on":[]}}]}}'
)


def tool_text(result: Any) -> str:
    texts = [c.text for c in result.content if isinstance(c, TextContent)]
    return "\n".join(texts) or "(empty tool result)"


def make_llm() -> AsyncOpenAI | None:
    account, token = os.getenv("CLOUDFLARE_ACCOUNT_ID"), os.getenv("CLOUDFLARE_API_TOKEN")
    if not account or not token:
        return None
    return AsyncOpenAI(base_url=f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1", api_key=token)


class PlannerHost:
    """Owns one MCP session; serializes tool calls; runs the LLM tool loop for chat."""

    def __init__(self, sdk: Client, llm: AsyncOpenAI | None):
        self.sdk = sdk
        self.llm = llm
        self.lock = asyncio.Lock()
        self.tools: list[dict[str, Any]] = []
        self.chat_history: list[dict[str, Any]] = []

    async def discover(self) -> None:
        listing = await self.sdk.list_tools()
        self.tools = [{"type": "function", "function": {"name": t.name, "description": t.description or "",
                                                        "parameters": t.input_schema}}
                      for t in listing.tools if t.name in CHAT_TOOLS]
        print("[MCP] Tools:", ", ".join(sorted(t.name for t in listing.tools)))

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        async with self.lock:
            try:
                result = await asyncio.wait_for(self.sdk.call_tool(name, args), timeout=20.0)
            except Exception as exc:
                return False, f"Tool invocation failed ({type(exc).__name__}: {exc})"
        return not result.is_error, tool_text(result)

    async def state(self) -> dict[str, Any]:
        ok, text = await self.call("get_planner_state", {})
        if not ok:
            raise RuntimeError(text)
        return json.loads(text)

    async def ai_steps(self, task: dict[str, Any]) -> list[dict[str, Any]] | None:
        if not self.llm:
            return None
        prompt = BREAKDOWN_PROMPT.format(title=task["title"], kind=task["kind"], due=task.get("due") or "未定",
                                         notes=task.get("notes") or "無", hours=task.get("hours") or "自行估計")
        try:
            completion = await asyncio.wait_for(self.llm.chat.completions.create(
                model=MODEL, messages=[{"role": "user", "content": prompt}], temperature=0.4), timeout=45.0)
            text = completion.choices[0].message.content or ""
            match = re.search(r"\{.*\}", text, re.S)
            steps = json.loads(match.group(0))["steps"] if match else None
            return steps if isinstance(steps, list) and steps else None
        except Exception as exc:
            print(f"[LLM] breakdown fallback: {type(exc).__name__}: {exc}")
            return None

    async def chat(self, message: str, today: str) -> tuple[str, list[dict[str, Any]]]:
        if not self.llm:
            return "還沒有設定 Cloudflare 金鑰（.env），所以聊天功能暫停；其他規劃功能都可以正常使用喔！", []
        self.chat_history.append({"role": "user", "content": message[:1000]})
        self.chat_history = self.chat_history[-12:]
        messages = [{"role": "system", "content": SYSTEM_PROMPT.format(today=today)}, *self.chat_history]
        trace: list[dict[str, Any]] = []
        for _ in range(MAX_ROUNDS):
            completion = await asyncio.wait_for(self.llm.chat.completions.create(
                model=MODEL, messages=messages, tools=self.tools, tool_choice="auto"), timeout=60.0)
            msg = completion.choices[0].message
            if not msg.tool_calls:
                answer = msg.content or "（沒有文字回覆）"
                self.chat_history.append({"role": "assistant", "content": answer})
                return answer, trace
            messages.append({"role": "assistant", "content": msg.content or "", "tool_calls": [
                {"id": tc.id, "type": "function", "function": {"name": tc.function.name,
                                                               "arguments": tc.function.arguments}}
                for tc in msg.tool_calls]})
            for tc in msg.tool_calls:
                name = tc.function.name
                if len(trace) >= MAX_CALLS:
                    ok, output = False, "REJECTED: tool-call budget exceeded"
                elif name not in CHAT_TOOLS:
                    ok, output = False, "REJECTED: unknown tool"
                else:
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("arguments must be a JSON object")
                        ok, output = await self.call(name, args)
                    except (ValueError, json.JSONDecodeError) as exc:
                        ok, output, args = False, f"REJECTED: invalid arguments ({exc})", {}
                trace.append({"tool": name, "ok": ok, "result": output[:160]})
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "content": f"{'COMPLETED' if ok else 'FAILED'}: {output}"})
        messages.append({"role": "user", "content": "請不要再呼叫工具，直接根據上面的工具結果回覆我。"})
        completion = await asyncio.wait_for(self.llm.chat.completions.create(
            model=MODEL, messages=messages, tools=self.tools, tool_choice="none"), timeout=60.0)
        answer = completion.choices[0].message.content or "工具流程超過輪數限制，請看檢查結果確認實際狀態。"
        self.chat_history.append({"role": "assistant", "content": answer})
        return answer, trace


def host(request: Request) -> PlannerHost:
    return request.app.state.host


async def index(_: Request) -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


async def get_state(request: Request) -> JSONResponse:
    h = host(request)
    return JSONResponse({"state": await h.state(), "ai": h.llm is not None})


async def run_tool(request: Request) -> JSONResponse:
    body = await request.json()
    name, args = body.get("name"), body.get("args") or {}
    if name not in UI_TOOLS or not isinstance(args, dict):
        return JSONResponse({"ok": False, "result": "不允許的操作"}, status_code=400)
    h = host(request)
    ok, text = await h.call(name, args)
    return JSONResponse({"ok": ok, "result": text, "state": await h.state()})


async def breakdown(request: Request) -> JSONResponse:
    body = await request.json()
    h = host(request)
    state = await h.state()
    task = next((t for t in state["tasks"] if t["id"] == body.get("task_id")), None)
    if not task:
        return JSONResponse({"ok": False, "result": "找不到任務"}, status_code=404)
    steps = await h.ai_steps(task)
    ok, text = await h.call("suggest_breakdown", {"task_id": task["id"], "steps": steps})
    if not ok:
        return JSONResponse({"ok": False, "result": text}, status_code=400)
    return JSONResponse({"ok": True, "source": "ai" if steps else "template", "proposal": json.loads(text)})


async def chat(request: Request) -> JSONResponse:
    body = await request.json()
    h = host(request)
    today = (await h.state())["schedule"]["today"]
    try:
        reply, trace = await h.chat(str(body.get("message", "")).strip(), today)
    except Exception as exc:
        reply, trace = f"呼叫 LLM 失敗（{type(exc).__name__}），請稍後再試。", []
    return JSONResponse({"reply": reply, "trace": trace, "state": await h.state()})


@contextlib.asynccontextmanager
async def lifespan(app: Starlette):
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    server = StdioServerParameters(command=sys.executable, args=[str(SERVER_PATH)], env=env, cwd=str(ROOT))
    async with Client(server, mode="auto") as sdk:
        app.state.host = PlannerHost(sdk, make_llm())
        await app.state.host.discover()
        print("[LLM]", MODEL if app.state.host.llm else "未設定（使用內建範本拆解）")
        yield


app = Starlette(routes=[
    Route("/", index),
    Route("/api/state", get_state),
    Route("/api/tool", run_tool, methods=["POST"]),
    Route("/api/breakdown", breakdown, methods=["POST"]),
    Route("/api/chat", chat, methods=["POST"]),
], lifespan=lifespan)

if __name__ == "__main__":
    port = int(os.getenv("PLANNER_PORT", "8000"))
    print(f"打開瀏覽器：http://127.0.0.1:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port)
