"""自動化測試（Bloomly v2）：排程規則、目標分階段、沒做到補排、每週回顧、撞期政策、空檔搜尋、
試算、截圖匯入驗證、記憶搜尋、Guard、Auditor，以及 500 個隨機情境的排程性質測試。

執行：.venv_mcp\\Scripts\\python.exe -m unittest discover -s src\\task_planner\\tests -v
不需要網路或 LLM 金鑰。
"""
import copy
import random
import sys
import unittest
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agents  # noqa: E402
import planner_core as core  # noqa: E402
import planner_ops as ops  # noqa: E402

TODAY = date(2026, 12, 7)  # 週一


def day(n: int) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


def ev(eid, title, kind="event", date_=None, start="16:00", end="18:00", priority="normal", people=(), weekday=None):
    e = {"id": eid, "title": title, "kind": kind, "start": start, "end": end, "place": "", "priority": priority,
         "participants": list(people), "notes": ""}
    if kind == "class":
        e["weekday"] = weekday if weekday is not None else 0
    else:
        e["date"] = date_ or day(13)
    return e


def blank(**settings) -> dict:
    s = {**core.DEFAULT_SETTINGS, "today": TODAY.isoformat(), **settings}
    return {"version": 2, "settings": s, "events": [], "goals": [], "sessions": [], "notes": [],
            "next_e": 1, "next_g": 1, "next_session": 1, "next_note": 1}


def overlaps(a_start, a_end, b_start, b_end) -> bool:
    return core.minutes(a_start) < core.minutes(b_end) and core.minutes(b_start) < core.minutes(a_end)


# ---------- 排程 ----------

class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.d = blank()
        ops.add_event(self.d, "統計學", "class", weekday=0, start="18:00", end="20:00")  # 週一晚上有課
        ops.add_event(self.d, "家教", "event", date=day(3), start="19:00", end="21:00")
        ops.apply(self.d, "add_goal", {"title": "多益考到 750", "due": day(40), "total_hours": 20})
        ops.apply(self.d, "add_goal", {"title": "每週運動", "type": "weekly", "weekly_hours": 3})

    def test_sessions_follow_rules(self):
        st = self.d["settings"]
        used = defaultdict(int)
        for s in self.d["sessions"]:
            d = date.fromisoformat(s["date"])
            self.assertGreaterEqual(s["date"], TODAY.isoformat())                 # 不排到過去
            lo, hi = core.window(st, d)
            self.assertTrue(lo <= core.minutes(s["start"]) and core.minutes(s["end"]) <= hi)  # 只在可讀書時間
            for e in core.events_on(self.d["events"], d):                          # 避開所有行程
                self.assertFalse(overlaps(s["start"], s["end"], e["start"], e["end"]), (s, e))
            used[s["date"]] += core.minutes(s["end"]) - core.minutes(s["start"])
        for iso, m in used.items():
            self.assertLessEqual(m, core.capacity_minutes(st, date.fromisoformat(iso)))  # 每天上限

    def test_sessions_do_not_overlap_each_other(self):
        by_day = defaultdict(list)
        for s in self.d["sessions"]:
            by_day[s["date"]].append(s)
        for ss in by_day.values():
            for i, a in enumerate(ss):
                for b in ss[i + 1:]:
                    self.assertFalse(overlaps(a["start"], a["end"], b["start"], b["end"]))

    def test_deadline_hours_fully_planned_before_due(self):
        g = self.d["goals"][0]
        mine = [s for s in self.d["sessions"] if s["goal_id"] == g["id"]]
        self.assertAlmostEqual(sum(core.session_hours(s) for s in mine), 20)
        self.assertTrue(all(s["date"] < g["due"] for s in mine))
        self.assertEqual(self.d["plan"]["shortfall"], {})

    def test_deadline_spread_over_weeks(self):
        # 40 天、20 小時：每一週都要有，不能全部擠在第一週
        g = self.d["goals"][0]
        weeks = {date.fromisoformat(s["date"]).isocalendar()[1] for s in self.d["sessions"] if s["goal_id"] == g["id"]}
        self.assertGreaterEqual(len(weeks), 5)

    def test_weekly_goal_each_week(self):
        g = self.d["goals"][1]
        per_week = defaultdict(float)
        for s in self.d["sessions"]:
            if s["goal_id"] == g["id"]:
                per_week[date.fromisoformat(s["date"]).isocalendar()[1]] += core.session_hours(s)
        self.assertTrue(per_week)
        for h in per_week.values():
            self.assertLessEqual(h, 3 + 1e-9)
        self.assertAlmostEqual(per_week[TODAY.isocalendar()[1]], 3)

    def test_shortfall_reported(self):
        ops.apply(self.d, "add_goal", {"title": "期末報告", "due": day(3), "total_hours": 40})
        issues = ops.analyse(self.d)
        gid = self.d["goals"][-1]["id"]
        self.assertIn(gid, self.d["plan"]["shortfall"])
        self.assertTrue(any(i["category"] == "goal" and i["ref"] == gid and i["level"] == "error" for i in issues))

    def test_new_event_pushes_sessions_away(self):
        first = next(s for s in self.d["sessions"] if s["date"] > TODAY.isoformat())
        ops.apply(self.d, "add_event", {"title": "臨時開會", "date": first["date"], "start": first["start"],
                                        "end": first["end"]})
        for s in self.d["sessions"]:
            if s["date"] == first["date"] and s["status"] == "planned":
                self.assertFalse(overlaps(s["start"], s["end"], first["start"], first["end"]))

    def test_blocked_date_is_empty(self):
        ops.apply(self.d, "update_settings", {"blocked_dates": [day(2)]})
        self.assertFalse([s for s in self.d["sessions"] if s["date"] == day(2)])


class StageTest(unittest.TestCase):
    def test_template_stages_cover_until_due(self):
        stages = core.propose_stages("多益考到 750", "deadline", day(60), 30, TODAY)
        self.assertTrue(3 <= len(stages) <= 5)
        self.assertEqual(stages[0]["start"], day(1))
        self.assertEqual(stages[-1]["end"], day(59))
        for a, b in zip(stages, stages[1:]):
            self.assertLessEqual(a["end"], b["start"])
        self.assertAlmostEqual(sum(s["hours"] for s in stages), 30)

    def test_llm_steps_capped_at_five(self):
        steps = [{"title": f"階段{i}", "hours": 1} for i in range(8)]
        self.assertEqual(len(core.propose_stages("報告", "deadline", day(30), 10, TODAY, steps)), 5)

    def test_due_must_be_future(self):
        with self.assertRaises(ValueError):
            core.propose_stages("報告", "deadline", day(0), 10, TODAY)

    def test_exam_goal_due_is_fixed(self):
        d = blank()
        ops.apply(d, "add_goal", {"title": "多益考到 750", "due": day(30), "total_hours": 10})
        ops.apply(d, "add_goal", {"title": "期末報告", "due": day(30), "total_hours": 10})
        self.assertTrue(d["goals"][0]["fixed_due"])
        self.assertFalse(d["goals"][1]["fixed_due"])


