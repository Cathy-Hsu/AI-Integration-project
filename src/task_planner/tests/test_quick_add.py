"""一句話新增（QuickAddParser／Draft）、聊天的免 LLM 快速路徑、一鍵重排（optimize）預覽與確認。"""
import copy
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from unittest import mock

from test_planner import TODAY, blank, day
import agents
import planner_ops as ops
from quick_add import Draft, QuickAddParser

TMP = tempfile.mkdtemp()
os.environ.setdefault("PLANNER_DATA", str(Path(TMP) / "p.json"))
os.environ.setdefault("GROUP_DATA", str(Path(TMP) / "g.json"))
WED = date(2026, 12, 16)  # 週三


class ParserTest(unittest.TestCase):
    def setUp(self):
        self.p = QuickAddParser(WED)

    def test_complete_sentences(self):
        cases = {
            "明天 15:00-17:00 社團": ("add_event", {"title": "社團", "date": "2026-12-17", "start": "15:00", "end": "17:00"}),
            "後天下午3點到5點 看牙醫": ("add_event", {"title": "看牙醫", "date": "2026-12-18", "start": "15:00"}),
            "12/20 9:00-11:00 期末考": ("add_event", {"title": "期末考", "kind": "exam"}),
            "週五 下午2點半 90分鐘 開會": ("add_event", {"date": "2026-12-18", "start": "14:30", "end": "16:00"}),
            "每週二 19:00-21:00 熱舞社": ("add_event", {"repeat": "weekly", "weekday": 1, "title": "熱舞社"}),
            "1/10 前交報告 10 小時": ("add_goal", {"title": "報告", "due": "2027-01-10", "total_hours": 10}),
            "我要準備 1/5 的多益": ("add_goal", {"title": "多益", "type": "deadline"}),
            "每週運動 3 小時": ("add_goal", {"title": "運動", "type": "weekly", "weekly_hours": 3}),
            # 時數後面接「完成／寫完」、作業寫成 HW：名稱不留「交」和時數片段
            "我12/23前要交巨量資料概論的HW9，至少還要兩小時完成": ("add_goal", {"title": "巨量資料概論的HW9", "due": "2026-12-23", "total_hours": 2}),
            "12/20前交統計報告，大概3小時寫完": ("add_goal", {"title": "統計報告", "total_hours": 3}),
            "12/22 交心得": ("add_goal", {"title": "心得"}),
            # 「作業系統」是課名不是作業；只寫「期末」也是考試，要建考試行程（之後問時間），不是只建目標
            "1/8 作業系統期末 早上9點到11點": ("add_event", {"title": "作業系統期末", "kind": "exam", "start": "09:00"}),
            "1/8前交作業系統期末報告 5 小時": ("add_goal", {"title": "作業系統期末報告", "total_hours": 5}),
        }
        for text, (action, expect) in cases.items():
            with self.subTest(text=text):
                d = self.p.parse(text)
                self.assertEqual(d.action, action)
                self.assertEqual(d.missing, [])
                self.assertTrue(d.sure)
                for k, v in expect.items():
                    self.assertEqual(d.args[k], v)

    def test_final_without_time_becomes_exam_event(self):
        """「1/8 前要準備作業系統期末，大概 10 小時」：建考試行程並帶準備時數，缺的考試時間用追問補。"""
        d = self.p.parse("1/8前要準備作業系統期末，大概10小時")
        self.assertEqual((d.action, d.args["kind"], d.args["prep_hours"]), ("add_event", "exam", "10"))
        self.assertEqual(d.missing, ["time"])

    def test_questions_and_edits_go_to_assistant(self):
        for text in ("今天要做什麼？", "把社團改到明天", "明天的社團取消", "不要新增明天 3-5 的課", "你好",
                     "我這禮拜五早九要考計概期末，需要至少4小時，下午系統Demo，下個禮拜一早九驗收"):
            with self.subTest(text=text):
                self.assertIsNone(self.p.parse(text))

    def test_ambiguous_time_asks_am_or_pm(self):
        d = self.p.parse("下週五 3-5 家教")
        self.assertEqual(d.missing, ["period"])
        self.assertEqual([c["value"] for c in d.question()["choices"]], ["am", "pm"])
        d = d.answer("period", "pm", WED)
        self.assertEqual(d.tool_args()["start"], "15:00")

    def test_exam_without_time_can_be_left_pending(self):
        d = self.p.parse("12/25 期末考")
        self.assertTrue(d.sure)
        self.assertEqual(d.missing, ["time"])
        self.assertTrue(d.answer("time", "pending", WED).tool_args()["time_pending"])
        ev = d.answer("time", "9:00-11:00", WED)
        self.assertEqual(ev.tool_args(), {"title": "期末考", "kind": "exam", "date": "2026-12-25",
                                          "start": "09:00", "end": "11:00"})

    def test_habit_sentences(self):
        p = QuickAddParser(WED)
        cases = {"每天運動30分鐘": ("運動", 3.5, 7), "每週運動3次，每次1小時": ("運動", 3, 3),
                 "一週5天背單字30分": ("背單字", 2.5, 5), "每週跑步3天總共3小時": ("跑步", 3, 3),
                 "每週去健身房兩次 1.5小時": ("健身房", 3, 2)}
        for text, (title, hours, days) in cases.items():
            a = p.parse(text).tool_args()
            self.assertEqual((a["title"], a["weekly_hours"], a["days_per_week"]), (title, hours, days), text)
        self.assertNotIn("days_per_week", p.parse("每週運動3小時").tool_args())  # 每週總量照舊
        self.assertEqual(p.parse("每週三 19:00-20:00 練團").action, "add_event")
        from quick_add import PlanExtractor
        d, = PlanExtractor(WED).drafts({"items": [{"type": "habit", "title": "運動", "days_per_week": 7, "minutes": 30}]})
        self.assertEqual(d.tool_args(), {"title": "運動", "type": "weekly", "weekly_hours": 3.5, "days_per_week": 7})

    def test_time_question_can_turn_into_task(self):
        d = Draft("add_event", {"title": "教學伴後測紀錄表跟生命故事", "kind": "event", "date": "2026-12-20"}, ["time"])
        self.assertIn("goal", [c["value"] for c in d.question()["choices"]])
        g = d.answer("time", "這是要做的事，12/20截止，我應該要花2小時做，要怎麼處理", WED)
        self.assertEqual((g.action, g.missing), ("add_goal", []))
        self.assertEqual(g.tool_args(), {"title": "教學伴後測紀錄表跟生命故事", "type": "deadline",
                                         "due": "2026-12-20", "total_hours": 2.0})
        g = d.answer("time", "goal", WED)  # 按按鈕：再問時數
        self.assertEqual(g.missing, ["hours"])
        g = Draft.from_json(g.to_json()).answer("hours", "3", WED)
        self.assertEqual(g.tool_args()["total_hours"], 3)

    def test_draft_round_trip_rejects_tampering(self):
        d = self.p.parse("明天 社團聚餐")
        again = Draft.from_json(json.loads(json.dumps(d.to_json())))
        self.assertEqual(again.missing, ["time"])
        with self.assertRaises(ValueError):
            Draft.from_json({"action": "delete_goal", "args": {}, "missing": []})
        with self.assertRaises(ValueError):
            Draft.from_json({"action": "add_event", "args": {"settings": 1}, "missing": []})
        with self.assertRaises(ValueError):
            again.answer("period", "pm", WED)  # 不是目前要回答的那題


