"""補排預覽與確認：取消不改資料、部分進度保留、自選時段驗證、過期預覽和重複送出。"""
import copy
import unittest

from test_planner import TODAY, blank, day
import agents
import planner_core as core
import planner_ops as ops


def fixture():
    data = blank()
    ops.apply(data, "add_goal", {"title": "機測準備", "due": day(20), "total_hours": 12})
    data["sessions"].append({"id": "past", "goal_id": "g1", "date": day(-2), "start": "19:30",
                             "end": "21:00", "stage": "整理重點", "status": "planned", "pinned": True})
    return data


def slots(preview):
    return [{"source_id": p["source_id"], "date": p["to"]["date"], "start": p["to"]["start"]}
            for p in preview["placements"]]


class MakeupTest(unittest.TestCase):
    def test_progress_and_remaining_estimate_are_independent(self):
        for estimate in (15, 105):
            with self.subTest(estimate=estimate):
                data = fixture()
                data["goals"][0]["total_hours"] = 1.5
                data["sessions"] = [data["sessions"][-1]]
                args = {"session_id": "past", "status": "partial", "progress_percent": 50,
                        "remaining_minutes": estimate}
                before = copy.deepcopy(data)
                preview = ops.preview_makeup(data, "report_session", args)
                self.assertEqual(data, before)
                self.assertEqual(preview["placements"][0]["minutes"], estimate)
                ops.confirm_makeup(data, "report_session", args, preview["revision"], slots(preview))
                source = ops.find_session(data, "past")
                self.assertEqual(source["progress_percent"], 50)
                self.assertEqual(core.credit(source), .75)
                core.plan_sessions(data)
                planned = [s for s in data["sessions"] if s["status"] == "planned"]
                self.assertEqual(sum(core.session_hours(s) * 60 for s in planned), estimate)
                self.assertTrue(agents.verify_write("report_session", args, before, data)[0])

    def test_revised_estimate_keeps_study_time_for_other_work(self):
        data = fixture()
        data["goals"][0]["total_hours"] = 3
        source = data["sessions"][-1]
        source["date"] = day(0)
        other = {**source, "id": "other", "date": day(1), "pinned": False}
        data["sessions"] = [source, other]
        args = {"session_id": "past", "status": "partial", "progress_percent": 50, "remaining_minutes": 30}
        preview = ops.preview_makeup(data, "report_session", args)
        other_after = next(s for s in preview["sessions"] if s["id"] == "other")
        self.assertEqual((other_after["start"], other_after["end"]), (other["start"], other["end"]))

    def test_partial_preview_does_not_write_and_confirm_preserves_progress(self):
        data = fixture()
        before = copy.deepcopy(data)
        args = {"session_id": "past", "status": "partial", "minutes": 45, "note": "剩下第三章"}
        preview = ops.preview_makeup(data, "report_session", args)
        self.assertEqual(data, before)
        self.assertEqual(preview["placements"][0]["minutes"], 45)
        result = ops.confirm_makeup(data, "report_session", args, preview["revision"], slots(preview))
        source = ops.find_session(data, "past")
        self.assertEqual(source["status"], "partial")
        self.assertEqual(source["done_minutes"], 45)
        self.assertEqual(source["note"], "剩下第三章")
        destination = ops.find_session(data, result["placements"][0]["to"]["id"])
        self.assertEqual(core.minutes(destination["end"]) - core.minutes(destination["start"]), 45)
        self.assertTrue(destination["pinned"])
        self.assertEqual(destination["stage"], "整理重點")
        self.assertTrue(agents.verify_write("confirm_makeup", {"action": "report_session", "args": args,
                        "slots": slots(preview)}, before, data)[0])
        # 待補的時數已包含在目標剩餘工時，不能再整段加一次。
        planned = sum(core.session_hours(s) for s in data["sessions"] if s["date"] >= day(0) and s["status"] == "planned")
        self.assertLessEqual(planned, 12)

    def test_missed_confirmation_keeps_exact_custom_date_and_time(self):
        data = fixture()
        args = {"session_id": "past"}
        custom = [{"source_id": "past", "date": day(12), "start": "18:00"}]
        preview = ops.preview_makeup(data, "reschedule_missed", args, custom)
        result = ops.confirm_makeup(data, "reschedule_missed", args, preview["revision"], custom)
        target = ops.find_session(data, result["placements"][0]["to"]["id"])
        self.assertEqual((target["date"], target["start"], target["end"]), (day(12), "18:00", "19:30"))
        self.assertEqual(ops.find_session(data, "past")["status"], "moved")

    def test_conflict_or_invalid_custom_slot_is_atomic(self):
        for slot, settings in [
            ({"date": day(-1), "start": "18:00"}, {}),
            ({"date": day(20), "start": "18:00"}, {}),
            ({"date": day(2), "start": "03:00"}, {}),
            ({"date": day(2), "start": "18:00"}, {"blocked_dates": [day(2)]}),
            ({"date": day(2), "start": "18:00"}, {"weekday_hours": 0}),
        ]:
            with self.subTest(slot=slot, settings=settings):
                data = fixture()
                data["settings"].update(settings)
                before = copy.deepcopy(data)
                with self.assertRaises(ValueError):
                    ops.preview_makeup(data, "reschedule_missed", {"session_id": "past"}, [{"source_id": "past", **slot}])
                self.assertEqual(data, before)
        data = fixture()
        ops.add_event(data, "課程", date=day(2), start="18:00", end="20:00")
        before = copy.deepcopy(data)
        with self.assertRaisesRegex(ValueError, "重疊"):
            ops.preview_makeup(data, "reschedule_missed", {"session_id": "past"},
                               [{"source_id": "past", "date": day(2), "start": "18:00"}])
        self.assertEqual(data, before)

    def test_changed_calendar_requires_new_preview(self):
        data = fixture()
        args = {"session_id": "past"}
        preview = ops.preview_makeup(data, "reschedule_missed", args)
        ops.add_event(data, "新行程", date=day(5), start="09:00", end="10:00")
        before = copy.deepcopy(data)
        with self.assertRaisesRegex(ValueError, "重新預覽"):
            ops.confirm_makeup(data, "reschedule_missed", args, preview["revision"], slots(preview))
        self.assertEqual(data, before)

    def test_duplicate_confirm_or_report_cannot_create_more_sessions(self):
        data = fixture()
        args = {"session_id": "past", "status": "partial", "minutes": 45}
        preview = ops.preview_makeup(data, "report_session", args)
        ops.confirm_makeup(data, "report_session", args, preview["revision"], slots(preview))
        before = copy.deepcopy(data)
        with self.assertRaises(ValueError):
            ops.confirm_makeup(data, "report_session", args, preview["revision"], slots(preview))
        with self.assertRaises(ValueError):
            ops.preview_makeup(data, "report_session", args)
        self.assertEqual(data, before)

    def test_empty_custom_slots_cannot_skip_required_makeup(self):
        data = fixture()
        with self.assertRaisesRegex(ValueError, "不完整"):
            ops.preview_makeup(data, "reschedule_missed", {"session_id": "past"}, [])

    def test_finished_stage_only_records_progress_without_makeup(self):
        data = fixture()
        ops.apply(data, "set_goal_stages", {"goal_id": data["goals"][0]["id"], "stages": [
            {"title": "準備", "hours": 2}, {"title": "練習", "hours": 2},
        ]})
        source = ops.find_session(data, "past")
        source["stage"] = data["goals"][0]["stages"][0]["title"]
        args = {"session_id": "past", "status": "partial", "minutes": 45, "stage_done": True}
        preview = ops.preview_makeup(data, "report_session", args)
        self.assertEqual(preview["placements"], [])
        ops.confirm_makeup(data, "report_session", args, preview["revision"], [])
        self.assertEqual(ops.find_session(data, "past")["done_minutes"], 45)
        self.assertTrue(data["goals"][0]["stages"][0]["done"])

    def test_batch_failure_does_not_partially_move_sessions(self):
        data = fixture()
        second = {**data["sessions"][-1], "id": "past2"}
        data["sessions"].append(second)
        before = copy.deepcopy(data)
        custom = [{"source_id": "past", "date": day(2), "start": "18:00"},
                  {"source_id": "past2", "date": day(2), "start": "18:00"}]
        with self.assertRaises(ValueError):
            ops.confirm_makeup(data, "reschedule_missed", {}, ops.makeup_revision(data), custom)
        self.assertEqual(data, before)