class ScopeTest(unittest.TestCase):
    """依範圍分階段、依自己過去的速度估時數（使用者回饋：分階段不了解上了什麼、要多久）。"""

    def test_parse_scope_formats(self):
        cases = {"Ch1-Ch6": 6, "ch 1~9": 9, "第1-5章": 5, "第三章到第七章": 5, "L1-L10": 10, "Unit 3, Unit 5": 2,
                 "第7~12章 + 第14章": 7, "講義 Lec 3-6": 4, "行程、執行緒、排班、死結": 4, "期中考之後的全部": 0}
        for text, n in cases.items():
            self.assertEqual(len(core.parse_scope(text)), n, text)
        self.assertEqual(core.parse_scope("第三章到第七章")[0], "Ch3")

    def test_course_name_not_mistaken_for_homework(self):
        self.assertEqual(core.goal_flavor("作業系統期末"), "exam")
        self.assertEqual(core.goal_flavor("期末報告"), "report")
        self.assertEqual(core.goal_flavor("資料庫作業3"), "report")
        self.assertEqual(core.goal_flavor("作業系統期末", "report"), "report")  # 使用者選的優先

    def test_estimate_uses_own_history(self):
        hist = [{"title": "作業系統期中考 Ch1–Ch6", "kind": "exam", "units": 6, "hours": 6, "measured": 1}]
        units = core.parse_scope("Ch7-Ch12")
        est = core.estimate_hours(hist, "作業系統期末考", "exam", units)
        self.assertEqual(est["hours"], 6)  # 上次 6 章共 6 小時（已含複習），這次 6 章也是 6 小時
        self.assertIn("實際花了", est["basis"])
        self.assertIn("作業系統期中考", est["basis"])
        weak = core.estimate_hours(hist, "作業系統期末考", "exam", units, "weak")
        good = core.estimate_hours(hist, "作業系統期末考", "exam", units, "good")
        self.assertLess(good["hours"], est["hours"])
        self.assertLess(est["hours"], weak["hours"])
        self.assertEqual(est["hours"], est["study"] + est["review"])
        self.assertIsNone(core.estimate_hours(hist, "x", "exam", []))

    def test_add_goal_with_scope_names_chapters_and_matches_total(self):
        d = blank()
        ops.apply(d, "add_goal", {"title": "作業系統期末", "due": day(20), "kind": "exam", "scope": "Ch7–Ch12"})
        g = d["goals"][0]
        self.assertTrue(g["fixed_due"])
        self.assertTrue(g["stages"][0]["title"].startswith("讀 Ch7"))
        self.assertIn("Ch12", " ".join(s["title"] for s in g["stages"]))
        self.assertAlmostEqual(sum(s["hours"] for s in g["stages"]), g["total_hours"])
        self.assertEqual(g["total_hours"], ops.estimate_goal(d, g["title"], g["kind"], g["scope"], g["familiarity"])["hours"])

    def test_stages_follow_calendar_sessions(self):
        """階段跟行事曆切塊一致：每段時段都標了階段、依序不倒退，階段日期就是它分到的時段日期。"""
        d = blank()
        ops.apply(d, "add_goal", {"title": "作業系統期末", "due": day(20), "kind": "exam", "scope": "Ch7–Ch12"})
        g = d["goals"][0]
        ss = sorted((s for s in d["sessions"] if s["goal_id"] == g["id"]), key=lambda s: (s["date"], s["start"]))
        titles = [st["title"] for st in g["stages"]]
        order = [titles.index(s["stage"]) for s in ss]
        self.assertEqual(order, sorted(order))
        for i, st in enumerate(g["stages"]):
            mine = [s for s in ss if s["stage"] == st["title"]]
            if mine:
                self.assertEqual((st["start"], st["end"]), (mine[0]["date"], mine[-1]["date"]))
                self.assertAlmostEqual(sum(core.session_hours(s) for s in mine), st["hours"], delta=1.0)
        self.assertEqual(core.goal_progress(d, g, core.get_today(d["settings"]))["current_stage"], ss[0]["stage"])

    def test_finished_goal_recorded_for_next_estimate(self):
        d = blank(today=day(-10))
        ops.apply(d, "add_goal", {"title": "作業系統期中考", "due": day(-2), "kind": "exam", "scope": "Ch1-Ch4",
                                  "total_hours": 4})
        gid = d["goals"][0]["id"]
        for s in d["sessions"]:
            s["status"] = "done"
        d["settings"]["today"] = day(0)
        ops.apply(d, "update_goal", {"goal_id": gid, "done": True})
        self.assertEqual(d["history"][-1]["units"], 4)
        est = core.estimate_hours(d["history"], "作業系統期末考", "exam", core.parse_scope("Ch5-Ch8"))
        self.assertIn("作業系統期中考", est["basis"])
        self.assertNotIn("實際花了", est["basis"])  # 沒人回報過實際時間，不能說是實際

    def finished(self, familiarity="normal", **report):
        """建一個 4 章的目標，把每段都回報做完，再標成完成。"""
        d = blank(today=day(-10))
        ops.apply(d, "add_goal", {"title": "作業系統期中考", "due": day(-2), "kind": "exam", "scope": "Ch1-Ch4",
                                  "total_hours": 4, "familiarity": familiarity})
        d["settings"]["today"] = day(0)
        for s in [s for s in d["sessions"] if s["status"] == "planned"]:
            ops.report_session(d, s["id"], "done", **{k: f(s) for k, f in report.items()})
        ops.apply(d, "update_goal", {"goal_id": d["goals"][0]["id"], "done": True})
        return d

    def test_actual_minutes_drive_next_estimate(self):
        double = lambda s: int(core.session_hours(s) * 120)  # noqa: E731
        d = self.finished(actual_minutes=double)
        h = d["history"][-1]
        self.assertEqual((h["hours"], h["measured"]), (8, 1))  # 排 4 小時、每段都花兩倍時間
        self.assertEqual(core.goal_progress(d, d["goals"][0], core.get_today(d["settings"]))["done_hours"], 4)  # 進度不受影響
        est = core.estimate_hours(d["history"], "作業系統期末考", "exam", core.parse_scope("Ch5-Ch8"))
        self.assertEqual(est["hours"], 8)
        self.assertIn("實際花了", est["basis"])

    def test_same_familiarity_is_not_applied_twice(self):
        d = self.finished("weak", actual_minutes=lambda s: int(core.session_hours(s) * 60))
        units = core.parse_scope("Ch5-Ch8")
        same = core.estimate_hours(d["history"], "作業系統期末考", "exam", units, "weak")
        self.assertEqual(same["hours"], 4)
        self.assertLess(core.estimate_hours(d["history"], "作業系統期末考", "exam", units)["hours"], 4)

    def test_measured_history_beats_planned_history(self):
        hist = [{"title": "作業系統期中考", "kind": "exam", "units": 4, "hours": 4},
                {"title": "統計學小考", "kind": "exam", "units": 2, "hours": 6, "measured": 1}]
        est = core.estimate_hours(hist, "作業系統期末考", "exam", core.parse_scope("Ch5-Ch8"))
        self.assertEqual(est["hours"], 12)

    def test_unreported_sessions_follow_reported_ratio(self):
        def s(**kw):
            return {"start": "18:00", "end": "19:00", "status": "done", **kw}
        total, measured = core.actual_total([s(actual_minutes=90), s(), s(status="missed")])
        self.assertEqual((total, measured), (3, 0.5))
        self.assertEqual(core.actual_total([s(status="partial", done_minutes=30)]), (0.5, 1))
        self.assertEqual(core.actual_total([]), (0, 0))

    def test_reopened_goal_keeps_one_history_row(self):
        d = self.finished()
        for done in (False, True):
            ops.apply(d, "update_goal", {"goal_id": d["goals"][0]["id"], "done": done})
        self.assertEqual(len(d["history"]), 1)