class OptimizeTest(unittest.TestCase):
    def fixture(self):
        data = blank()
        ops.apply(data, "add_goal", {"title": "機測準備", "due": day(20), "total_hours": 12})
        # 模擬手動擠在同一天的時段，加上一段使用者固定的
        future = [s for s in data["sessions"] if s["status"] == "planned"]
        for s in future[:3]:
            s["date"] = day(1)
        future[0]["pinned"] = True
        return data

    def test_preview_explains_and_confirm_keeps_pinned(self):
        data = self.fixture()
        before = copy.deepcopy(data)
        preview = ops.preview_makeup(data, "optimize", {})
        self.assertEqual(data, before)  # 預覽不寫入
        self.assertIn(preview["verdict"], ("better", "mixed", "no_gain", "same"))
        self.assertTrue(preview["reasons"] or preview["verdict"] == "same")
        self.assertIn("固定", preview["kept_note"])
        args = {"action": "optimize", "args": {}, "revision": preview["revision"], "slots": []}
        ops.confirm_makeup(data, "optimize", {}, preview["revision"], [])
        pinned = next(s for s in before["sessions"] if s.get("pinned"))
        self.assertIn(pinned, data["sessions"])
        self.assertTrue(agents.verify_write("confirm_makeup", args, before, data)[0])

    def test_stale_preview_is_rejected(self):
        data = self.fixture()
        preview = ops.preview_makeup(data, "optimize", {})
        ops.apply(data, "add_event", {"title": "社團", "date": day(2), "start": "19:00", "end": "21:00"})
        with self.assertRaises(ValueError):
            ops.confirm_makeup(data, "optimize", {}, preview["revision"], [])

    def test_optimize_takes_no_args(self):
        with self.assertRaises(ValueError):
            ops.preview_makeup(self.fixture(), "optimize", {"goal_id": "g1"})


