"""v3 新功能的測試：排程盡量不動、挪動時說出挪到哪、晚上回報（做了一部分／沒做／階段提早完成）、
數據、日報週報，以及「一連串修改之後」的排程性質測試。

執行：.venv_mcp\\Scripts\\python.exe -m unittest discover -s src\\task_planner\\tests -v
"""
import random
import sys
import unittest
from collections import defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agents  # noqa: E402
import planner_core as core  # noqa: E402
import planner_ops as ops  # noqa: E402
from test_planner import TODAY, blank, day, overlaps  # noqa: E402


def future(d):
    return {s["id"]: (s["date"], s["start"], s["end"]) for s in d["sessions"]
            if s["status"] == "planned" and s["date"] >= TODAY.isoformat()}


def setup_two_goals():
    d = blank()
    ops.apply(d, "add_goal", {"title": "多益考到 750", "due": day(30), "total_hours": 12, "kind": "exam"})
    ops.apply(d, "add_goal", {"title": "每週運動", "type": "weekly", "weekly_hours": 3})
    return d


class StableTest(unittest.TestCase):
    def test_unrelated_change_keeps_sessions(self):
        """加一個不會撞到任何讀書時段的行程：原本排好的時段一段都不動。"""
        d = setup_two_goals()
        before = future(d)
        ops.apply(d, "add_event", {"title": "早上的課", "kind": "event", "date": day(5), "start": "08:00", "end": "09:00"})
        self.assertEqual(before, future(d))

    def test_new_goal_does_not_shuffle_old_ones(self):
        d = setup_two_goals()
        before = future(d)
        ops.apply(d, "add_goal", {"title": "報告", "due": day(20), "total_hours": 4, "kind": "report"})
        after = future(d)
        self.assertEqual({k: v for k, v in after.items() if k in before}, before)

    def test_clash_moves_only_that_session_and_says_where(self):
        """新行程壓到一段讀書：只挪那一段，而且回覆裡寫出「原本 → 現在」。"""
        d = setup_two_goals()
        target = next(s for s in d["sessions"] if s["date"] > TODAY.isoformat() and s["goal_id"] == "g1")
        before = future(d)
        msg = ops.apply(d, "add_event", {"title": "社團", "kind": "event", "date": target["date"],
                                         "start": target["start"], "end": target["end"]})
        self.assertIn("讀書時段調整", msg)
        self.assertIn(core.slot_text(target), msg)
        ch = d["changes"]
        self.assertEqual(len(ch["moves"]), 1)
        self.assertEqual(ch["moves"][0]["from"]["id"], target["id"])
        unchanged = {k: v for k, v in before.items() if k != target["id"]}
        self.assertEqual({k: v for k, v in future(d).items() if k in unchanged}, unchanged)

    def test_check_event_previews_moves(self):
        d = setup_two_goals()
        target = next(s for s in d["sessions"] if s["date"] > TODAY.isoformat())
        c = ops.check_event(d, {"title": "社團", "kind": "event", "date": target["date"],
                                "start": target["start"], "end": target["end"]})
        self.assertEqual(c["moves"][0]["from"]["id"], target["id"])
        self.assertTrue(c["moves"][0]["to"]["date"])

    def test_less_hours_trims_latest(self):
        d = setup_two_goals()
        ops.apply(d, "update_goal", {"goal_id": "g1", "total_hours": 6})
        hours = sum(core.session_hours(s) for s in d["sessions"] if s["goal_id"] == "g1")
        self.assertLessEqual(hours, 6.5)
        self.assertTrue(d["changes"]["removed"])

    def test_falls_back_to_full_replan_when_stuck(self):
        """保留原位會排不完時，改用完整重排，不會因為「不想動」而少排。"""
        d = blank(weekday_hours=2, weekend_hours=2, max_goal_hours_per_day=2)
        ops.apply(d, "add_goal", {"title": "慢慢來", "due": day(40), "total_hours": 20})
        ops.apply(d, "add_goal", {"title": "急件", "due": day(6), "total_hours": 10})
        self.assertNotIn("g2", d["plan"]["shortfall"])