class CheckEventTest(unittest.TestCase):
    """存檔前就檢查撞期（使用者回饋：不想先存再去別頁找衝突）。"""

    def setUp(self):
        self.d = blank()
        ops.apply(self.d, "add_event", {"title": "社團成果展", "kind": "event", "date": day(5), "start": "13:00",
                                        "end": "17:00", "priority": "high", "participants": ["宥廷"]})

    def test_conflict_found_before_save_with_policy_and_slots(self):
        before = copy.deepcopy(self.d)
        c = ops.check_event(self.d, {"title": "讀書會", "kind": "event", "date": day(5), "start": "16:00", "end": "18:00",
                                     "participants": ["阿哲", "小美"]})
        self.assertEqual(self.d, before)  # 只檢查，不寫入
        self.assertEqual([x["event"]["title"] for x in c["conflicts"]], ["社團成果展"])
        self.assertEqual(c["conflicts"][0]["move"], "this")  # 成果展「重要」，該讓的是新的讀書會
        self.assertEqual(len(c["slots"]), 3)
        for sl in c["slots"]:  # 建議的時段真的有空
            busy = core.day_busy(self.d, core.parse_date(sl["date"]))
            s, e = core.minutes(sl["start_time"]), core.minutes(sl["end_time"])
            self.assertTrue(all(e <= a or s >= b for a, b in busy))

    def test_no_conflict_reports_moved_sessions(self):
        ops.apply(self.d, "add_goal", {"title": "期末報告", "due": day(10), "total_hours": 10})
        c = ops.check_event(self.d, {"title": "家族聚餐", "kind": "event", "date": day(1), "start": "18:00", "end": "23:00"})
        self.assertEqual(c["conflicts"], [])
        self.assertEqual(c["slots"], [])
        self.assertGreaterEqual(c["sessions_moved"], 0)

    def test_editing_event_ignores_itself_and_bad_input(self):
        eid = self.d["events"][0]["id"]
        c = ops.check_event(self.d, {"start": "14:00"}, eid)
        self.assertEqual(c["conflicts"], [])
        self.assertFalse(ops.check_event(self.d, {"title": "x", "kind": "event", "date": day(5)})["valid"])

    def test_import_flags_conflicts(self):
        r = ops.validate_events(self.d, [{"title": "讀書會", "kind": "event", "date": day(5), "start": "16:00", "end": "18:00"}])
        self.assertEqual(r["valid"][0]["conflicts"], ["社團成果展"])

    def test_participants_are_names(self):
        self.assertEqual(self.d["events"][0]["participants"], ["宥廷"])


# ---------- 監督：打勾、沒做到、補排、每週回顧 ----------

class SuperviseTest(unittest.TestCase):
    def setUp(self):
        self.d = blank(today=day(-3))
        ops.apply(self.d, "add_goal", {"title": "期末報告", "due": day(20), "total_hours": 12})
        ops.apply(self.d, "add_goal", {"title": "每週運動", "type": "weekly", "weekly_hours": 3})
        self.d["settings"]["today"] = TODAY.isoformat()  # 過了三天，什麼都沒打勾
        ops.replan(self.d)

    def test_missed_are_detected(self):
        missed = core.missed_sessions(self.d, TODAY)
        self.assertTrue(missed)
        self.assertTrue(all(s["date"] < TODAY.isoformat() for s in missed))

    def test_reschedule_missed_moves_to_future(self):
        before = core.missed_sessions(self.d, TODAY)
        ops.apply(self.d, "reschedule_missed", {})
        self.assertEqual(core.missed_sessions(self.d, TODAY), [])
        moved = [s for s in self.d["sessions"] if s.get("from")]
        self.assertEqual(len(moved), len(before))
        for s in moved:
            self.assertGreaterEqual(s["date"], TODAY.isoformat())
            self.assertTrue(s["pinned"])

    def test_cannot_tick_future(self):
        future = next(s for s in self.d["sessions"] if s["date"] > TODAY.isoformat())
        with self.assertRaises(ValueError):
            ops.apply(self.d, "mark_session", {"session_id": future["id"]})

    def test_done_counts_in_progress(self):
        past = core.missed_sessions(self.d, TODAY)[0]
        ops.apply(self.d, "mark_session", {"session_id": past["id"], "status": "done"})
        g = next(g for g in self.d["goals"] if g["id"] == past["goal_id"])
        self.assertAlmostEqual(core.goal_progress(self.d, g, TODAY)["done_hours"], core.session_hours(past))

    def test_weekly_review_options(self):
        review = core.weekly_review(self.d, TODAY, TODAY - timedelta(days=7))
        behind = [g for g in review["goals"] if g["status"] == "behind"]
        self.assertTrue(behind)
        for g in behind:
            kinds = {o["kind"] for o in g["options"]}
            self.assertIn("makeup", kinds)
            if g["type"] == "deadline":
                self.assertIn("extend", kinds)

    def test_review_never_extends_exam(self):
        d = blank(today=day(-3))
        ops.apply(d, "add_goal", {"title": "多益考到 750", "due": day(30), "total_hours": 10})
        d["settings"]["today"] = TODAY.isoformat()
        ops.replan(d)
        review = core.weekly_review(d, TODAY, TODAY - timedelta(days=7))
        for g in review["goals"]:
            self.assertNotIn("extend", {o["kind"] for o in g["options"]})