class ChatFastPathTest(unittest.TestCase):
    def run_app(self, data, fn, llm=None):
        from mcp import Client
        from starlette.testclient import TestClient
        import planner_server_mcp
        import planner_web

        @asynccontextmanager
        async def lifespan(app):
            async with Client(planner_server_mcp.mcp) as planner:
                model = llm
                if model is None:
                    model = mock.Mock()  # 快速路徑不應該碰到 LLM
                    model.chat.completions.create = mock.AsyncMock(side_effect=AssertionError("不該呼叫 LLM"))
                h = planner_web.PlannerHost({"planner": planner}, model, [], chat_store=getattr(self, "chat_store", None))
                h.audit.path = Path(TMP) / "quick-audit.jsonl"
                app.state.host = h
                await h.discover()
                yield

        with (mock.patch.object(planner_server_mcp, "DATA_PATH", Path(TMP) / "quick.json"),
              mock.patch.object(planner_server_mcp, "db", data),
              mock.patch.object(planner_web.app.router, "lifespan_context", lifespan),
              TestClient(planner_web.app, base_url="http://127.0.0.1:8000") as client):
            fn(client)

    def test_goal_sentence_in_chat_uses_no_llm_and_waits_for_confirm(self):
        data = blank()

        def check(client):
            r = client.post("/api/chat", json={"message": "準備期末考 12/30 20小時"}).json()
            self.assertIs(r["llm"], False)
            item, = r["pending"]
            self.assertEqual(item["tool"], "add_goal")
            self.assertEqual(r["state"]["goals"], [])
            done = client.post("/api/confirm", json={"id": item["id"], "approve": True}).json()
            self.assertTrue(done["verified"], done)
            self.assertEqual(done["state"]["goals"][0]["total_hours"], 20)
        self.run_app(data, check)

    def test_exam_goal_keeps_chapters_and_separates_estimated_hours(self):
        message = "我下下禮拜一要考作業系統期末(CH7、8、9、10、16），應該需要讀8個小時"

        def check(client):
            r = client.post("/api/chat", json={"message": message}).json()
            self.assertIs(r["llm"], False)
            self.assertEqual(r["draft"]["missing"], ["time"])
            preview = client.post("/api/quick", json={"draft": r["draft"], "field": "time", "value": "pending"}).json()
            item, = preview["pending"]
            self.assertEqual(item["tool"], "add_event")
            self.assertEqual(item["args"]["title"], "作業系統期末(CH7、8、9、10、16)")
            done = client.post("/api/confirm", json={"id": item["id"], "approve": True}).json()
            self.assertTrue(done["verified"], done)
            event, = done["state"]["events"]
            goal, = done["state"]["goals"]
            self.assertTrue(event["time_pending"])
            self.assertEqual((goal["exam_event_id"], goal["due"], goal["total_hours"]), (event["id"], day(14), 8))

        self.run_app(blank(), check)

    def test_assignment_preserves_midnight_and_offers_reminder(self):
        def check(client):
            r = client.post("/api/chat", json={"message": "我巨量資料概論作業是下禮拜四00:00截止"}).json()
            d = r["draft"]
            self.assertEqual((d["args"]["title"], d["args"]["due"], d["args"]["due_time"]),
                             ("巨量資料概論作業", day(10), "00:00"))
            self.assertEqual(d["question"]["field"], "hours")
            self.assertIn("auto", [c["value"] for c in d["question"]["choices"]])
            preview = client.post("/api/quick", json={"draft": d, "field": "hours", "value": "reminder"}).json()
            item, = preview["pending"]
            done = client.post("/api/confirm", json={"id": item["id"], "approve": True}).json()
            self.assertTrue(done["verified"], done)
            goal, = done["state"]["goals"]
            self.assertEqual((goal["due_time"], goal["reminder_only"]), ("00:00", True))
            self.assertFalse(done["state"]["sessions"])
        self.run_app(blank(), check)

    def test_manual_exam_links_and_moves_existing_goal(self):
        data = blank()
        ops.apply(data, "add_goal", {"title": "讀計概", "due": day(14), "total_hours": 2})
        goal_id = data["goals"][0]["id"]
        args = {"title": "計概期末", "kind": "exam", "date": day(10), "time_pending": True, "link_goal_id": goal_id}
        self.assertTrue(ops.check_event(data, args)["valid"])
        ops.apply(data, "add_event", args)
        event, = data["events"]
        goal, = data["goals"]
        self.assertEqual((goal["id"], goal["exam_event_id"], goal["due"]), (goal_id, event["id"], day(10)))
        ops.apply(data, "update_event", {"event_id": event["id"], "date": day(11),
                                        "start": "09:00", "end": "10:00", "time_pending": False})
        self.assertEqual((goal["due"], goal["due_time"]), (day(11), "09:00"))
        self.assertTrue(all(s["date"] < day(11) or s["date"] == day(11) and s["end"] <= "09:00" for s in data["sessions"]))

    def test_timed_deadline_cuts_off_study_slots_on_due_day(self):
        for cutoff, expected in (("00:00", []), ("10:00", ["10:00"])):
            with self.subTest(cutoff=cutoff):
                data = blank()
                data["settings"]["blocked_dates"] = [day(0)]
                data["settings"]["weekday_windows"] = [["09:00", "12:00"]]
                ops.apply(data, "add_goal", {"title": "作業", "due": day(1), "due_time": cutoff, "total_hours": 2})
                self.assertEqual([s["end"] for s in data["sessions"]], expected)

    def test_dotted_evening_meeting_is_previewed_and_added_to_calendar(self):
        message = "明天晚上9.-10.要開會討論人工智能增強軟體工程，跟許、蘇、高"

        def check(client):
            preview = client.post("/api/chat", json={"message": message}).json()
            item, = preview["pending"]
            self.assertEqual(item["tool"], "add_event")
            self.assertEqual(item["args"], {
                "title": "開會討論人工智能增強軟體工程", "date": day(1),
                "start": "21:00", "end": "22:00", "participants": ["許", "蘇", "高"],
            })
            self.assertEqual(preview["state"]["events"], [])
            self.assertEqual(preview["state"]["notes"], [])
            confirmed = client.post("/api/confirm", json={"id": item["id"], "approve": True}).json()
            self.assertTrue(confirmed["verified"], confirmed)
            event, = confirmed["state"]["events"]
            self.assertEqual((event["date"], event["start"], event["end"]), (day(1), "21:00", "22:00"))
            self.assertEqual(event["participants"], ["許", "蘇", "高"])

        self.run_app(blank(), check)

    def test_pending_goal_can_be_edited_before_confirm(self):
        data = blank()

        def check(client):
            r = client.post("/api/chat", json={"message": "準備期末考 12/30 20小時"}).json()
            item, = r["pending"]
            r = client.post("/api/revise", json={"id": item["id"], "args": {"title": "做系統", "total_hours": 6,
                                                                           "due": day(10), "settings": {"x": 1}}}).json()
            self.assertTrue(r["ok"], r)
            new = r["item"]
            self.assertEqual(new["args"]["total_hours"], 6)
            self.assertEqual(new["args"]["title"], "做系統")
            self.assertNotIn("settings", new["args"])  # 只能改目標本身的欄位
            self.assertEqual(r["state"]["goals"], [])  # 改了還是要再按確認
            bad = client.post("/api/revise", json={"id": new["id"], "args": {"due": day(-3)}}).json()
            self.assertFalse(bad["ok"])
            done = client.post("/api/confirm", json={"id": new["id"], "approve": True}).json()  # 改壞時原卡片保留
            self.assertTrue(done["verified"], done)
            self.assertEqual(done["state"]["goals"][0]["total_hours"], 6)
            old = client.post("/api/confirm", json={"id": item["id"], "approve": True}).json()
            self.assertFalse(old["ok"])  # 舊卡片已被取代
        self.run_app(data, check)

    def test_chat_log_records_messages_and_confirmations(self):
        import chat_log
        path = Path(TMP) / "chat-log-test.jsonl"
        path.unlink(missing_ok=True)
        self.chat_store = chat_log.FileChatLog(path)
        try:
            def check(client):
                r = client.post("/api/chat", json={"message": "準備期末考 12/30 20小時"}).json()
                client.post("/api/confirm", json={"id": r["pending"][0]["id"], "approve": True})
                items = client.get("/api/chat/history").json()["items"]
                self.assertEqual([i["role"] for i in items], ["user", "bot", "bot"])
                self.assertEqual(items[0]["text"], "準備期末考 12/30 20小時")
                self.assertIn("期末考", items[1]["text"])
                self.assertTrue(items[2]["text"].startswith("✓ 已執行"))
                self.assertTrue(client.post("/api/chat/clear", json={}).json()["ok"])
                self.assertEqual(client.get("/api/chat/history").json()["items"], [])
            self.run_app(blank(), check)
            # 檔案版：重開後讀得回來；送給 LLM 的背景只取最近幾則
            log = chat_log.FileChatLog(path)
            for i in range(12):
                log.add("user" if i % 2 == 0 else "bot", f"第{i}則")
            again = chat_log.FileChatLog(path)
            self.assertEqual(len(again.items), 12)
            self.assertEqual([m["content"] for m in again.background(3)], ["第9則", "第10則", "第11則"])
            self.assertEqual(again.background(1)[0]["role"], "assistant")
        finally:
            del self.chat_store
            path.unlink(missing_ok=True)

    def test_participants_from_sentence_and_edit(self):
        p = QuickAddParser(WED)
        d = p.parse("12/22 下午2點到4點跟阿哲、小美一起專題Demo")
        self.assertEqual(d.args["participants"], ["阿哲", "小美"])
        self.assertEqual(d.args["title"], "專題Demo")
        self.assertNotIn("participants", p.parse("12/20 紀錄表跟生命故事 15:00-17:00").args)  # 沒說「一起」不算人名
        self.assertNotIn("participants", p.parse("12/22 14:00-16:00 跟大家一起聚餐").args)
        from quick_add import PlanExtractor
        d, = PlanExtractor(WED).drafts({"items": [{"type": "event", "title": "專題Demo", "date": "2026-12-22",
                                                    "start": "14:00", "end": "16:00", "with": ["阿哲", "我", "阿哲"]}]})
        self.assertEqual(d.tool_args()["participants"], ["阿哲"])

        def check(client):
            r = client.post("/api/chat", json={"message": "12/22 下午2點到4點專題Demo"}).json()
            item, = r["pending"]
            r = client.post("/api/revise", json={"id": item["id"], "args": {"participants": ["阿哲", "小美", ""]}}).json()
            self.assertTrue(r["ok"], r)
            done = client.post("/api/confirm", json={"id": r["item"]["id"], "approve": True}).json()
            ev = [e for e in done["state"]["events"] if e["title"] == "專題Demo"][0]
            self.assertEqual(ev["participants"], ["阿哲", "小美"])
        self.run_app(blank(), check)

    def test_prep_offer_for_demo_like_events(self):
        from quick_add import prep_offer, prep_goal
        o = prep_offer("add_event", {"title": "專題Demo", "kind": "event", "date": "2026-12-22"})
        self.assertEqual((o["title"], o["due"]), ("準備：專題Demo", "2026-12-22"))
        for args in ({"title": "聚餐", "date": "2026-12-22"},
                     {"title": "資料庫系統", "kind": "class", "repeat": "weekly", "weekday": 0},
                     {"title": "準備期末考", "date": "2026-12-22"}):
            self.assertIsNone(prep_offer("add_event", args), args)
        self.assertIsNone(prep_offer("add_goal", {"title": "期末報告", "due": "2026-12-22"}))
        with self.assertRaises(ValueError):
            prep_goal("準備：Demo", WED.isoformat(), "4", WED)  # 當天來不及
        self.assertNotIn("total_hours", prep_goal("準備：Demo", "2026-12-22", "auto", WED).args)

        def check(client):
            r = client.post("/api/chat", json={"message": f"{day(6)[5:].replace('-', '/')} 14:00-16:00 專題Demo"}).json()
            item, = r["pending"]
            self.assertEqual(item["prep"]["due"], day(6))
            r = client.post("/api/prep", json={"title": item["prep"]["title"], "due": item["prep"]["due"], "hours": "4"}).json()
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["item"]["args"]["total_hours"], 4)
            self.assertEqual(r["state"]["goals"], [])  # 還沒確認
            for pid in (item["id"], r["item"]["id"]):
                self.assertTrue(client.post("/api/confirm", json={"id": pid, "approve": True}).json()["ok"])
            st = client.get("/api/state").json()
            st = st.get("state", st)
            goal, = st["goals"]
            self.assertEqual((goal["title"], goal["due"]), ("準備：專題Demo", day(6)))
            prep = [x for x in st["sessions"] if x["goal_id"] == goal["id"]]
            self.assertTrue(prep and all(x["date"] < day(6) for x in prep))  # 準備時段都在 Demo 之前
        self.run_app(blank(), check)

    def test_stage_preview_shows_dates_without_writing(self):
        def check(client):
            args = {"title": "生命故事", "type": "deadline", "due": day(6), "total_hours": 3,
                    "stages": [{"title": "撰寫", "hours": 2}, {"title": "校稿", "hours": 1}]}
            r = client.post("/api/preview", json={"tool": "add_goal", "args": args}).json()
            self.assertTrue(r["ok"], r)
            plan = r["plan"]
            self.assertEqual([x["title"] for x in plan["stages"]], ["撰寫", "校稿"])
            self.assertTrue(all(x["start"] and x["end"] < day(6) for x in plan["stages"]))
            self.assertAlmostEqual(sum((int(x["end"][:2]) * 60 + int(x["end"][3:]) - int(x["start"][:2]) * 60 - int(x["start"][3:]))
                                       for x in plan["sessions"]) / 60, 3)
            self.assertTrue(all(x["date"] < day(6) for x in plan["sessions"]))
            st = client.get("/api/state").json()
            self.assertEqual(st.get("state", st)["goals"], [])  # 只是試排
            bad = client.post("/api/preview", json={"tool": "delete_goal", "args": {"goal_id": "g1"}})
            self.assertEqual(bad.status_code, 400)
        self.run_app(blank(), check)

    def test_event_detail_question_answers_from_calendar(self):
        data = blank()
        data["events"].append({"id": "e9", "title": "專題驗收", "kind": "event", "date": day(5), "start": "12:00",
                               "end": "12:30", "place": "SL245", "participants": ["黃", "蘇"], "priority": "normal",
                               "notes": "", "repeat": "none", "buffer_minutes": 20})

        def check(client):
            r = client.post("/api/chat", json={"message": "我專題驗收地點在哪"}).json()
            self.assertIn("SL245", r["reply"])
            self.assertIn("12:00–12:30", r["reply"])
            self.assertIs(r.get("llm"), False)  # 不用 AI
            r = client.post("/api/chat", json={"message": "專題驗收跟誰一起"}).json()
            self.assertIn("黃、蘇", r["reply"])
        self.run_app(data, check)

    def test_quick_endpoint_follow_up_and_agenda(self):
        data = blank()

        def check(client):
            r = client.post("/api/quick", json={"text": "明天 社團聚餐"}).json()
            self.assertEqual(r["draft"]["missing"], ["time"])
            r = client.post("/api/quick", json={"draft": r["draft"], "field": "time", "value": "晚上7點到9點"}).json()
            item, = r["pending"]
            self.assertEqual((item["args"]["start"], item["args"]["end"]), ("19:00", "21:00"))
            client.post("/api/confirm", json={"id": item["id"], "approve": True})
            r = client.post("/api/chat", json={"message": "明天要做什麼？"}).json()
            self.assertIs(r["llm"], False)
            self.assertIn("社團聚餐", r["reply"])
            r = client.post("/api/quick", json={"text": "你好嗎"}).json()
            self.assertFalse(r["understood"])
            # 「週X有空嗎」：日期由程式換算，不交給 LLM（之前 LLM 把週五算成別天）
            r = client.post("/api/chat", json={"message": "我週五有空嗎"}).json()  # 今天 12/07 週一
            self.assertIs(r["llm"], False)
            self.assertIn("12/11（五）", r["reply"])
            self.assertIn("有空", r["reply"])
            r = client.post("/api/chat", json={"message": "週一要做什麼"}).json()  # 今天就是週一
            self.assertIn("12/7（一）", r["reply"])
        self.run_app(data, check)

    def test_long_message_uses_one_llm_call_and_gives_cards(self):
        data = blank()  # 今天 2026-12-07（週一）
        items = {"items": [
            {"type": "event", "title": "計概期末考", "kind": "exam", "date": day(4), "start": "09:00", "end": None},
            {"type": "goal", "title": "考計概期末，應該需要讀 4 小時", "due": day(4), "hours": 4},
            {"type": "event", "title": "系統Demo", "date": day(4), "start": None, "end": None, "hint": "下午"},
            {"type": "event", "title": "專題驗收", "date": day(7), "start": "12:00", "end": "13:00"},
            {"type": "goal", "title": "做驗收系統", "due": day(7), "hours": 6}]}
        reply = mock.Mock(usage=mock.Mock(total_tokens=300))
        reply.choices = [mock.Mock(message=mock.Mock(content=json.dumps(items, ensure_ascii=False)))]
        llm = mock.Mock()
        llm.chat.completions.create = mock.AsyncMock(return_value=reply)
        msg = "我這禮拜五早九要考計概期末，需要讀 4 小時，下午系統Demo，下個禮拜一中午專題驗收，還要再做 6 小時"

        def check(client):
            r = client.post("/api/chat", json={"message": msg}).json()
            self.assertEqual(llm.chat.completions.create.await_count, 1)
            self.assertNotIn("tools", llm.chat.completions.create.await_args.kwargs)  # 只拆清單，不跑工具迴圈
            kinds = [next(iter(b)) for b in r["batch"]]
            self.assertEqual(kinds, ["draft", "pending", "draft", "pending", "pending"])
            self.assertEqual(r["batch"][0]["draft"]["missing"], ["length"])
            self.assertIn("下午", r["batch"][2]["draft"]["question"]["text"])
            self.assertEqual(r["state"]["goals"], [])  # 還沒確認，什麼都沒寫
            goal = r["batch"][1]["pending"]
            self.assertEqual(goal["args"]["title"], "計概期末")
            self.assertTrue(goal["audit"]["added"])  # 確認前就能預覽會排在哪
            for b in r["batch"]:
                if "pending" in b:
                    done = client.post("/api/confirm", json={"id": b["pending"]["id"], "approve": True}).json()
                    self.assertTrue(done["verified"], done)
            self.assertEqual(len(done["state"]["goals"]), 2)
        self.run_app(data, check, llm)


