"""雲端模式測試（Supabase 都用 mock，不連網）：每人一份資料、新帳號不放展示資料、登入才能用、
token 過期自動換新、一般帳號看不到稽核紀錄、部署網域白名單、稽核紀錄送到 Supabase。"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp()
os.environ.setdefault("PLANNER_DATA", str(Path(TMP) / "p.json"))
os.environ.setdefault("GROUP_DATA", str(Path(TMP) / "g.json"))

import agents  # noqa: E402
import cloud  # noqa: E402
import planner_server_mcp  # noqa: E402
import planner_web  # noqa: E402
import security  # noqa: E402

USER = {"id": "11111111-1111-1111-1111-111111111111", "email": "student@example.com", "admin": False}
ADMIN = {**USER, "email": "owner@example.com", "admin": True}


class PlannerServerCloudStorageTest(unittest.TestCase):
    def test_new_account_starts_blank_and_saves_to_its_own_row(self):
        saved = []
        with (mock.patch.object(planner_server_mcp, "USER_ID", USER["id"]),
              mock.patch.object(planner_server_mcp.cloud, "load_user_data", return_value=None) as load,
              mock.patch.object(planner_server_mcp.cloud, "save_user_data",
                                side_effect=lambda uid, data: saved.append(uid))):
            data = planner_server_mcp.load()
        load.assert_called_once_with(USER["id"])
        self.assertEqual((data["events"], data["goals"]), ([], []))  # 不放展示資料
        self.assertFalse(data.get("demo"))
        self.assertEqual(set(saved), {USER["id"]})

    def test_existing_account_data_is_loaded_not_file(self):
        stored = planner_server_mcp.empty()
        stored["notes"] = [{"id": "n1", "text": "雲端的筆記", "created": "2026-12-01T10:00:00"}]
        with (mock.patch.object(planner_server_mcp, "USER_ID", USER["id"]),
              mock.patch.object(planner_server_mcp.cloud, "load_user_data", return_value=stored),
              mock.patch.object(planner_server_mcp.cloud, "save_user_data")):
            data = planner_server_mcp.load()
        self.assertEqual(data["notes"][0]["text"], "雲端的筆記")

    def test_demo_switch_is_refused_for_cloud_accounts(self):
        with mock.patch.object(planner_server_mcp, "USER_ID", USER["id"]):
            with self.assertRaises(planner_server_mcp.ToolError):
                planner_server_mcp.switch_dataset("demo")


class GuardHostsTest(unittest.TestCase):
    def test_deployed_domain_allowed_only_when_configured(self):
        ok = {"host": "bloomly.onrender.com", "origin": "https://bloomly.onrender.com",
              "content-type": "application/json", "content-length": "20"}
        self.assertEqual(security.RequestGuard(app=None).problem({"method": "GET", "path": "/"}, ok)[0], 403)
        with mock.patch.dict(os.environ, {"ALLOWED_HOSTS": "bloomly.onrender.com"}):
            g = security.RequestGuard(app=None)
        self.assertIsNone(g.problem({"method": "POST", "path": "/api/chat"}, ok))
        self.assertEqual(g.problem({"method": "POST", "path": "/api/chat"},
                                   {**ok, "origin": "https://evil.example"})[0], 403)

    def test_cloud_mode_needs_all_three_keys_and_can_be_forced_local(self):
        keys = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_x",
                "SUPABASE_SECRET_KEY": "sb_secret_x"}
        with mock.patch.dict(os.environ, keys):
            self.assertTrue(cloud.enabled())
            with mock.patch.dict(os.environ, {"BLOOMLY_MODE": "local"}):
                self.assertFalse(cloud.enabled())
        with mock.patch.dict(os.environ, {**keys, "SUPABASE_SECRET_KEY": ""}):
            self.assertFalse(cloud.enabled())


class ToolSelectionTest(unittest.TestCase):
    """省 token：依主題只給相關工具；對不到主題時給全部，不能漏掉需要的工具。"""

    def test_date_question_gets_calendar_tools_only(self):
        tools = agents.select_tools("我12/20有什麼行程？")
        self.assertIn("get_calendar", tools)
        self.assertIn("find_free_time", tools)
        self.assertNotIn("update_settings", tools)
        self.assertNotIn("add_goal", tools)

    def test_goal_command_keeps_goal_write_tools(self):
        tools = agents.select_tools("幫我加一個目標：3/1 要考多益")
        self.assertTrue({"add_goal", "propose_stages", "set_goal_stages"} <= tools)

    def test_settings_and_reports(self):
        self.assertIn("update_settings", agents.select_tools("把每天最多讀書時間改成 3 小時"))
        self.assertIn("get_report", agents.select_tools("給我這週的週報"))

    def test_pending_write_ends_chat_without_more_llm_calls(self):
        """模型送出修改後不再問 LLM：只呼叫 1 次、只有 1 筆待確認（之前會重複送 5 次、燒掉 3 萬 token）。"""
        import json
        from types import SimpleNamespace
        from mcp import Client
        from test_planner import blank
        call = SimpleNamespace(id="c1", function=SimpleNamespace(name="add_event", arguments=json.dumps(
            {"title": "社團會議", "date": "2026-12-22", "start": "19:00", "end": "21:00"})))
        completion = SimpleNamespace(usage=SimpleNamespace(total_tokens=100), choices=[SimpleNamespace(
            message=SimpleNamespace(content="", tool_calls=[call]))])
        create = mock.AsyncMock(return_value=completion)
        llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

        async def run():
            async with Client(planner_server_mcp.mcp) as planner:
                h = planner_web.PlannerHost({"planner": planner}, llm, [], audit=agents.AuditLog(None))
                await h.discover()
                return await h.chat("幫我新增 12/22 晚上 7 點到 9 點的社團會議", "2026-12-13")

        with (mock.patch.object(planner_server_mcp, "DATA_PATH", Path(TMP) / "pending.json"),
              mock.patch.object(planner_server_mcp, "db", blank())):
            result = asyncio.run(run())
        self.assertEqual(create.await_count, 1)
        self.assertEqual(len(result["pending"]), 1)
        self.assertTrue(result["reply"].startswith("已送出"))
        tool_names = {t["function"]["name"] for t in create.await_args.kwargs["tools"]}
        self.assertIn("add_event", tool_names)
        self.assertNotIn("update_settings", tool_names)  # 依主題只給相關工具

    def test_unknown_topic_falls_back_to_all_tools(self):
        self.assertIsNone(agents.select_tools("嗨，你好"))

    def test_every_selected_tool_is_in_planner_scope(self):
        allowed = agents.AGENT_SCOPES["Planner"] | {"coordinate_reschedule"}
        for _, tools in agents.TOPIC_TOOLS:
            self.assertTrue(tools <= allowed, tools - allowed)
        self.assertTrue(agents.CORE_TOOLS <= allowed)


class AuditSinkTest(unittest.TestCase):
    def test_every_audit_entry_goes_to_sink(self):
        got = []
        log = agents.AuditLog(None, sink=got.append)
        log.record("r1", "Guard", "classify_intent", "question")
        self.assertEqual(got[0]["agent"], "Guard")
        self.assertEqual(log.entries[0]["request_id"], "r1")


class FakePool:
    def __init__(self, h):
        self.h, self.users = h, []

    async def get(self, user):
        self.users.append(user["id"])
        self.h.user = {"email": user["email"], "admin": user["admin"]}
        return self.h


class CloudHttpTest(unittest.TestCase):
    """用真的 planner MCP server（記憶體內）＋ mock 的 Supabase Auth，走完整個 HTTP 流程。"""

    def client(self, data):
        from mcp import Client
        from starlette.testclient import TestClient

        @asynccontextmanager
        async def test_lifespan(app):
            async with Client(planner_server_mcp.mcp) as planner:
                h = planner_web.PlannerHost({"planner": planner}, None, [],
                                            audit=agents.AuditLog(None))
                await h.discover()
                app.state.cloud, app.state.pool = True, FakePool(h)
                yield
            app.state.cloud = False

        patches = [mock.patch.object(planner_server_mcp, "DATA_PATH", Path(TMP) / "cloud-http.json"),
                   mock.patch.object(planner_server_mcp, "db", data),
                   mock.patch.object(planner_web.app.router, "lifespan_context", test_lifespan)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        c = TestClient(planner_web.app, base_url="http://127.0.0.1:8000")
        c.__enter__()
        self.addCleanup(c.__exit__, None, None, None)
        return c

    def test_api_requires_login(self):
        from test_planner import blank
        c = self.client(blank())
        r = c.get("/api/state")
        self.assertEqual(r.status_code, 401)
        self.assertTrue(r.json()["login"])
        self.assertEqual(c.post("/api/tool", json={"name": "get_today", "args": {}}).status_code, 401)

    def test_logged_in_user_gets_own_state_but_not_audit(self):
        from test_planner import blank
        c = self.client(blank())
        c.cookies.set(planner_web.COOKIE_AT, "good-token")
        with mock.patch.object(planner_web.cloud, "get_user", mock.AsyncMock(return_value=USER)):
            r = c.get("/api/state")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["user"], {"email": USER["email"], "admin": False})
            self.assertEqual(planner_web.app.state.pool.users, [USER["id"]])
            self.assertEqual(c.get("/api/audit").status_code, 403)
        with mock.patch.object(planner_web.cloud, "get_user", mock.AsyncMock(return_value=ADMIN)):
            self.assertEqual(c.get("/api/audit").status_code, 200)

    def test_expired_token_is_refreshed_and_cookie_renewed(self):
        from test_planner import blank
        c = self.client(blank())
        c.cookies.set(planner_web.COOKIE_AT, "old-token")
        c.cookies.set(planner_web.COOKIE_RT, "refresh-token")

        async def get_user(token):
            return USER if token == "new-token" else None
        with (mock.patch.object(planner_web.cloud, "get_user", side_effect=get_user),
              mock.patch.object(planner_web.cloud, "refresh", mock.AsyncMock(return_value={
                  "access_token": "new-token", "refresh_token": "new-refresh", "expires_in": 3600}))):
            r = c.get("/api/state")
        self.assertEqual(r.status_code, 200)
        self.assertIn("new-token", r.headers.get("set-cookie", ""))
        self.assertIn("HttpOnly", r.headers.get("set-cookie", ""))

    def test_login_sets_httponly_cookie_and_signup_needing_email_confirm_is_explained(self):
        from test_planner import blank
        c = self.client(blank())
        with mock.patch.object(planner_web.cloud, "sign_in", mock.AsyncMock(return_value={
                "access_token": "tok", "refresh_token": "ref", "expires_in": 3600})):
            r = c.post("/api/auth/login", json={"email": "a@b.co", "password": "secret123"})
        self.assertTrue(r.json()["ok"])
        self.assertIn("HttpOnly", r.headers["set-cookie"])
        with mock.patch.object(planner_web.cloud, "sign_up", mock.AsyncMock(return_value={"id": "x"})):
            r = c.post("/api/auth/login", json={"email": "a@b.co", "password": "secret123", "signup": True})
        self.assertFalse(r.json()["ok"])
        self.assertIn("信箱", r.json()["result"])
        r = c.post("/api/auth/login", json={"email": "a@b.co", "password": "short", "signup": True})
        self.assertEqual(r.status_code, 400)
        with mock.patch.object(planner_web.cloud, "sign_in", mock.AsyncMock(
                side_effect=cloud.AuthError("Email 或密碼不正確。"))):
            r = c.post("/api/auth/login", json={"email": "a@b.co", "password": "wrongpass"})
        self.assertEqual(r.json()["result"], "Email 或密碼不正確。")

    def test_password_change_requires_login_and_valid_input(self):
        from test_planner import blank
        c = self.client(blank())
        path = "/api/auth/change-password"
        passwords = {"current_password": "old-password", "new_password": "new-password"}
        with mock.patch.object(cloud, "change_password", new_callable=mock.AsyncMock) as change:
            self.assertEqual(c.post(path, json=passwords).status_code, 401)
            c.cookies.set(planner_web.COOKIE_AT, "old-token")
            with mock.patch.object(cloud, "get_user", mock.AsyncMock(return_value=USER)):
                for body in ([], {**passwords, "new_password": "short"},
                             {**passwords, "new_password": passwords["current_password"]}):
                    with self.subTest(body=body):
                        self.assertEqual(c.post(path, json=body).status_code, 400)
            change.assert_not_awaited()

    def test_password_change_reauthenticates_and_updates_only_the_logged_in_account(self):
        from test_planner import blank
        c = self.client(blank())
        c.cookies.set(planner_web.COOKIE_AT, "old-token", domain="127.0.0.1")
        config = ("https://example.test", "public-key", "admin-secret")
        passwords = {"current_password": "old-password", "new_password": "new-password"}
        credentials_valid = False

        def supabase(request):
            body = json.loads(request.content)
            if request.method == "POST":
                self.assertEqual(request.url.path, "/auth/v1/token")
                self.assertEqual(body, {"email": USER["email"], "password": "old-password"})
                if not credentials_valid:
                    return httpx.Response(400, json={"error_code": "invalid_credentials"})
                return httpx.Response(200, json={"access_token": "fresh-token", "refresh_token": "fresh-refresh",
                                                 "user": {"id": USER["id"]}})
            self.assertTrue(credentials_valid)
            self.assertEqual((request.method, request.url.path), ("PUT", "/auth/v1/user"))
            self.assertEqual(request.headers["authorization"], "Bearer fresh-token")
            self.assertEqual(request.headers["apikey"], "public-key")
            self.assertEqual(body, {"current_password": "old-password", "password": "new-password"})
            return httpx.Response(200, json={"id": USER["id"]})

        async_client = httpx.AsyncClient
        with (mock.patch.object(cloud, "config", return_value=config),
              mock.patch.object(cloud, "get_user", mock.AsyncMock(return_value=USER)),
              mock.patch.object(cloud.httpx, "AsyncClient", side_effect=lambda **kwargs:
                                async_client(transport=httpx.MockTransport(supabase), **kwargs))):
            result = c.post("/api/auth/change-password", json=passwords)
            self.assertEqual(result.status_code, 400)
            self.assertIn("不正確", result.json()["result"])
            credentials_valid = True
            result = c.post("/api/auth/change-password", json={**passwords, "email": "other@example.com"})
        self.assertEqual(result.json(), {"ok": True})
        self.assertEqual(c.cookies.get(planner_web.COOKIE_AT), "fresh-token")
        self.assertIn("HttpOnly", result.headers["set-cookie"])
        self.assertEqual(planner_web.app.state.pool.users, [])

    def test_usage_survives_restart_via_supabase(self):
        """全站與每人的用量存在 ai_usage 表：重開機（新的 UsageStore）讀回今天的數字後，額度一樣有效。"""
        from datetime import date
        from types import SimpleNamespace
        today = date.today().isoformat()
        rows = {"global": {"calls": 2, "tokens": 500}, USER["id"]: {"calls": 3, "tokens": 120}}

        class FakeAsyncClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None, params=None):
                row = rows.get(params["scope"].removeprefix("eq."))
                return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [row] if row else [])

        store = cloud.UsageStore()
        with mock.patch.object(cloud.httpx, "AsyncClient", FakeAsyncClient):
            asyncio.run(store.preload("global", today))
            asyncio.run(store.preload(USER["id"], today))
        budget = security.LlmBudget(per_minute=0, per_day=3, tokens_per_day=0, store=store)
        budget.check()  # 第 3 次：還可以
        with self.assertRaises(security.BudgetExceeded):
            budget.check()  # 重開機前已經用了 2 次，這是第 4 次
        self.assertEqual(budget.snapshot()["calls"], 3)
        h = planner_web.PlannerHost({}, None, [], audit=agents.AuditLog(None), budget=security.LlmBudget(store=store),
                                    per_user_limit=3, user_id=USER["id"], usage=store)
        with self.assertRaises(security.BudgetExceeded):
            h.admit("r", "chat")  # 這個帳號今天已經用了 3 次

    def test_charge_adds_tokens_to_store(self):
        from types import SimpleNamespace
        store = cloud.UsageStore()
        budget = security.LlmBudget(per_minute=0, store=store)
        day = budget.check()
        budget.charge(SimpleNamespace(usage=SimpleNamespace(total_tokens=321)), day=day)
        self.assertEqual(store.totals("global", day), (1, 321))

    def test_per_user_daily_ai_limit(self):
        h = planner_web.PlannerHost({}, None, [], audit=agents.AuditLog(None), per_user_limit=2)
        h.budget.burst = 100
        h.admit("a", "chat")
        h.admit("b", "chat")
        with self.assertRaises(security.BudgetExceeded):
            h.admit("c", "chat")


if __name__ == "__main__":
    unittest.main()