class CalendarAfterMakeupTest(unittest.TestCase):
    def fixture(self):
        data = blank()
        ops.add_goal(data, "多益", due=day(20), total_hours=1.5)
        data["sessions"] = [{"id": "s1", "goal_id": "g1", "date": day(0), "start": "18:00", "end": "19:30",
                             "stage": "單字與文法", "status": "planned", "pinned": True}]
        data["next_session"] = 2
        return data

    def test_missed_session_exists_only_on_new_calendar_date_after_confirmation(self):
        data = self.fixture()
        args = {"session_id": "s1", "status": "missed", "note": "沒空"}
        custom = [{"source_id": "s1", "date": day(3), "start": "18:00"}]
        preview = ops.preview_makeup(data, "report_session", args, custom)
        self.assertEqual(len(core.calendar_sessions(data, TODAY)), 1)  # 尚未確認，原時段還在。
        ops.confirm_makeup(data, "report_session", args, preview["revision"], custom)
        self.assertEqual(core.calendar_sessions(data, TODAY), [])
        self.assertEqual(core.today_view(data, TODAY)["sessions"], [])
        self.assertEqual(core.stats(data, TODAY)["today"]["total"], 0)
        target = core.calendar_sessions(data, core.parse_date(day(3)))
        self.assertEqual(len(target), 1)
        self.assertEqual((target[0]["start"], target[0]["end"]), ("18:00", "19:30"))
        self.assertEqual(ops.find_session(data, "s1")["status"], "missed")
        self.assertIn("✕", core.daily_report(data, TODAY)["text"])  # 回顧保留回報，而非占著行事曆。

    def test_existing_missed_records_are_hidden_without_changing_data(self):
        data = self.fixture()
        data["sessions"][0]["status"] = "missed"
        before = copy.deepcopy(data)
        self.assertEqual(core.calendar_sessions(data, TODAY), [])
        self.assertEqual(core.today_view(data, TODAY)["sessions"], [])
        self.assertEqual(core.stats(data, TODAY)["week"]["missed"], 1)
        self.assertEqual(data, before)

    def test_partial_keeps_only_completed_minutes_on_original_date(self):
        data = self.fixture()
        args = {"session_id": "s1", "status": "partial", "minutes": 45}
        custom = [{"source_id": "s1", "date": day(3), "start": "18:00"}]
        preview = ops.preview_makeup(data, "report_session", args, custom)
        ops.confirm_makeup(data, "report_session", args, preview["revision"], custom)
        original = core.calendar_sessions(data, TODAY)
        target = core.calendar_sessions(data, core.parse_date(day(3)))
        self.assertEqual((original[0]["start"], original[0]["end"]), ("18:00", "18:45"))
        self.assertEqual((target[0]["start"], target[0]["end"]), ("18:00", "18:45"))
        self.assertEqual(ops.find_session(data, "s1")["end"], "19:30")  # 不破壞原始回報時段。
        self.assertEqual(core.today_view(data, TODAY)["sessions"][0]["hours"], .75)
        self.assertEqual(sum(core.credit(s) for s in data["sessions"]), .75)