class AdjacentSessionTest(unittest.TestCase):
    def test_same_goal_is_not_split_into_touching_pieces(self):
        data = blank()
        ops.apply(data, "add_goal", {"title": "計概期末考", "due": day(2), "total_hours": 4})
        by_day = {}
        for s in data["sessions"]:
            by_day.setdefault(s["date"], []).append(s)
        for sessions in by_day.values():
            sessions.sort(key=lambda s: s["start"])
            for a, b in zip(sessions, sessions[1:]):
                self.assertNotEqual(a["end"], b["start"], sessions)


class DateTableTest(unittest.TestCase):
    def test_planner_prompt_has_weekday_table(self):
        """Planner 的系統提示附上程式算好的日期對照表，LLM 不用自己推星期幾。"""
        import planner_server_mcp as server
        text = server.prompt_planner("2026-12-18")
        self.assertIn("2026-12-18=這週五（今天）", text)
        self.assertIn("2026-12-22=下週二", text)

    def test_registered_prompt_sends_rules(self):
        """實際經 MCP 送出的 planner_agent 要含規則，不能只有日期表。"""
        import asyncio
        import planner_server_mcp as server
        sent = asyncio.run(server.mcp.get_prompt("planner_agent", {"today": "2026-12-18"}))
        self.assertIn("規則：", sent.messages[0].content.text)
        self.assertIn("2026-12-18=這週五（今天）", sent.messages[0].content.text)


if __name__ == "__main__":
    unittest.main()
