"""Host 層測試：429 重試（F7）、兩個 MCP Server 的工具／資源／prompt 清單、展示資料、Agent 範圍限制。"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


def rate_limit():
    req = httpx.Request("POST", "https://example.invalid")
    return RateLimitError("429", response=httpx.Response(429, request=req), body=None)


class FakeCompletions:
    def __init__(self, fails):
        self.fails, self.calls = fails, 0

    async def create(self, **_):
        self.calls += 1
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

    def test_gives_up_after_four_tries(self):
        h, comp = host_with(fails=10)
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            with self.assertRaises(RateLimitError):
                asyncio.run(h.llm_create(messages=[]))
        self.assertEqual(comp.calls, 4)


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
        self.assertEqual(len(tools), 30)
        self.assertNotIn("switch_dataset", agents.AGENT_SCOPES["Planner"])  # LLM 不能切換資料
        self.assertTrue(agents.WRITE_TOOLS <= tools)
        self.assertTrue({"get_today", "list_goals", "weekly_review", "validate_events", "propose_stages",
                         "simulate_change", "propose_reschedule", "resolve_conflicts", "save_note", "search_notes",
                         "check_event", "find_free_time"} <= tools)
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
                "title": "讀書會", "original": {"date": "2026-12-23", "start_time": "16:00", "end_time": "18:00"},
                "options": [{"date": "2026-12-18", "start_time": "18:00", "end_time": "20:00"}],
                "names": ["阿哲", "小美"], "reason": "撞期"})
        result = asyncio.run(run())
        text = result.content[0].text if hasattr(result, "content") else result[0].text
        data = json.loads(text)
        self.assertTrue(data["line_url"].startswith("https://line.me/R/share?text="))
        self.assertIn("阿哲", data["text"])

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

    def test_scopes_cover_known_tools(self):
        known = set(planner_web.COORDINATE_TOOL["function"]["name"] for _ in [0])
        async def run():
            return {t.name for t in await planner_server_mcp.mcp.list_tools()} | \
                   {t.name for t in await group_server_mcp.mcp.list_tools()}
        all_tools = asyncio.run(run()) | known
        for agent, scope in agents.AGENT_SCOPES.items():
            self.assertTrue(scope <= all_tools, f"{agent} 範圍裡有不存在的工具：{scope - all_tools}")


if __name__ == "__main__":
    unittest.main()