class RepeatedGoalTest(unittest.TestCase):
    def fixture(self):
        data = blank()
        ops.add_goal(data, "機測準備", due=day(14), total_hours=2)
        data["settings"]["weekday_window"] = ["09:00", "23:00"]
        data["settings"]["max_goal_hours_per_day"] = 3
        data["sessions"] = [
            {"id": "s1", "goal_id": "g1", "date": day(0), "start": "10:00", "end": "11:00", "stage": "題型練習", "status": "planned", "pinned": True},
            {"id": "s2", "goal_id": "g1", "date": day(0), "start": "12:00", "end": "13:00", "stage": "整理重點", "status": "planned", "pinned": True},
        ]
        data["next_session"] = 3
        return data

    def test_same_goal_same_day_counts_even_with_different_stages(self):
        data = self.fixture()
        groups = core.repeated_sessions(data, TODAY)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["count"], 2)
        self.assertEqual(groups[0]["session_ids"], ["s2"])

    def test_other_goals_or_other_dates_do_not_count_as_repeated(self):
        data = self.fixture()
        data["sessions"][1]["date"] = day(1)
        self.assertEqual(core.repeated_sessions(data, TODAY), [])
        data["sessions"][1]["date"] = day(0)
        ops.add_goal(data, "英文簡報", due=day(14), total_hours=1)
        data["sessions"][1]["goal_id"] = "g2"
        self.assertEqual(core.repeated_sessions(data, TODAY), [])

    def test_preview_then_confirm_moves_extra_to_another_day_without_extra_hours(self):
        data = self.fixture()
        before = copy.deepcopy(data)
        args = {"session_ids": ["s2"]}
        preview = ops.preview_makeup(data, "move_sessions", args)
        self.assertEqual(data, before)
        self.assertGreater(preview["placements"][0]["to"]["date"], day(0))
        result = ops.confirm_makeup(data, "move_sessions", args, preview["revision"], slots(preview))
        self.assertEqual(ops.find_session(data, "s1")["date"], day(0))
        self.assertEqual(ops.find_session(data, "s2")["status"], "moved")
        target = ops.find_session(data, result["placements"][0]["to"]["id"])
        self.assertEqual(target["stage"], "整理重點")
        self.assertEqual(sum(core.session_hours(s) for s in data["sessions"] if s["status"] == "planned"), 2)
        self.assertTrue(agents.verify_write("confirm_makeup", {"action": "move_sessions", "args": args,
                        "slots": slots(preview)}, before, data)[0])

    def test_completed_session_is_kept_and_cannot_be_moved(self):
        data = self.fixture()
        data["sessions"][0]["status"] = "done"
        self.assertEqual(core.repeated_sessions(data, TODAY)[0]["session_ids"], ["s2"])
        with self.assertRaises(ValueError):
            ops.preview_makeup(data, "move_sessions", {"session_ids": ["s1"]})
        preview = ops.preview_makeup(data, "move_sessions", {"session_ids": ["s2"]})
        ops.confirm_makeup(data, "move_sessions", {"session_ids": ["s2"]}, preview["revision"], slots(preview))
        self.assertEqual(ops.find_session(data, "s1")["status"], "done")

    def test_cannot_move_duplicates_back_to_same_day(self):
        data = self.fixture()
        before = copy.deepcopy(data)
        with self.assertRaisesRegex(ValueError, "其他日期"):
            ops.preview_makeup(data, "move_sessions", {"session_ids": ["s2"]},
                               [{"source_id": "s2", "date": day(0), "start": "14:00"}])
        self.assertEqual(data, before)

    def test_cannot_move_duplicate_to_a_day_with_the_same_goal(self):
        data = self.fixture()
        data["sessions"].append({**data["sessions"][0], "id": "other", "date": day(1)})
        before = copy.deepcopy(data)
        args = {"session_ids": ["s2"]}
        with self.assertRaisesRegex(ValueError, "已經安排了同一個目標"):
            ops.preview_makeup(data, "move_sessions", args,
                               [{"source_id": "s2", "date": day(1), "start": "14:00"}])
        self.assertEqual(data, before)
        preview = ops.preview_makeup(data, "move_sessions", args)
        self.assertGreater(preview["placements"][0]["to"]["date"], day(1))

    def test_replan_does_not_refill_days_after_confirmed_split(self):
        data = self.fixture()
        data["goals"][0].update(due=day(2), total_hours=3)
        args = {"session_ids": ["s2"]}
        preview = ops.preview_makeup(data, "move_sessions", args)
        ops.confirm_makeup(data, "move_sessions", args, preview["revision"], slots(preview))
        self.assertEqual(core.repeated_sessions(data, TODAY), [])
        self.assertEqual(data["plan"]["shortfall"], {"g1": 1})
        # 原日過去後，每日重排也不能把目的日再塞成兩段。
        data["settings"]["today"] = day(1)
        ops.replan(data)
        self.assertEqual(len([s for s in data["sessions"] if s["date"] == day(1) and s["status"] == "planned"]), 1)

    def test_weekly_duplicate_moved_across_weeks_does_not_reappear_on_original_day(self):
        data = self.fixture()
        g = data["goals"][0]
        g["type"], g["weekly_hours"] = "weekly", 2
        data["settings"]["today"] = day(6)
        for s in data["sessions"]:
            s["date"] = day(6)
        ops.replan(data)
        before_hours = sum(core.session_hours(s) for s in data["sessions"] if s["status"] == "planned")
        args = {"session_ids": ["s2"]}
        preview = ops.preview_makeup(data, "move_sessions", args)
        self.assertGreater(preview["placements"][0]["to"]["date"], day(6))
        ops.confirm_makeup(data, "move_sessions", args, preview["revision"], slots(preview))
        self.assertEqual(sum(s["date"] == day(6) and s["status"] == "planned" for s in data["sessions"]), 1)
        self.assertEqual(sum(core.session_hours(s) for s in data["sessions"] if s["status"] == "planned"), before_hours)


if __name__ == "__main__":
    unittest.main()
