"""Host 層測試：429 重試（F7）、防濫用（額度、頻率、同源）、兩個 MCP Server 的工具／資源／prompt 清單、展示資料、Agent 範圍限制。"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from datetime import date
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import httpx
from openai import RateLimitError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp()
os.environ["PLANNER_DATA"] = str(Path(TMP) / "p.json")
os.environ["GROUP_DATA"] = str(Path(TMP) / "g.json")

import agents  # noqa: E402
import group_server_mcp  # noqa: E402
import planner_server_mcp  # noqa: E402
import planner_web  # noqa: E402
import security  # noqa: E402


def rate_limit():
    req = httpx.Request("POST", "https://example.invalid")
    return RateLimitError("429", response=httpx.Response(429, request=req), body=None)


class FakeCompletions:
    def __init__(self, fails):
        self.fails, self.calls = fails, 0

    async def create(self, **kwargs):
        self.calls += 1
        self.last_kwargs = kwargs
        if self.calls <= self.fails:
            raise rate_limit()
        return "ok"


def host_with(fails):
    llm = mock.Mock()
    llm.chat.completions = FakeCompletions(fails)
    with mock.patch.object(agents.AuditLog, "__init__", lambda self, path: None):
        h = planner_web.PlannerHost({}, llm, [])
    return h, llm.chat.completions


class RetryTest(unittest.TestCase):
    def test_retries_then_succeeds(self):
        h, comp = host_with(fails=2)
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()) as slept:
            self.assertEqual(asyncio.run(h.llm_create(messages=[])), "ok")
        self.assertEqual(comp.calls, 3)
        self.assertEqual([c.args[0] for c in slept.call_args_list], [1.0, 2.0])

    def test_gives_up_after_three_tries(self):
        h, comp = host_with(fails=10)
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            with self.assertRaises(RateLimitError):
                asyncio.run(h.llm_create(messages=[]))
        self.assertEqual(comp.calls, 3)  # 重試也算次數，不會無限重試燒 token

    def test_every_call_has_max_tokens_and_is_charged(self):
        h, comp = host_with(fails=0)
        asyncio.run(h.llm_create(messages=[{"role": "user", "content": "嗨"}]))
        self.assertIn("max_tokens", comp.last_kwargs)
        self.assertEqual(h.budget.day_calls, 1)
        self.assertGreater(h.budget.day_tokens, 0)


def daily_quota():
    req = httpx.Request("POST", "https://example.invalid")
    return RateLimitError("4006: you have used up your daily free allocation of 10,000 neurons",
                          response=httpx.Response(429, request=req), body=None)


class BackupTest(unittest.TestCase):
    """Cloudflare 額度用完才改用 ATP Token 備援。"""

    def make(self, primary_error):
        primary, backup = mock.Mock(), mock.Mock()
        primary.chat.completions.create = mock.AsyncMock(side_effect=primary_error)
        backup.chat.completions.create = mock.AsyncMock(return_value="backup-ok")
        with mock.patch.object(agents.AuditLog, "__init__", lambda self, path: None):
            h = planner_web.PlannerHost({}, primary, [], backup=backup)
        return h, primary.chat.completions.create, backup.chat.completions.create

    def test_daily_quota_switches_without_retry_and_stays_switched(self):
        h, p, b = self.make(daily_quota())
        self.assertEqual(asyncio.run(h.llm_create(messages=[])), "backup-ok")
        self.assertEqual(p.await_count, 1)  # 每日額度用完不重試
        self.assertEqual(b.call_args.kwargs["model"], planner_web.BACKUP_MODEL)
        asyncio.run(h.llm_create(messages=[]))
        self.assertEqual(p.await_count, 1)  # 重置前不再打 Cloudflare

    def test_vision_uses_backup_vision_model(self):
        h, _, b = self.make(daily_quota())
        asyncio.run(h.llm_create(model=planner_web.VISION_MODEL, messages=[]))
        self.assertEqual(b.call_args.kwargs["model"], planner_web.BACKUP_VISION_MODEL)

    def test_switch_exposes_the_providers_used_in_that_response(self):
        from starlette.applications import Starlette
        from starlette.middleware import Middleware
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient

        @asynccontextmanager
        async def lifespan(app):
            h, _, _ = self.make(daily_quota())
            app.state.ai = h
            try:
                yield
            finally:
                h.budget.close()

        async def call(request):
            await request.app.state.ai.llm_create(messages=[])
            return JSONResponse({"ok": True})

        app = Starlette(routes=[Route("/", call)], middleware=[Middleware(planner_web.AiProviderHeaders)], lifespan=lifespan)
        with TestClient(app) as client:
            self.assertEqual(client.get("/").headers["X-Bloomly-AI-Providers"], "cloudflare,atp")
            self.assertEqual(client.get("/").headers["X-Bloomly-AI-Providers"], "atp")

    def test_cloudflare_ok_never_touches_backup(self):
        h, p, b = self.make(None)
        p.side_effect, p.return_value = None, "cf-ok"
        self.assertEqual(asyncio.run(h.llm_create(messages=[])), "cf-ok")
        b.assert_not_awaited()


class SecurityTest(unittest.TestCase):
    """防濫用：頻率、每日預算、爆量冷卻、同源與大小檢查。"""

    def test_daily_call_budget(self):
        b = security.LlmBudget(per_minute=0, per_day=3, tokens_per_day=0)
        for _ in range(3):
            b.check()
        with self.assertRaises(security.BudgetExceeded):
            b.check()

    def test_token_budget(self):
        b = security.LlmBudget(per_minute=0, per_day=0, tokens_per_day=100)
        b.check()
        b.charge(mock.Mock(usage=mock.Mock(total_tokens=150)))
        with self.assertRaises(security.BudgetExceeded):
            b.check()

    def test_daily_usage_survives_restart_and_resets_next_day(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(security, "date") as calendar:
            calendar.today.return_value = date(2026, 12, 13)
            options = {"usage_path": Path(folder) / "usage.sqlite3", "per_day": 1, "per_minute": 0}
            completion = mock.Mock(usage=mock.Mock(total_tokens=150))
            with closing(security.LlmBudget(**options)) as before:
                request_day = before.check()
                before.charge(completion, day=request_day)
            with closing(security.LlmBudget(**options)) as after:
                self.assertEqual((after.day_calls, after.day_tokens), (1, 150))
                with self.assertRaises(security.BudgetExceeded):
                    after.check()
                calendar.today.return_value = date(2026, 12, 14)
                after.charge(completion, day=request_day)
                usage = after.snapshot()
                self.assertEqual((usage["day"], usage["calls"], usage["tokens"]), ("2026-12-14", 0, 0))
                after.check()
                self.assertEqual(after.day_calls, 1)

    def test_per_minute_window(self):
        now = [0.0]
        b = security.LlmBudget(per_minute=2, per_day=0, tokens_per_day=0, clock=lambda: now[0])
        b.check(); b.check()
        with self.assertRaises(security.BudgetExceeded):
            b.check()
        now[0] = 61
        b.check()  # 一分鐘後恢復

    def test_burst_cooldown(self):
        now = [0.0]
        b = security.LlmBudget(burst=3, burst_window=10, cooldown=60, clock=lambda: now[0])
        for _ in range(3):
            b.admit()
        with self.assertRaises(security.BudgetExceeded):
            b.admit()
        now[0] = 30
        with self.assertRaises(security.BudgetExceeded):  # 冷卻中
            b.admit()
        now[0] = 100
        b.admit()

    def test_request_guard(self):
        g = security.RequestGuard(app=None)
        ok = {"host": "127.0.0.1:8000", "origin": "http://127.0.0.1:8000", "content-type": "application/json",
              "content-length": "20"}
        self.assertIsNone(g.problem({"method": "POST", "path": "/api/chat"}, ok))
        self.assertEqual(g.problem({"method": "POST", "path": "/api/chat"}, {**ok, "origin": "https://evil.example"})[0], 403)
        self.assertEqual(g.problem({"method": "GET", "path": "/"}, {**ok, "host": "evil.example"})[0], 403)
        self.assertEqual(g.problem({"method": "POST", "path": "/api/chat"}, {**ok, "content-type": "text/plain"})[0], 415)
        self.assertEqual(g.problem({"method": "POST", "path": "/api/chat"}, {**ok, "content-length": "999999"})[0], 413)
        self.assertIsNone(g.problem({"method": "POST", "path": "/api/import_image"}, {**ok, "content-length": "999999"}))

    def test_web_app_rejects_cross_site_post(self):
        from starlette.testclient import TestClient
        bare = security.RequestGuard(planner_web.Starlette(routes=[planner_web.Route(
            "/api/chat", lambda r: planner_web.JSONResponse({"ok": True}), methods=["POST"])]))
        c = TestClient(bare, base_url="http://127.0.0.1:8000")
        self.assertEqual(c.post("/api/chat", json={}).status_code, 200)
        self.assertEqual(c.post("/api/chat", json={}, headers={"origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(c.post("/api/chat", content="x", headers={"content-type": "text/plain"}).status_code, 415)


class McpSurfaceTest(unittest.TestCase):
    """直接用 MCPServer 物件列出工具、資源與 prompt（和 stdio client 看到的一樣）。"""

    def test_planner_server(self):
        async def run():
            tools = {t.name for t in await planner_server_mcp.mcp.list_tools()}
            resources = {str(r.uri) for r in await planner_server_mcp.mcp.list_resources()}
            templates = {t.uri_template for t in await planner_server_mcp.mcp.list_resource_templates()}
            prompts = {p.name for p in await planner_server_mcp.mcp.list_prompts()}
            return tools, resources, templates, prompts
        tools, resources, templates, prompts = asyncio.run(run())
        self.assertEqual(len(tools), 38)
        self.assertNotIn("switch_dataset", agents.AGENT_SCOPES["Planner"])  # LLM 不能切換資料
        self.assertTrue(agents.WRITE_TOOLS <= tools)
        self.assertTrue({"get_today", "list_goals", "weekly_review", "validate_events", "propose_stages",
                         "simulate_change", "propose_reschedule", "resolve_conflicts", "save_note", "search_notes",
                         "check_event", "find_free_time", "get_reschedule_proposal", "save_reschedule_proposal",
                         "save_reschedule_replies", "apply_reschedule"} <= tools)
        self.assertTrue({"save_reschedule_proposal", "save_reschedule_replies", "apply_reschedule"}
                        .isdisjoint(agents.AGENT_SCOPES["Planner"]))
        self.assertEqual(resources, {"planner://calendar", "planner://goals", "planner://today", "planner://policy",
                                     "planner://notes"})
        self.assertEqual(templates, {"planner://week/{week_start}"})
        self.assertEqual(prompts, {"goal_stages", "read_calendar_image", "planner_agent"})

    def test_demo_seed_supervision(self):
        """展示資料：有課表、撞期、四個目標，昨天以前有一段沒做到可以補排。"""
        async def call(name, args=None):
            r = await planner_server_mcp.mcp.call_tool(name, args or {})
            return json.loads((r.content if hasattr(r, "content") else r)[0].text) if name != "reschedule_missed" else r
        state = asyncio.run(call("get_planner_state"))
        self.assertEqual(len(state["goals"]), 4)
        self.assertEqual(len(state["today_view"]["missed"]), 1)
        self.assertEqual([c["move"] for c in asyncio.run(call("resolve_conflicts"))["conflicts"]],
                         [e["id"] for e in state["events"] if e["title"] == "讀書會"])
        asyncio.run(call("reschedule_missed"))
        self.assertEqual(asyncio.run(call("get_today"))["missed"], [])

    def test_group_server(self):
        async def run():
            tools = {t.name for t in await group_server_mcp.mcp.list_tools()}
            resources = {str(r.uri) for r in await group_server_mcp.mcp.list_resources()}
            return tools, resources
        tools, resources = asyncio.run(run())
        # 不再維護組員名單與別人的忙碌時段：只產生訊息、統計回覆
        self.assertEqual(tools, {"draft_reschedule_message", "tally_replies"})
        self.assertEqual(resources, {"group://privacy"})

    def test_line_share_link(self):
        async def run():
            return await group_server_mcp.mcp.call_tool("draft_reschedule_message", {
                "title": "朋友約吃飯", "original": {"date": "2026-12-18", "start_time": "12:00", "end_time": "12:40"},
                "options": [
                    {"date": "2026-12-18", "start_time": "11:00", "end_time": "11:40"},
                    {"date": "2026-12-19", "start_time": "11:00", "end_time": "11:40"},
                    {"date": "2026-12-19", "start_time": "11:40", "end_time": "12:20"},
                    {"date": "2026-12-19", "start_time": "12:30", "end_time": "13:10"},
                ],
                "names": ["曾"], "reason": "撞期"})
        result = asyncio.run(run())
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        data = json.loads(text)
        self.assertTrue(data["line_url"].startswith("https://line.me/R/share?text="))
        self.assertEqual(data["text"], "\n".join([
            "嗨 曾 👋",
            "「朋友約吃飯」原本在 12/18（五）12:00–12:40，想改個時間。",
            "以下是我其他有空的時段，你哪個方便?",
            "1️⃣ 12/18（五）11:00–11:40",
            "2️⃣12/19（六）11:00–12:20 都有空",
            "3️⃣ 12/19（六）12:30–13:10",
            "都不行的話也跟我說，我再找別的時間。謝謝！🙏",
        ]))
        self.assertEqual(parse_qs(urlsplit(data["line_url"]).query)["text"], [data["text"]])

    def test_tally_replies(self):
        async def run(text):
            r = await group_server_mcp.mcp.call_tool("tally_replies", {"option_count": 3, "replies": text})
            return json.loads((r.content if hasattr(r, "content") else r)[0].text)
        r = asyncio.run(run("阿哲：1 3\n小美 3\n宥廷 都可以\n小王 都不行"))
        self.assertEqual(r["counts"], [2, 1, 3])
        self.assertEqual(r["best"], 3)
        self.assertFalse(r["everyone_ok"])  # 小王都不行
        r = asyncio.run(run("阿哲：二\n小美：2\n嗯我再看看"))
        self.assertEqual((r["best"], r["everyone_ok"], len(r["unclear"])), (2, True, 1))

    def test_reschedule_search_counts_continuous_free_windows_once(self):
        state = planner_server_mcp.empty()
        planner_server_mcp.ops.add_event(state, "上午有事", date="2026-12-18", start="08:20", end="10:00")
        original = {"date": "2026-12-17", "start_time": "07:00", "end_time": "07:40"}
        slots = agents.reschedule_slots(state, "other-event", original, 40,
                                        date(2026, 12, 18), date(2026, 12, 19), ())
        self.assertCountEqual(
            [(slot["date"], *planner_server_mcp.core.reschedule_window(slot)) for slot in slots],
            [("2026-12-18", "07:00", "08:20"), ("2026-12-18", "10:00", "22:00"),
             ("2026-12-19", "07:00", "22:00")],
        )

    def test_scopes_cover_known_tools(self):
        known = set(planner_web.COORDINATE_TOOL["function"]["name"] for _ in [0])
        async def run():
            return {t.name for t in await planner_server_mcp.mcp.list_tools()} | \
                   {t.name for t in await group_server_mcp.mcp.list_tools()}
        all_tools = asyncio.run(run()) | known
        for agent, scope in agents.AGENT_SCOPES.items():
            self.assertTrue(scope <= all_tools, f"{agent} 範圍裡有不存在的工具：{scope - all_tools}")

    def test_remembered_schedule_updates_calendar_without_llm_and_is_idempotent(self):
        from mcp import Client
        from starlette.testclient import TestClient
        from test_planner import blank
        data = blank()

        @asynccontextmanager
        async def test_lifespan(app):
            async with Client(planner_server_mcp.mcp) as planner:
                h = planner_web.PlannerHost({"planner": planner}, None, [])
                h.audit.path = Path(TMP) / "memory-audit.jsonl"
                app.state.host = h
                await h.discover()
                yield

        with (mock.patch.object(planner_server_mcp, "DATA_PATH", Path(TMP) / "memory.json"),
              mock.patch.object(planner_server_mcp, "db", data),
              mock.patch.object(planner_web.app.router, "lifespan_context", test_lifespan),
              TestClient(planner_web.app, base_url="http://127.0.0.1:8000") as client):
            response = client.post("/api/chat", json={"message": "幫我記得我每個禮拜三下午3~5點有讀書會"}).json()
            self.assertIn("已同步到行事曆", response["reply"])
            self.assertEqual(response["pending"], [])
            self.assertEqual(len(response["state"]["notes"]), 1)
            event = response["state"]["events"][0]
            self.assertEqual((event["kind"], event["repeat"], event["weekday"], event["start"], event["end"]),
                             ("event", "weekly", 2, "15:00", "17:00"))
            duplicate = client.post("/api/chat", json={"message": "記住每周三下午3~5点有读书会"}).json()
            self.assertEqual(len(duplicate["state"]["events"]), 1)
            self.assertEqual(len(duplicate["state"]["notes"]), 1)
            ok, text = client.portal.call(planner_web.app.state.host.call, "Planner", "get_calendar",
                {"date_from": "2026-12-09", "date_to": "2026-12-16"}, "memory-calendar")
            self.assertTrue(ok)
            days = json.loads(text)["days"]
            self.assertEqual([d["date"] for d in days if d["events"]], ["2026-12-09", "2026-12-16"])

    def test_dated_event_from_chat_can_be_confirmed_without_llm(self):
        from mcp import Client
        from starlette.testclient import TestClient
        from test_planner import blank
        data = blank()
        data["settings"]["today"] = "2026-12-13"

        @asynccontextmanager
        async def test_lifespan(app):
            async with Client(planner_server_mcp.mcp) as planner:
                h = planner_web.PlannerHost({"planner": planner}, None, [])
                h.audit.path = Path(TMP) / "dated-event-audit.jsonl"
                app.state.host = h
                await h.discover()
                yield

        with (mock.patch.object(planner_server_mcp, "DATA_PATH", Path(TMP) / "dated-event.json"),
              mock.patch.object(planner_server_mcp, "db", data),
              mock.patch.object(planner_web.app.router, "lifespan_context", test_lifespan),
              TestClient(planner_web.app, base_url="http://127.0.0.1:8000") as client):
            proposal = client.post("/api/chat", json={"message": "我下禮拜一12:00-12:30要專題驗收"}).json()
            self.assertIn("2026-12-14 12:00–12:30", proposal["reply"])
            self.assertEqual(proposal["state"]["events"], [])
            self.assertEqual(proposal["state"]["notes"], [])
            item, = proposal["pending"]
            response = client.post("/api/confirm", json={"id": item["id"], "approve": True}).json()
            self.assertTrue(response["verified"], response)
            event, = response["state"]["events"]
            self.assertEqual((event["title"], event["date"], event["start"], event["end"]),
                             ("專題驗收", "2026-12-14", "12:00", "12:30"))

    def test_planner_cannot_use_note_tool_to_bypass_calendar_write_confirmation(self):
        from types import SimpleNamespace
        fake = mock.Mock()
        fake.call_tool = mock.AsyncMock(return_value=SimpleNamespace(content=[], is_error=False))
        h = planner_web.PlannerHost({"planner": fake}, None, [])
        h.audit.path = Path(TMP) / "memory-scope-audit.jsonl"
        h.tool_server["save_note"] = "planner"
        asyncio.run(h.call("Planner", "save_note", {"text": "每週三下午3到5點有讀書會", "sync_calendar": True}, "scope"))
        self.assertFalse(fake.call_tool.call_args.args[1]["sync_calendar"])

    def test_makeup_preview_and_confirmation_over_http_and_mcp(self):
        from mcp import Client
        from starlette.testclient import TestClient
        from test_makeup import fixture, slots
        data = fixture()

        @asynccontextmanager
        async def test_lifespan(app):
            async with Client(planner_server_mcp.mcp) as planner:
                h = planner_web.PlannerHost({"planner": planner}, None, [])
                h.audit.path = Path(TMP) / "makeup-audit.jsonl"
                app.state.host = h
                await h.discover()
                yield

        with (mock.patch.object(planner_server_mcp, "DATA_PATH", Path(TMP) / "makeup.json"),
              mock.patch.object(planner_server_mcp, "db", data),
              mock.patch.object(planner_web.app.router, "lifespan_context", test_lifespan),
              TestClient(planner_web.app, base_url="http://127.0.0.1:8000") as client):
            initial = client.get("/api/state").json()
            self.assertEqual(initial["api_version"], 9)
            with mock.patch.object(Path, "read_text", side_effect=AssertionError("index must be loaded at startup")):
                homepage = client.get("/")
            self.assertEqual(homepage.status_code, 200)
            self.assertIn(f"r.api_version !== {initial['api_version']}", homepage.text)
            args = {"session_id": "past", "status": "partial", "progress_percent": 50,
                    "remaining_minutes": 30, "note": "剩下第三章"}
            response = client.post("/api/tool", json={"name": "preview_makeup",
                "args": {"action": "report_session", "args": args}})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["ok"], response.json())
            preview = json.loads(response.json()["result"])
            self.assertEqual(preview["placements"][0]["minutes"], 30)
            self.assertEqual(next(s for s in data["sessions"] if s["id"] == "past")["status"], "planned")
            request = {"name": "confirm_makeup", "args": {"action": "report_session", "args": args,
                        "revision": preview["revision"], "slots": slots(preview)}}
            confirmed = client.post("/api/tool", json=request).json()
            self.assertTrue(confirmed["ok"], confirmed)
            self.assertEqual(next(s for s in confirmed["state"]["sessions"] if s["id"] == "past")["progress_percent"], 50)
            duplicate = client.post("/api/tool", json=request).json()
            self.assertFalse(duplicate["ok"])
            self.assertNotIn("confirm_makeup", agents.AGENT_SCOPES["Planner"])

    def test_availability_settings_over_http_and_mcp(self):
        from mcp import Client
        from starlette.testclient import TestClient
        from test_planner import blank
        data = blank()
        store = Path(TMP) / "availability.json"

        @asynccontextmanager
        async def test_lifespan(app):
            async with Client(planner_server_mcp.mcp) as planner:
                h = planner_web.PlannerHost({"planner": planner}, None, [])
                h.audit.path = Path(TMP) / "availability-audit.jsonl"
                app.state.host = h
                await h.discover()
                yield

        with (mock.patch.object(planner_server_mcp, "DATA_PATH", store),
              mock.patch.object(planner_server_mcp, "db", data),
              mock.patch.object(planner_web.app.router, "lifespan_context", test_lifespan),
              TestClient(planner_web.app, base_url="http://127.0.0.1:8000") as client):
            args = {"weekday_windows": [["09:00", "11:00"], ["15:00", "17:00"]],
                    "weekend_windows": [], "blocked_ranges": [
                        {"id": "trip", "start": "2026-12-16", "end": "2026-12-18", "title": "出遊"},
                        {"id": "rest", "start": "2026-12-20", "end": "2026-12-21", "title": ""}]}
            result = client.post("/api/tool", json={"name": "update_settings", "args": args}).json()
            self.assertTrue(result["ok"], result)
            saved = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual(saved["settings"]["weekday_windows"], args["weekday_windows"])
            self.assertEqual(saved["settings"]["weekend_windows"], [])
            self.assertEqual(len(saved["settings"]["blocked_dates"]), 5)
            self.assertEqual([(e["title"], e["all_day"]) for e in saved["events"]], [("出遊", True)])
            ok, text = client.portal.call(planner_web.app.state.host.call, "Planner", "get_calendar",
                {"date_from": "2026-12-16", "date_to": "2026-12-21"}, "availability-calendar")
            self.assertTrue(ok)
            days = json.loads(text)["days"]
            self.assertEqual([d["date"] for d in days if d["events"]],
                             ["2026-12-16", "2026-12-17", "2026-12-18"])
            before = store.read_text(encoding="utf-8")
            failed = client.post("/api/tool", json={"name": "update_settings", "args": {
                "weekday_hours": 8, "blocked_ranges": [{"start": "2026-12-18", "end": "2026-12-16"}]}}).json()
            self.assertFalse(failed["ok"])
            self.assertEqual(store.read_text(encoding="utf-8"), before)
            weekly_only = client.post("/api/tool", json={"name": "update_settings",
                "args": {"weekday_hours": 6}}).json()
            self.assertTrue(weekly_only["ok"], weekly_only)
            latest = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual(latest["settings"]["blocked_ranges"], saved["settings"]["blocked_ranges"])
            self.assertEqual(latest["events"], saved["events"])

    def test_reschedule_round_trip(self):
        from mcp import Client
        from starlette.testclient import TestClient

        store = Path(TMP) / "reschedule.json"
        data = planner_server_mcp.empty()
        data["settings"]["today"] = "2026-12-13"
        planner_server_mcp.ops.add_event(data, "討論", date="2026-12-15", start="18:00", end="19:00",
                                         participants=["阿哲", "小美", "小安"])
        planner_server_mcp.ops.add_event(data, "長時間聚會", date="2026-12-20", start="17:00", end="21:00")

        @asynccontextmanager
        async def test_lifespan(app):
            async with Client(planner_server_mcp.mcp) as planner, Client(group_server_mcp.mcp) as group:
                h = planner_web.PlannerHost({"planner": planner, "group": group}, None, [])
                h.audit.path = Path(TMP) / "reschedule-audit.jsonl"
                app.state.host = h
                await h.discover()
                yield

        with (mock.patch.object(planner_server_mcp, "DATA_PATH", store),
              mock.patch.object(planner_server_mcp, "db", data),
              mock.patch.object(planner_web.app.router, "lifespan_context", test_lifespan),
              TestClient(planner_web.app, base_url="http://127.0.0.1:8000") as client):
            proposal = client.post("/api/coordinate", json={"event_id": "e1", "resume": True}).json()
            self.assertTrue(proposal["ok"], proposal)
            resumed = client.post("/api/coordinate", json={"event_id": "e1", "resume": True}).json()
            self.assertEqual(resumed["id"], proposal["id"])
            before_preview = store.read_text(encoding="utf-8")
            meal = {"event_id": "e1", "preview": True, "time_windows": ["lunch"]}
            lunch = client.post("/api/coordinate", json=meal).json()
            self.assertTrue(lunch["ok"], lunch)
            self.assertGreaterEqual(len(lunch["options"]), 3)
            self.assertEqual(len({o["slot"]["date"] for o in lunch["options"]}), len(lunch["options"]))
            self.assertTrue(all(planner_server_mcp.core.reschedule_window(o["slot"]) == ("11:00", "14:00")
                                for o in lunch["options"]))
            self.assertTrue(any(o["slot"]["date"] == "2026-12-14" for o in lunch["options"]))
            self.assertTrue(all("11:00" <= o["slot"]["start_time"] < o["slot"]["end_time"] <= "14:00"
                                for o in lunch["options"]))
            dinner = client.post("/api/coordinate", json={**meal, "time_windows": ["dinner"]}).json()
            self.assertTrue(dinner["ok"], dinner)
            self.assertTrue(all("17:00" <= o["slot"]["start_time"] < o["slot"]["end_time"] <= "20:00"
                                for o in dinner["options"]))
            combined = client.post("/api/coordinate", json={**meal, "time_windows": ["breakfast", "dinner"]}).json()
            self.assertTrue(combined["ok"], combined)
            morning = [o["slot"] for o in combined["options"] if "07:00" <= o["slot"]["start_time"]
                       < o["slot"]["end_time"] <= "10:00"]
            evening = [o["slot"] for o in combined["options"] if "17:00" <= o["slot"]["start_time"]
                       < o["slot"]["end_time"] <= "20:00"]
            self.assertTrue(morning and evening)
            self.assertEqual(len(morning) + len(evening), len(combined["options"]))
            long_meal = client.post("/api/coordinate", json={**meal, "event_id": "e2"}).json()
            self.assertTrue(long_meal["no_slots"], long_meal)
            broad = client.post("/api/coordinate", json={**meal, "event_id": "e2", "time_windows": []}).json()
            self.assertTrue(broad["ok"], broad)
            starts = {o["slot"]["start_time"] for o in broad["options"]}
            self.assertIn("17:00", starts)
            self.assertTrue(any(planner_server_mcp.core.reschedule_window(o["slot"]) == ("07:00", "22:00")
                                for o in broad["options"]))
            self.assertEqual(store.read_text(encoding="utf-8"), before_preview)

            selection = {"event_id": "e1", "time_windows": ["breakfast", "dinner"],
                         "expected_original": combined["original"],
                         "replace_id": proposal["id"], "replace_revision": 0}
            tampered = client.post("/api/coordinate", json={**selection, "selected_slots": [
                morning[0], {"date": morning[0]["date"], "start_time": "14:00", "end_time": "15:00"}]}).json()
            self.assertFalse(tampered["ok"], tampered)
            self.assertEqual(store.read_text(encoding="utf-8"), before_preview)
            proposal = client.post("/api/coordinate", json={**selection, "selected_slots": [morning[0], evening[0]]}).json()
            self.assertTrue(proposal["ok"], proposal)
            self.assertEqual(proposal["time_windows"], ["breakfast", "dinner"])
            self.assertCountEqual([o["slot"] for o in proposal["options"]], [morning[0], evening[0]])
            self.assertIn("1️⃣", proposal["message"]["text"])
            self.assertIn("2️⃣", proposal["message"]["text"])
            self.assertNotIn("3️⃣", proposal["message"]["text"])
            self.assertIn("07:00–10:00 都有空", proposal["message"]["text"])
            self.assertIn("17:00–20:00 都有空", proposal["message"]["text"])
            picked = proposal["options"][0]["slot"]
            args = {"event_id": "e1", "proposal_id": proposal["id"], "revision": 0}
            flexible_reply = client.post("/api/tally", json={**args, "replies": "阿哲：1"}).json()
            self.assertEqual(flexible_reply["people"], [])
            self.assertEqual(flexible_reply["unclear"], ["阿哲：請確認連續空檔中的開始時間。"])

            def call(name, **arguments):
                return client.post("/api/tool", json={"name": name, "args": arguments}).json()

            preview = client.post("/api/tally", json={"option_count": 3, "members": proposal["members"],
                "replies": "阿哲：1\n小美：1、2\n小美：2\n小安：1 不行\n路人：1"}).json()
            self.assertEqual(preview["people"], [{"name": "阿哲", "ok": [1]}])
            self.assertEqual(len(preview["unclear"]), 3)

            saved = call("save_reschedule_replies", **args, replies={"阿哲": [1], "小美": [1]})
            self.assertTrue(saved["ok"], saved)
            args["revision"] = 1
            loaded = client.post("/api/coordinate", json={"event_id": "e1", "load_only": True}).json()
            self.assertEqual(loaded["replies"], {"阿哲": [1], "小美": [1]})
            self.assertEqual(json.loads(store.read_text(encoding="utf-8"))["reschedule_proposals"]["e1"]["replies"],
                             loaded["replies"])
            self.assertFalse(call("apply_reschedule", **args, option=1)["ok"])
            self.assertTrue(call("save_reschedule_replies", **args, replies={name: [1] for name in proposal["members"]})["ok"])
            args["revision"] = 2
            applied = call("apply_reschedule", **args, option=1)
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(applied["state"]["events"][0]["date"], picked["date"])
            self.assertFalse(call("apply_reschedule", **args, option=1)["ok"])

            rebuilt = call("save_reschedule_proposal", event_id="e1", expected_event=applied["state"]["events"][0],
                           slots=[
                               {"date": "2026-12-16", "start_time": "11:00", "end_time": "12:00"},
                               {"date": "2026-12-16", "start_time": "12:00", "end_time": "13:00"},
                               {"date": "2026-12-17", "start_time": "11:00", "end_time": "12:00"},
                           ])
            self.assertTrue(rebuilt["ok"], rebuilt)
            proposal_id = json.loads(rebuilt["result"])["id"]
            rebuilt_card = client.post("/api/coordinate", json={"event_id": "e1", "load_only": True}).json()
            self.assertEqual(rebuilt_card["line_option_groups"], [[1, 2], [3]])
            preview = client.post("/api/tally", json={"event_id": "e1", "proposal_id": proposal_id,
                "revision": 0, "replies": "阿哲：1\n小美：2\n小安：都不行"}).json()
            self.assertEqual(preview["people"], [{"name": "小美", "ok": [3]}, {"name": "小安", "ok": []}])
            self.assertEqual(preview["unclear"], ["阿哲：請確認連續空檔中的開始時間。"])


if __name__ == "__main__":
    unittest.main()