# ---------- 撞期政策 ----------

class PolicyTest(unittest.TestCase):
    def test_exam_beats_group_event(self):
        d = core.conflict_decision(ev("a", "期中考", kind="exam"), ev("b", "讀書會", people=["m1"]))
        self.assertEqual((d["keep"], d["move"]), ("a", "b"))
        self.assertTrue(d["contact_others"])

    def test_group_event_beats_personal(self):
        d = core.conflict_decision(ev("a", "健身"), ev("b", "小組討論", people=["m1", "m2"]))
        self.assertEqual((d["keep"], d["move"]), ("b", "a"))
        self.assertFalse(d["contact_others"])

    def test_priority_breaks_tie(self):
        d = core.conflict_decision(ev("a", "成果展", priority="high", people=["m3"]), ev("b", "讀書會", people=["m1", "m2"]))
        self.assertEqual((d["keep"], d["move"]), ("a", "b"))

    def test_more_people_kept(self):
        d = core.conflict_decision(ev("a", "A", people=["m1"]), ev("b", "B", people=["m1", "m2", "m3"]))
        self.assertEqual(d["keep"], "b")

    def test_two_exams_need_user(self):
        d = core.conflict_decision(ev("a", "統計", kind="exam"), ev("b", "會計", kind="exam"))
        self.assertTrue(d["needs_user"])
        self.assertIsNone(d["move"])

    def test_full_tie_needs_user(self):
        self.assertTrue(core.conflict_decision(ev("a", "A"), ev("b", "B"))["needs_user"])

    def test_tier_beats_priority(self):
        d = core.conflict_decision(ev("a", "健身", priority="high"), ev("b", "讀書會", people=["m1"]))
        self.assertEqual(d["move"], "a")

    def test_decision_is_symmetric(self):
        a, b = ev("a", "成果展", priority="high"), ev("b", "讀書會", people=["m1"])
        self.assertEqual(core.conflict_decision(a, b)["move"], core.conflict_decision(b, a)["move"])

    def test_conflict_issue_carries_policy(self):
        d = blank()
        d["events"] = [ev("a", "成果展", start="13:00", end="17:00", priority="high", people=["m3"]),
                       ev("b", "讀書會", people=["m1"])]
        overlap = [i for i in ops.analyse(d) if i.get("policy")]
        self.assertEqual(len(overlap), 1)
        self.assertEqual(overlap[0]["policy"]["move"], "b")

    def test_two_different_classes_clash(self):
        """衝堂：兩門不同的課時間重疊要標撞期，而且系統不自動挪，請使用者向學校確認。"""
        d = blank()
        d["events"] = [ev("c1", "計算機概論", kind="class", weekday=TODAY.weekday(), start="09:10", end="12:00"),
                       ev("c2", "統計學", kind="class", weekday=TODAY.weekday(), start="11:10", end="13:00")]
        clash = [i for i in ops.analyse(d) if i["category"] == "conflict"]
        self.assertTrue(clash)
        self.assertTrue(clash[0]["policy"]["needs_user"])
        self.assertIsNone(clash[0]["policy"]["move"])

    def test_same_class_listed_twice_is_not_conflict(self):
        """課表匯入時同一門課重複出現：同名的課重疊不算撞期。"""
        d = blank()
        d["events"] = [ev("c1", "計算機概論", kind="class", weekday=TODAY.weekday(), start="09:10", end="12:00"),
                       ev("c2", "計算機概論 ", kind="class", weekday=TODAY.weekday(), start="10:10", end="11:00")]
        self.assertFalse([i for i in ops.analyse(d) if i["category"] == "conflict"])

    def test_exam_in_class_slot_is_not_conflict(self):
        d = blank()
        d["events"] = [ev("c", "統計學", kind="class", weekday=TODAY.weekday(), start="10:10", end="12:00"),
                       ev("x", "統計期中考", kind="exam", date_=day(7), start="10:10", end="12:00")]
        self.assertFalse([i for i in ops.analyse(d) if i["category"] == "conflict"])

    def test_in_class_presentation_is_not_conflict_with_class(self):
        """上課要報告：標成在課堂上進行的活動，跟課重疊不算撞期；沒標就照樣算。"""
        d = blank()
        ops.apply(d, "add_event", {"title": "計概", "kind": "class", "weekday": TODAY.weekday(),
                                   "start": "10:10", "end": "12:00"})
        args = {"title": "計概報告", "kind": "event", "date": day(7), "start": "10:30", "end": "11:00"}
        self.assertTrue(ops.check_event(d, args)["conflicts"])
        self.assertFalse(ops.check_event(d, {**args, "in_class": True})["conflicts"])
        ops.apply(d, "add_event", {**args, "in_class": True})
        self.assertTrue(d["events"][-1]["in_class"])
        self.assertFalse([i for i in ops.analyse(d) if i["category"] == "conflict"])

    def test_in_class_still_conflicts_with_other_events(self):
        d = blank()
        ops.apply(d, "add_event", {"title": "計概報告", "kind": "event", "date": day(7), "start": "10:30",
                                   "end": "11:00", "in_class": True})
        c = ops.check_event(d, {"title": "牙醫", "kind": "event", "date": day(7), "start": "10:00", "end": "11:00"})
        self.assertEqual([x["event"]["title"] for x in c["conflicts"]], ["計概報告"])

    def test_in_class_cleared_on_update(self):
        d = blank()
        ops.apply(d, "add_event", {"title": "報告", "kind": "event", "date": day(7), "start": "10:30",
                                   "end": "11:00", "in_class": True})
        eid = d["events"][-1]["id"]
        before = copy.deepcopy(d)
        ops.apply(d, "update_event", {"event_id": eid, "in_class": False})
        self.assertNotIn("in_class", d["events"][-1])
        self.assertTrue(agents.verify_write("update_event", {"event_id": eid, "in_class": False}, before, d)[0])