class ReportSessionTest(unittest.TestCase):
    def setUp(self):
        self.d = setup_two_goals()
        self.s = next(s for s in self.d["sessions"] if s["date"] == TODAY.isoformat() and s["goal_id"] == "g1")

    def test_partial_counts_minutes_and_reflows_rest(self):
        planned_before = sum(core.session_hours(s) for s in self.d["sessions"]
                             if s["goal_id"] == "g1" and s["status"] == "planned")
        msg = ops.apply(self.d, "report_session", {"session_id": self.s["id"], "status": "partial", "minutes": 30,
                                                   "note": "Ch5 讀到 5.3"})
        self.assertIn("30 分鐘", msg)
        self.assertEqual(self.s["note"], "Ch5 讀到 5.3")
        self.assertAlmostEqual(core.credit(self.s), 0.5)
        p = core.goal_progress(self.d, self.d["goals"][0], TODAY)
        self.assertAlmostEqual(p["done_hours"], 0.5)
        left = sum(core.session_hours(s) for s in self.d["sessions"]
                   if s["goal_id"] == "g1" and s["status"] == "planned")
        self.assertGreaterEqual(left + 0.5, 12 - 0.5)  # 剩下的時數還在計畫裡
        self.assertLess(left, planned_before)

    def test_partial_needs_sane_minutes(self):
        with self.assertRaises(ValueError):
            ops.apply(self.d, "report_session", {"session_id": self.s["id"], "status": "partial", "minutes": 999})

    def test_overdue_partial_keeps_progress_and_only_replans_remaining_time(self):
        self.s["date"] = day(-1)
        self.assertIn(self.s["id"], [s["id"] for s in core.today_view(self.d, TODAY)["missed"]])
        ops.apply(self.d, "report_session", {"session_id": self.s["id"], "status": "partial", "minutes": 30,
                                             "note": "讀到第 20 頁"})
        self.assertEqual(self.s["note"], "讀到第 20 頁")
        self.assertEqual(core.credit(self.s), 0.5)
        self.assertNotIn(self.s, core.missed_sessions(self.d, TODAY))
        remaining = sum(core.session_hours(s) for s in self.d["sessions"]
                        if s["goal_id"] == self.s["goal_id"] and s["status"] == "planned" and s["date"] >= day(0))
        self.assertEqual(remaining, 11.5)

    def test_missed_hours_are_replanned(self):
        ops.apply(self.d, "report_session", {"session_id": self.s["id"], "status": "missed", "note": "發燒"})
        self.assertEqual(self.s["status"], "missed")
        planned = sum(core.session_hours(s) for s in self.d["sessions"]
                      if s["goal_id"] == "g1" and s["status"] == "planned")
        self.assertGreaterEqual(planned, 12 - 0.5)
        self.assertNotIn(self.s, core.missed_sessions(self.d, TODAY))  # 回報過的不會再出現在「沒做到」

    def test_missed_today_moves_to_later_days(self):
        """今天回報「沒做」：剩下的不會又塞回今天（例如凌晨回報時，同一個時段又被排回去）。"""
        self.d["settings"]["weekday_hours"] = 8
        ops.apply(self.d, "report_session", {"session_id": self.s["id"], "status": "missed"})
        new_today = [s for s in self.d["sessions"] if s["date"] == TODAY.isoformat() and s["status"] == "planned"
                     and s["id"] != self.s["id"] and s["goal_id"] == "g1" and not s.get("pinned")]
        self.assertEqual(new_today, [])

    def test_future_session_cannot_be_reported(self):
        later = next(s for s in self.d["sessions"] if s["date"] > TODAY.isoformat())
        with self.assertRaises(ValueError):
            ops.apply(self.d, "report_session", {"session_id": later["id"], "status": "done"})

    def test_stage_done_saves_hours_and_moves_on(self):
        g = self.d["goals"][0]
        ops.apply(self.d, "set_goal_stages", {"goal_id": g["id"], "stages": [
            {"title": "準備", "hours": 2}, {"title": "練習", "hours": 10},
        ]})
        first = g["stages"][0]
        total = g["total_hours"]
        ops.apply(self.d, "report_session", {"session_id": self.s["id"], "status": "done", "stage_done": True})
        self.assertTrue(first["done"])
        self.assertLess(g["total_hours"], total)
        later = [s for s in self.d["sessions"] if s["goal_id"] == g["id"] and s["date"] > TODAY.isoformat()
                 and s["status"] == "planned"]
        self.assertTrue(all(s["stage"] != first["title"] for s in later))

    def test_guard_and_auditor_know_report(self):
        self.assertIn("report_session", agents.WRITE_TOOLS)
        self.assertEqual(agents.classify_intent("多益那段我只做了 30 分鐘"), "command")
        before = {"sessions": [dict(s) for s in self.d["sessions"]]}
        args = {"session_id": self.s["id"], "status": "partial", "minutes": 40}
        ops.apply(self.d, "report_session", args)
        ok, _ = agents.verify_write("report_session", args, before, self.d)
        self.assertTrue(ok)


    def test_actual_minutes_and_reason_are_saved_and_audited(self):
        for args in ({"status": "done", "actual_minutes": 75}, {"status": "missed", "miss_reason": "tired"},
                     {"status": "partial", "progress_percent": 50, "remaining_minutes": 30, "actual_minutes": 60}):
            d = setup_two_goals()
            s = next(s for s in d["sessions"] if s["date"] == TODAY.isoformat() and s["goal_id"] == "g1")
            args = {"session_id": s["id"], **args}
            before = {"sessions": [dict(x) for x in d["sessions"]]}
            ops.apply(d, "report_session", args)
            self.assertEqual(s.get("actual_minutes"), args.get("actual_minutes"))
            self.assertEqual(s.get("miss_reason"), args.get("miss_reason"))
            self.assertTrue(agents.verify_write("report_session", args, before, d)[0])
            ops.apply(d, "mark_session", {"session_id": s["id"], "status": "planned"})
            self.assertFalse(set(ops.REPORT_FIELDS) & set(s))  # 改回還沒做：回報內容一起清掉

    def test_actual_minutes_and_reason_reject_nonsense(self):
        for args in ({"status": "missed", "actual_minutes": 30}, {"status": "done", "miss_reason": "tired"},
                     {"status": "missed", "miss_reason": "lazy"}, {"status": "done", "actual_minutes": 0},
                     {"status": "done", "actual_minutes": 9999}):
            with self.subTest(args), self.assertRaises(ValueError):
                ops.apply(self.d, "report_session", {"session_id": self.s["id"], **args})
        self.assertEqual(self.s["status"], "planned")

    def test_weekly_report_shows_estimate_accuracy_and_reasons(self):
        text = core.weekly_report(self.d, TODAY)["text"]
        self.assertNotIn("估時準不準", text)  # 沒人填過就不顯示
        ops.apply(self.d, "report_session", {"session_id": self.s["id"], "status": "done", "actual_minutes": 150})
        other = next(s for s in self.d["sessions"] if s["status"] == "planned")
        other["date"] = TODAY.isoformat()
        ops.apply(self.d, "report_session", {"session_id": other["id"], "status": "missed", "miss_reason": "busy"})
        text = core.weekly_report(self.d, TODAY)["text"]
        self.assertIn("實際 2.5 小時", text)
        self.assertIn("臨時有事 1 次", text)