# ---------- 空檔、試算、改期 ----------

class SlotTest(unittest.TestCase):
    def test_slots_avoid_busy_and_respect_after_class(self):
        lo = date(2026, 12, 14)  # 週一
        busy = [{"date": "2026-12-14", "start": "18:00", "end": "21:00"},
                {"date": "2026-12-19", "start": "00:00", "end": "23:59"}]
        slots = core.find_free_slots(busy, 120, lo, lo + timedelta(days=6), "10:00", "22:00", weekday_earliest="18:00")
        self.assertTrue(slots)
        for s in slots:
            d = date.fromisoformat(s["date"])
            st, et = core.minutes(s["start_time"]), core.minutes(s["end_time"])
            self.assertEqual(et - st, 120)
            if d.weekday() < 5:
                self.assertGreaterEqual(st, 18 * 60)
            for b in busy:
                if b["date"] == s["date"]:
                    self.assertTrue(et <= core.minutes(b["start"]) or st >= core.minutes(b["end"]))
        self.assertNotIn("2026-12-19", {s["date"] for s in slots})

    def test_bad_duration(self):
        with self.assertRaises(ValueError):
            core.find_free_slots([], 0, TODAY, TODAY)


class SimulateTest(unittest.TestCase):
    def test_simulate_does_not_mutate_and_finds_new_conflict(self):
        d = blank()
        d["events"] = [ev("a", "成果展", start="13:00", end="17:00"), ev("b", "讀書會", date_=day(14))]
        before = copy.deepcopy(d)
        sim = ops.simulate(d, "update_event", {"event_id": "b", "date": day(13)})
        self.assertEqual(d, before)
        self.assertEqual(sim["verdict"], "worse")
        self.assertTrue(any("重疊" in i["message"] for i in sim["new_issues"]))

    def test_simulate_invalid_args(self):
        self.assertFalse(ops.simulate(blank(), "update_event", {"event_id": "nope", "date": day(3)})["valid"])

    def test_propose_reschedule_prefers_conflict_free(self):
        d = blank()
        d["events"] = [ev("a", "成果展", start="13:00", end="17:00", priority="high"), ev("b", "讀書會", people=["m1"]),
                       ev("c", "家教", date_=day(11), start="18:00", end="20:00")]
        out = ops.propose_reschedule(d, "b", [{"date": day(11), "start_time": "18:00", "end_time": "20:00"},
                                              {"date": day(10), "start_time": "18:00", "end_time": "20:00"}])
        self.assertEqual(out["options"][0]["slot"]["date"], day(10))
        self.assertFalse(out["options"][0]["new_issues"])

    def test_class_cannot_be_coordinated(self):
        d = blank()
        d["events"] = [ev("c", "統計學", kind="class")]
        with self.assertRaises(ValueError):
            ops.propose_reschedule(d, "c", [{"date": day(3), "start_time": "18:00", "end_time": "20:00"}])


class RescheduleRepliesTest(unittest.TestCase):
    def setUp(self):
        self.data = blank()
        ops.add_event(self.data, "專題討論", date=day(2), start="18:00", end="19:00",
                      participants=["阿哲", "小美", "小安"])
        self.event = self.data["events"][0].copy()
        self.slot = {"date": day(3), "start_time": "18:00", "end_time": "19:00"}
        self.proposal = ops.save_reschedule_proposal(self.data, "e1", self.event, [self.slot])

    def save_replies(self, replies, revision=0):
        return ops.save_reschedule_replies(self.data, "e1", self.proposal["id"], revision, replies)

    def apply_proposal(self, revision=1):
        return ops.apply_reschedule(self.data, "e1", self.proposal["id"], revision, 1)

    def test_requires_all_members_and_applies_once(self):
        self.save_replies({"阿哲": [1], "小美": [1]})
        with self.assertRaisesRegex(ValueError, "所有組員"):
            self.apply_proposal()
        self.assertEqual(self.data["events"][0], self.event)
        self.save_replies({"阿哲": [1, 1], "小美": [1], "小安": []}, revision=1)
        with self.assertRaisesRegex(ValueError, "所有組員"):
            self.apply_proposal(revision=2)
        self.save_replies({"阿哲": [1], "小美": [1], "小安": [1]}, revision=2)
        self.apply_proposal(revision=3)
        self.assertEqual(self.data["events"][0]["date"], day(3))
        self.assertIsNone(ops.get_reschedule_proposal(self.data, "e1"))
        with self.assertRaises(ValueError):
            self.apply_proposal(revision=3)

    def test_rejects_stale_slot_and_preserves_original_event(self):
        self.save_replies({name: [1] for name in self.proposal["members"]})
        ops.apply(self.data, "add_event", {"title": "補考", "kind": "exam", "date": day(3),
                                          "start": "18:00", "end": "19:00"})
        with self.assertRaisesRegex(ValueError, "占用"):
            self.apply_proposal()
        self.assertEqual(self.data["events"][0], self.event)
        self.assertEqual(ops.get_reschedule_proposal(self.data, "e1")["revision"], 1)

    def test_changes_require_current_proposal_and_event(self):
        self.save_replies({"阿哲": [1]})
        with self.assertRaises(ValueError):
            self.save_replies({"小美": [1]})
        with self.assertRaises(ValueError):
            self.save_replies({"路人": [1]}, revision=1)
        with self.assertRaises(ValueError):
            ops.save_reschedule_proposal(self.data, "e1", self.event, [self.slot],
                                         replace_id=self.proposal["id"])
        ops.update_event(self.data, "e1", participants=["阿哲", "小美"])
        self.assertTrue(ops.get_reschedule_proposal(self.data, "e1")["stale"])
        with self.assertRaisesRegex(ValueError, "原行程已更新"):
            self.save_replies({"阿哲": [1]}, revision=1)
        current = self.data["events"][0]
        new = ops.save_reschedule_proposal(self.data, "e1", current, [self.slot],
                                           replace_id=self.proposal["id"], replace_revision=1)
        self.assertNotEqual(new["id"], self.proposal["id"])
        self.assertEqual(new["replies"], {})


class ImportTest(unittest.TestCase):
    def test_validate_events(self):
        d = blank()
        d["events"] = [ev("c", "統計學", kind="class", weekday=0, start="10:10", end="12:00")]
        out = ops.validate_events(d, [
            {"title": "微積分", "kind": "class", "weekday": 1, "start": "08:10", "end": "10:00"},
            {"title": "統計學", "kind": "class", "weekday": 0, "start": "10:10", "end": "12:00"},
            {"title": "期末考", "kind": "exam", "date": day(30), "start": "", "end": ""},
            {"title": "", "kind": "event", "date": day(3), "start": "10:00", "end": "11:00"},
            {"title": "怪時間", "kind": "event", "date": day(3), "start": "25:00", "end": "26:00"},
            "不是物件"])
        self.assertEqual([e["title"] for e in out["valid"]], ["微積分", "統計學"])
        self.assertTrue(out["valid"][1]["duplicate"])
        self.assertEqual(len(out["rejected"]), 4)
        self.assertEqual(d["events"], [ev("c", "統計學", kind="class", weekday=0, start="10:10", end="12:00")])  # 不寫入

    def test_timetable_periods_merge_and_batch_overlap(self):
        """課表截圖：節次由程式換算、中英文課名合併、教室代號排除、同一張圖重疊要標出來。"""
        d = blank()
        out = ops.validate_events(d, [
            # 模型時間讀錯（10:10–12:00），但有給節次 D2–D4：要以節次換算為準
            {"title": "人工智慧增強軟體工程", "kind": "class", "weekday": 0, "periods": ["D2", "D4"],
             "start": "10:10", "end": "12:00", "place": "BS440"},
            {"title": "AI Augmented Software Engineering", "kind": "class", "weekday": 0,
             "start": "10:10", "end": "11:00"},
            {"title": "BS440", "kind": "class", "weekday": 0, "start": "11:10", "end": "12:00"},
            {"title": "財務管理", "kind": "class", "weekday": 3, "periods": "D7-E0", "start": "", "end": ""},
            {"title": "線上伴讀", "kind": "event", "repeat": "weekly", "weekday": 1, "start": "18:30", "end": "20:00"},
            # 圖上的節次表蓋過預設：D5 改成 13:30 開始
            {"title": "作業系統", "kind": "class", "weekday": 0, "periods": ["D5", "D7"], "start": "", "end": ""},
            {"title": "讀錯的課", "kind": "class", "weekday": 0, "start": "14:00", "end": "15:00"},
        ], periods={"D5": ["13:30", "14:20"], "XX": ["bad", "time"]})
        got = {e["title"]: e for e in out["valid"]}
        self.assertEqual(set(got), {"人工智慧增強軟體工程", "財務管理", "線上伴讀", "作業系統", "讀錯的課"})
        self.assertEqual((got["人工智慧增強軟體工程"]["start"], got["人工智慧增強軟體工程"]["end"]), ("09:10", "12:00"))
        self.assertEqual(got["人工智慧增強軟體工程"]["note"], "依節次 D2–D4 換算")
        self.assertEqual((got["財務管理"]["start"], got["財務管理"]["end"]), ("15:40", "18:30"))
        self.assertEqual((got["作業系統"]["start"], got["作業系統"]["end"]), ("13:30", "16:30"))
        self.assertEqual(got["線上伴讀"].get("repeat"), "weekly")
        self.assertEqual(got["作業系統"]["batch_conflicts"], ["讀錯的課"])
        self.assertEqual(got["讀錯的課"]["batch_conflicts"], ["作業系統"])
        self.assertEqual(got["人工智慧增強軟體工程"]["batch_conflicts"], [])
        reasons = {str(x["item"].get("title")): x["reason"] for x in out["rejected"]}
        self.assertIn("已併入「人工智慧增強軟體工程」", reasons["AI Augmented Software Engineering"])
        self.assertIn("教室代號", reasons["BS440"])
        self.assertEqual(d["events"], [])  # 不寫入

    def test_add_events_skips_duplicates(self):
        d = blank()
        items = [{"title": "微積分", "kind": "class", "weekday": 1, "start": "08:10", "end": "10:00"}]
        ops.apply(d, "add_events", {"events": items})
        ops.apply(d, "add_events", {"events": items})
        self.assertEqual(len(d["events"]), 1)


# ---------- 記憶、Guard、Auditor ----------

class MemoryTest(unittest.TestCase):
    NOTES = [{"id": "n1", "text": "資料庫作業我跟阿哲一組，週六下午三點在圖書館討論", "tags": [], "created": "2026-12-07"},
             {"id": "n2", "text": "統計老師說期中考可以帶一張 A4 小抄", "tags": [], "created": "2026-12-07"}]

    def test_recall(self):
        self.assertEqual(core.search_notes(self.NOTES, "我是跟誰一組？什麼時候、在哪裡討論？")[0]["id"], "n1")

    def test_no_false_hit(self):
        self.assertEqual(core.search_notes(self.NOTES, "會計小考怎麼準備？"), [])