class StatsReportTest(unittest.TestCase):
    def test_stats_and_reports(self):
        d = setup_two_goals()
        todays = [s for s in d["sessions"] if s["date"] == TODAY.isoformat()]
        ops.apply(d, "report_session", {"session_id": todays[0]["id"], "status": "done", "note": "單字 1-200"})
        st = core.stats(d, TODAY)
        self.assertEqual(st["today"]["done"], 1)
        self.assertEqual(st["today"]["total"], len(todays))
        self.assertEqual(len(st["days"]), 7)
        self.assertEqual(st["streak"], 1)
        daily = core.daily_report(d, TODAY)
        self.assertIn("單字 1-200", daily["text"])
        self.assertIn("明天", daily["text"])
        weekly = core.weekly_report(d, TODAY)
        self.assertIn("多益考到 750", weekly["text"])
        self.assertIn("下週", weekly["text"])


class IncrementalPropertyTest(unittest.TestCase):
    """一連串隨機修改（加行程、改設定、改時數、回報）之後，排程規則仍然全部成立，也不會排超過需要的時數。"""

    def test_random_edits(self):
        rng = random.Random(1213)
        for _ in range(150):
            d = blank(weekday_hours=rng.choice([2, 3, 4]), weekend_hours=rng.choice([3, 5]),
                      max_goal_hours_per_day=rng.choice([1, 2]), session_minutes=rng.choice([60, 90]))
            ops.apply(d, "add_goal", {"title": "A 考試", "due": day(rng.randint(5, 40)),
                                      "total_hours": rng.choice([4, 10, 20])})
            ops.apply(d, "add_goal", {"title": "B 習慣", "type": "weekly", "weekly_hours": rng.choice([2, 3])})
            for _ in range(6):
                r = rng.random()
                try:
                    if r < 0.4:
                        h = rng.randint(17, 21)
                        ops.apply(d, "add_event", {"title": "事", "date": day(rng.randint(0, 20)),
                                                   "start": f"{h:02d}:00", "end": f"{h + 2:02d}:00"})
                    elif r < 0.6:
                        ops.apply(d, "update_settings", {"weekday_window": rng.choice([["18:00", "22:00"], ["19:00", "23:00"]]),
                                                         "weekday_hours": rng.choice([1, 2, 3])})
                    elif r < 0.8:
                        ops.apply(d, "update_goal", {"goal_id": "g1", "total_hours": rng.choice([2, 6, 15])})
                    else:
                        todays = [s for s in d["sessions"] if s["date"] == TODAY.isoformat() and s["status"] == "planned"]
                        if todays:
                            ops.apply(d, "report_session", {"session_id": todays[0]["id"],
                                                            "status": rng.choice(["done", "missed"])})
                except ValueError:
                    pass
            st = d["settings"]
            used, per_goal = defaultdict(int), defaultdict(int)
            for s in d["sessions"]:
                if s["status"] not in ("planned", "done", "partial"):
                    continue
                dd = date.fromisoformat(s["date"])
                lo, hi = core.window(st, dd)
                if s["status"] == "planned" and s["date"] > TODAY.isoformat():
                    self.assertTrue(lo <= core.minutes(s["start"]) and core.minutes(s["end"]) <= hi, s)
                for e in core.events_on(d["events"], dd):
                    if s["status"] == "planned":
                        self.assertFalse(overlaps(s["start"], s["end"], e["start"], e["end"]), (s, e))
                used[s["date"]] += core.minutes(s["end"]) - core.minutes(s["start"])
                per_goal[(s["date"], s["goal_id"])] += core.minutes(s["end"]) - core.minutes(s["start"])
            # 今天已經排好的不會在當天被洗掉（使用者可能正在讀），所以上限只檢查明天以後
            for iso, m in used.items():
                if iso > TODAY.isoformat():
                    self.assertLessEqual(m, core.capacity_minutes(st, date.fromisoformat(iso)), iso)
            for (iso, _), m in per_goal.items():
                if iso > TODAY.isoformat():
                    self.assertLessEqual(m, st["max_goal_hours_per_day"] * 60)
            g = d["goals"][0]
            booked = sum(core.credit(s) for s in d["sessions"] if s["goal_id"] == "g1") + sum(
                core.session_hours(s) for s in d["sessions"] if s["goal_id"] == "g1" and s["status"] == "planned"
                and s["date"] >= TODAY.isoformat())
            self.assertLessEqual(booked, g["total_hours"] + 1.0)


if __name__ == "__main__":
    unittest.main()