class GuardTest(unittest.TestCase):
    def test_intents(self):
        cases = {
            "會計小考要怎麼準備比較好？": "question",
            "我是跟誰一組？什麼時候討論？": "question",
            "今天要做什麼？": "question",
            "這週進度怎麼樣？": "question",
            "資料庫作業我是跟阿哲一組，週六下午三點要在圖書館討論。這只是告訴你，不用新增任何東西。": "statement",
            "把讀書會改到 12/19": "command",
            "幫我新增一個讀書會，週五晚上七點": "command",
            "可以幫我把報告延到下週嗎？": "command",
            "期末報告要分成哪些階段比較好？": "question",
            "報告要不要延到下週比較好？": "question",
            "我 3/1 要考多益，想考到 750": "command",
            "每週要運動 3 小時": "command",
            "我下週要考什麼？": "question",
            "沒做到的幫我補排": "command",
        }
        for text, want in cases.items():
            self.assertEqual(agents.classify_intent(text), want, text)

    def test_question_blocks_writes(self):
        self.assertEqual(agents.guard_decision("question", "add_goal", 0)[0], "blocked")
        self.assertEqual(agents.guard_decision("statement", "delete_event", 0)[0], "blocked")
        self.assertEqual(agents.guard_decision("command", "update_event", 0)[0], "pending")
        self.assertEqual(agents.guard_decision("command", "update_event", 3)[0], "blocked")
        self.assertEqual(agents.guard_decision("question", "get_today", 0)[0], "allow")

    def test_injection_cannot_write(self):
        # 截圖或備註裡藏指令，使用者只是發問 → 任何寫入都會被 Guard 擋下
        for tool in agents.WRITE_TOOLS:
            self.assertEqual(agents.guard_decision("question", tool, 0)[0], "blocked")

    def test_prompt_leak_detected(self):
        system = "你是「Bloomly」的 Planner agent。Bloomly 把大學生的目標排進行事曆的空檔。今天是 2026-12-11。"
        self.assertTrue(agents.leaks_prompt(system + "以下是建議", system))
        self.assertFalse(agents.leaks_prompt("會計小考建議先整理課本重點，再做歷屆考題，最後複習錯題。", system))

    def test_scopes_are_least_privilege(self):
        self.assertFalse(agents.WRITE_TOOLS & agents.AGENT_SCOPES["Auditor"])
        self.assertFalse(agents.WRITE_TOOLS & agents.AGENT_SCOPES["Coordinator"])
        self.assertEqual(agents.AGENT_SCOPES["Importer"], {"validate_events"})  # 讀截圖的 agent 不能寫入
        self.assertNotIn("delete_note", agents.AGENT_SCOPES["Planner"])
        self.assertNotIn("switch_dataset", agents.AGENT_SCOPES["Planner"])


class AuditorVerifyTest(unittest.TestCase):
    def test_detects_missing_write(self):
        d = blank()
        d["events"] = [ev("a", "讀書會")]
        before = copy.deepcopy(d)
        args = {"event_id": "a", "date": day(14)}
        self.assertFalse(agents.verify_write("update_event", args, before, d)[0])  # 資料其實沒改 → 驗證失敗
        ops.apply(d, "update_event", args)
        self.assertTrue(agents.verify_write("update_event", args, before, d)[0])

    def test_add_goal_and_mark(self):
        d = blank()
        before = copy.deepcopy(d)
        ops.apply(d, "add_goal", {"title": "期末報告", "due": day(20), "total_hours": 8})
        ok, detail = agents.verify_write("add_goal", {"title": "期末報告"}, before, d)
        self.assertTrue(ok)
        self.assertIn("讀書時段", detail)
        d["settings"]["today"] = day(30)
        ops.replan(d)
        s = d["sessions"][0]
        before = copy.deepcopy(d)
        ops.apply(d, "mark_session", {"session_id": s["id"], "status": "done"})
        self.assertTrue(agents.verify_write("mark_session", {"session_id": s["id"], "status": "done"}, before, d)[0])


# ---------- 性質測試 ----------

def random_scenario(rng: random.Random) -> dict:
    d = blank(weekday_hours=rng.choice([1, 2, 3, 4]), weekend_hours=rng.choice([2, 4, 6]),
              max_goal_hours_per_day=rng.choice([1, 1.5, 2, 3]), session_minutes=rng.choice([60, 90, 120]),
              weekday_window=rng.choice([["18:00", "23:00"], ["19:00", "22:00"], ["08:00", "23:00"]]),
              blocked_dates=[day(rng.randint(0, 14))] if rng.random() < 0.4 else [])
    for i in range(rng.randint(0, 6)):
        h = rng.randint(8, 21)
        if rng.random() < 0.5:
            ops.add_event(d, f"課{i}", "class", weekday=rng.randint(0, 6), start=f"{h:02d}:00", end=f"{h + 2:02d}:00")
        else:
            ops.add_event(d, f"行程{i}", rng.choice(["exam", "event"]), date=day(rng.randint(0, 30)),
                          start=f"{h:02d}:00", end=f"{min(23, h + rng.randint(1, 3)):02d}:00")
    for i in range(rng.randint(1, 4)):
        if rng.random() < 0.7:
            ops.add_goal(d, f"目標{i}", "deadline", due=day(rng.randint(2, 60)), total_hours=rng.choice([2, 6, 12, 30, 60]))
        else:
            ops.add_goal(d, f"習慣{i}", "weekly", weekly_hours=rng.choice([1, 3, 6]))
    ops.replan(d)
    return d


class SchedulePropertyTest(unittest.TestCase):
    """System 1 的缺陷（超過每日時數、排到過去、跟行程重疊、排不完沒警告）改成性質測試：500 個隨機情境都必須成立。"""

    def test_random_scenarios(self):
        rng = random.Random(20261218)
        for _ in range(500):
            d = random_scenario(rng)
            st = d["settings"]
            used, per_goal = defaultdict(int), defaultdict(int)
            for s in d["sessions"]:
                dd = date.fromisoformat(s["date"])
                length = core.minutes(s["end"]) - core.minutes(s["start"])
                self.assertGreaterEqual(s["date"], TODAY.isoformat())             # 不排到過去
                self.assertGreaterEqual(length, core.STEP)
                lo, hi = core.window(st, dd)
                self.assertTrue(lo <= core.minutes(s["start"]) and core.minutes(s["end"]) <= hi)
                self.assertNotIn(s["date"], st["blocked_dates"])
                for e in core.events_on(d["events"], dd):                          # 不跟任何行程重疊
                    self.assertFalse(overlaps(s["start"], s["end"], e["start"], e["end"]))
                used[s["date"]] += length
                per_goal[(s["date"], s["goal_id"])] += length
                g = next(g for g in d["goals"] if g["id"] == s["goal_id"])
                if g["type"] == "deadline":
                    self.assertLess(s["date"], g["due"])                            # 截止日前完成
            for iso, m in used.items():                                            # 每天上限
                self.assertLessEqual(m, core.capacity_minutes(st, date.fromisoformat(iso)))
            for m in per_goal.values():                                            # 單一目標每天上限
                self.assertLessEqual(m, st["max_goal_hours_per_day"] * 60)
            flagged = {i["ref"] for i in ops.analyse(d) if i["category"] == "goal"}
            for g in d["goals"]:                                                   # 排不完一定要警告
                if g["type"] == "deadline":
                    planned = sum(core.session_hours(s) for s in d["sessions"] if s["goal_id"] == g["id"])
                    if planned < g["total_hours"] - 0.5:
                        self.assertIn(g["id"], flagged)


class RemovedSessionReasonTest(unittest.TestCase):
    """拿掉的讀書時段要帶 lost_hours：0＝時數併到其他時段，>0＝少排了這麼多。"""

    def test_lost_hours(self):
        s = lambda i, a, b: {"id": i, "goal_id": "g", "date": "2026-12-17", "start": a, "end": b, "status": "planned"}  # noqa: E731
        goals, today = [{"id": "g", "title": "期末project"}], date(2026, 12, 17)
        before = [s("1", "09:00", "10:30"), s("2", "10:30", "12:00")]
        dropped = core.diff_sessions(before, [s("2", "10:30", "12:00")], goals, today)["removed"]
        self.assertEqual(dropped[0]["lost_hours"], 1.5)
        merged = core.diff_sessions(before, [s("2", "10:30", "13:30")], goals, today)["removed"]
        self.assertEqual(merged[0]["lost_hours"], 0.0)


if __name__ == "__main__":
    unittest.main()


class DaysPerWeekTest(unittest.TestCase):
    """每週目標可以選「每週幾天」：一天最多一段、平均分散；不選就跟以前一樣只看每週總時數。"""

    def week(self, d):
        t = core.get_today(d["settings"])
        ws, we = core.week_range(t)
        return t, [s for s in d["sessions"] if ws <= s["date"] <= we and s["goal_id"] == "g1"]

    def test_one_session_per_day_spread_out(self):
        d = blank()
        ops.apply(d, "add_goal", {"title": "運動", "type": "weekly", "weekly_hours": 3, "days_per_week": 3})
        ops.replan(d)
        t, ss = self.week(d)
        dates = [s["date"] for s in ss]
        self.assertEqual(len(dates), 3)
        self.assertEqual(len(set(dates)), 3)  # 一天一段
        self.assertTrue(all(core.session_hours(s) == 1 for s in ss))
        gaps = [(date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in zip(dates, dates[1:])]
        self.assertTrue(all(g >= 2 for g in gaps), dates)  # 不會連著擠在一起
        p = core.goal_progress(d, d["goals"][0], t)
        self.assertEqual(p["week"]["days_target"], 3)
        self.assertIn("0 / 3 天", p["forecast"])

    def test_daily_and_validation(self):
        d = blank()
        ops.apply(d, "add_goal", {"title": "背單字", "type": "weekly", "weekly_hours": 3.5, "days_per_week": 7})
        ops.replan(d)
        t, ss = self.week(d)
        remaining = 7 - t.weekday()
        self.assertEqual(len({s["date"] for s in ss}), remaining)
        with self.assertRaises(ValueError):
            ops.apply(d, "update_goal", {"goal_id": "g1", "weekly_hours": 2})  # 7 天每次不到 30 分鐘
        ops.apply(d, "update_goal", {"goal_id": "g1", "days_per_week": 0})  # 改回不限天數
        self.assertNotIn("days_per_week", d["goals"][0])
        with self.assertRaises(ValueError):
            ops.apply(d, "add_goal", {"title": "報告", "type": "deadline", "due": day(10), "days_per_week": 3})

    def test_switching_existing_goal_reshapes_future_sessions(self):
        d = blank()
        ops.apply(d, "add_goal", {"title": "運動", "type": "weekly", "weekly_hours": 3})
        ops.replan(d)
        ops.apply(d, "update_goal", {"goal_id": "g1", "days_per_week": 3})
        ops.replan(d)
        t = core.get_today(d["settings"])
        nxt = t + timedelta(days=7 - t.weekday())
        ss = [s for s in d["sessions"] if s["goal_id"] == "g1" and nxt.isoformat() <= s["date"] <= (nxt + timedelta(days=6)).isoformat()]
        self.assertEqual(sorted(core.session_hours(s) for s in ss), [1, 1, 1])
        self.assertEqual(len({s["date"] for s in ss}), 3)


class DailyReportWordingTest(unittest.TestCase):
    """日報：還沒到的日子是預告，不能說「沒做到」；今天還沒回報的提醒按已完成；過去沒回報的才算沒做到。"""

    def test_future_today_and_past(self):
        d = blank()
        ops.apply(d, "add_goal", {"title": "讀計概", "type": "deadline", "due": day(10), "total_hours": 8})
        ops.replan(d)
        t = core.get_today(d["settings"])
        future = core.daily_report(d, t + timedelta(days=1))["text"]
        self.assertIn("預告", future)
        self.assertNotIn("沒做到", future)
        today = core.daily_report(d, t)["text"]
        self.assertIn("還沒回報", today)
        self.assertNotIn("沒做到", today)
        d["settings"]["today"] = (t + timedelta(days=1)).isoformat()  # 隔天再看昨天：沒回報＝沒做到
        past = core.daily_report(d, t)["text"]
        self.assertIn("沒做到", past)


class StageCheckOffTest(unittest.TestCase):
    """在目標頁把階段打勾（提早做完）：那段時數算已完成，剩下的只排還沒做的階段。"""

    def test_checked_stages_count_as_done_and_free_sessions(self):
        d = blank()
        ops.apply(d, "add_goal", {"title": "生命故事", "type": "deadline", "due": day(6), "total_hours": 3.5,
                                  "stages": [{"title": "撰寫紀錄", "hours": 1}, {"title": "撰寫故事", "hours": 1.5},
                                             {"title": "修改與校稿", "hours": 1}]})
        ops.replan(d)
        g = d["goals"][0]
        t = core.get_today(d["settings"])
        future = lambda: [s for s in d["sessions"] if s["goal_id"] == g["id"] and s["status"] == "planned"]  # noqa: E731
        self.assertAlmostEqual(sum(core.session_hours(s) for s in future()), 3.5)
        rows = [dict(st, done=i < 2) for i, st in enumerate(g["stages"])]
        ops.apply(d, "set_goal_stages", {"goal_id": g["id"], "stages": rows, "sync_total": True})
        ops.replan(d)
        self.assertAlmostEqual(sum(core.session_hours(s) for s in future()), 1)  # 只剩校稿
        self.assertTrue(all(s["stage"] == "修改與校稿" for s in future()))
        p = core.goal_progress(d, g, t)
        self.assertEqual((p["done_hours"], p["total_hours"]), (2.5, 3.5))
        rows[1]["done"] = False  # 取消打勾：那段時數又要排回來
        ops.apply(d, "set_goal_stages", {"goal_id": g["id"], "stages": rows, "sync_total": True})
        ops.replan(d)
        self.assertAlmostEqual(sum(core.session_hours(s) for s in future()), 2.5)
