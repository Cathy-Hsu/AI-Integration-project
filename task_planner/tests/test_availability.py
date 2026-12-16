"""多段可讀書空檔、全天日期區間與確認設定的一致性。"""
import copy
import unittest

from test_planner import TODAY, blank, day
import agents
import planner_core as core
import planner_ops as ops


class AvailabilityTest(unittest.TestCase):
    def test_weekly_event_buffer_moves_study_and_is_removed_with_the_setting(self):
        data = blank()
        ops.apply(data, "add_goal", {"title": "多益", "due": day(1), "total_hours": 1})
        self.assertEqual(data["sessions"][0]["start"], "18:00")
        args = {"title": "小學伴", "repeat": "weekly", "weekday": TODAY.weekday(),
                "start": "17:00", "end": "18:00", "buffer_minutes": 45}
        before = copy.deepcopy(data)
        ops.apply(data, "add_event", args)
        self.assertTrue(agents.verify_write("add_event", args, before, data)[0])
        self.assertGreaterEqual(data["sessions"][0]["start"], "18:45")
        self.assertEqual(core.day_busy(data, core.parse_date(day(7))), [(17 * 60, 18 * 60 + 45)])
        before = copy.deepcopy(data)
        clear = {"event_id": "e1", "buffer_minutes": 0}
        ops.apply(data, "update_event", clear)
        self.assertTrue(agents.verify_write("update_event", clear, before, data)[0])
        self.assertEqual(core.day_busy(data, TODAY), [(17 * 60, 18 * 60)])

    def test_event_buffer_carries_into_next_day_without_creating_an_event(self):
        data = blank()
        ops.add_event(data, "晚班", date=day(0), start="21:00", end="23:45", buffer_minutes=45)
        following = core.parse_date(day(1))
        self.assertEqual(core.day_busy(data, following), [(0, 30)])
        self.assertEqual(core.events_on(data["events"], following), [])

    def test_windows_merge_and_legacy_settings_remain_usable(self):
        self.assertEqual(core.normalize_windows([["15:00","17:00"],["09:00","10:00"],["10:00","11:00"]]),
                         [["09:00","11:00"],["15:00","17:00"]])
        data = blank()
        self.assertEqual(core.study_windows(data["settings"], TODAY), [(18*60,23*60)])
        ops.apply(data,"update_settings", {"weekday_windows":[["09:00","11:00"],["15:00","17:00"]]})
        ops.apply(data,"update_settings", {"weekday_window":["20:00","22:00"]})
        self.assertIsNone(data["settings"]["weekday_windows"])
        self.assertEqual(core.study_windows(data["settings"], TODAY), [(20*60,22*60)])

    def test_scheduler_fills_multiple_windows_without_crossing_gaps(self):
        data = blank(weekday_hours=4, weekend_hours=2, max_goal_hours_per_day=4)
        ops.apply(data,"update_settings", {"weekday_windows":[["09:00","11:00"],["15:00","17:00"]],
                                          "weekend_windows":[["10:00","11:00"],["18:00","19:00"]]})
        ops.apply(data,"add_goal", {"title":"期末考", "due":day(7), "total_hours":24})
        self.assertEqual(sum(core.session_hours(s) for s in data["sessions"]), 24)
        for s in data["sessions"]:
            self.assertTrue(core.within_study_window(data["settings"],core.parse_date(s["date"]),core.minutes(s["start"]),core.minutes(s["end"])))
        self.assertTrue(any(core.minutes(s["start"]) < 12*60 for s in data["sessions"]))
        self.assertTrue(any(core.minutes(s["start"]) >= 15*60 for s in data["sessions"]))

    def test_empty_windows_remove_planned_sessions_but_keep_completed_history(self):
        data = blank()
        ops.apply(data,"add_goal", {"title":"報告", "due":day(7), "total_hours":6})
        source = data["sessions"][0]
        source.update(date=day(-1), status="done", pinned=True)
        done_id = source["id"]
        ops.apply(data,"update_settings", {"weekday_windows":[], "weekend_windows":[]})
        self.assertFalse(any(s["status"] == "planned" for s in data["sessions"]))
        self.assertEqual(ops.find_session(data,done_id)["status"],"done")

    def test_named_and_unnamed_date_ranges_block_study_inclusively(self):
        data = blank()
        ops.apply(data,"add_goal", {"title":"報告", "due":day(12), "total_hours":10})
        args={"blocked_ranges":[{"id":"trip","start":day(2),"end":day(4),"title":"出遊"},
                                {"id":"rest","start":day(6),"end":day(7),"title":""}]}
        before=copy.deepcopy(data)
        ops.apply(data,"update_settings",args)
        self.assertTrue(agents.verify_write("update_settings",args,before,data)[0])
        self.assertEqual(data["settings"]["blocked_dates"],[day(i) for i in (2,3,4,6,7)])
        for i in (2,3,4):
            events=core.events_on(data["events"],core.parse_date(day(i)))
            self.assertEqual(len(events),1)
            self.assertEqual(events[0]["title"],"出遊")
            self.assertTrue(events[0]["all_day"])
        self.assertEqual(core.events_on(data["events"],core.parse_date(day(6))),[])
        self.assertFalse(any(s["status"]=="planned" and s["date"] in data["settings"]["blocked_dates"] for s in data["sessions"]))
        self.assertEqual(core.day_busy(data,core.parse_date(day(3))),[(0,1440)])

    def test_edit_and_remove_range_update_only_linked_calendar_event(self):
        data=blank()
        ops.add_event(data,"原本行程",date=day(2),start="09:00",end="10:00")
        ops.apply(data,"update_settings",{"blocked_ranges":[{"id":"trip","start":day(2),"end":day(4),"title":"出遊"}]})
        eid=next(e["id"] for e in data["events"] if e.get("block_range_id"))
        ops.apply(data,"update_settings",{"blocked_ranges":[{"id":"trip","start":day(3),"end":day(5),"title":"家族旅行"}]})
        self.assertEqual(ops.find_event(data,eid)["title"],"家族旅行")
        self.assertFalse(core.occurs_on(ops.find_event(data,eid),core.parse_date(day(2))))
        ops.apply(data,"delete_event",{"event_id":eid})
        self.assertEqual(data["settings"]["blocked_dates"],[])
        self.assertEqual([e["title"] for e in data["events"]],["原本行程"])

    def test_legacy_single_date_api_keeps_named_range_consistent(self):
        data=blank()
        ops.apply(data,"update_settings",{"blocked_ranges":[{"id":"trip","start":day(2),"end":day(4),"title":"出遊"}]})
        ops.apply(data,"update_settings",{"blocked_dates":[day(3),day(5)]})
        self.assertEqual(data["settings"]["blocked_dates"],[day(3),day(5)])
        trip=next(e for e in data["events"] if e.get("block_range_id"))
        self.assertEqual((trip["date"],trip["end_date"]),(day(3),day(3)))
        self.assertEqual(core.events_on(data["events"],core.parse_date(day(5))),[])

    def test_invalid_settings_do_not_partially_mutate_data(self):
        for args in [{"weekday_hours":5,"weekday_windows":[["24:00","24:00"]]},
                     {"weekday_hours":5,"weekday_windows":[["15:00","11:00"]]},
                     {"weekday_hours":5,"blocked_ranges":[{"start":day(4),"end":day(2)}]},
                     {"blocked_ranges":[{"start":day(0),"end":day(366)}]}]:
            data=blank()
            before=copy.deepcopy(data)
            with self.assertRaises(ValueError):
                ops.apply(data,"update_settings",args)
            self.assertEqual(data,before)

    def test_makeup_cannot_use_gap_between_selected_windows(self):
        data=blank()
        ops.add_goal(data,"報告",due=day(7),total_hours=1.5)
        data["sessions"]=[{"id":"s1","goal_id":"g1","date":day(-1),"start":"18:00","end":"19:30","status":"planned","pinned":True}]
        data["next_session"]=2
        data["settings"]["weekday_windows"]=[["09:00","11:00"],["15:00","17:00"]]
        with self.assertRaisesRegex(ValueError,"可讀書"):
            ops.preview_makeup(data,"reschedule_missed",{"session_id":"s1"},[{"source_id":"s1","date":day(1),"start":"12:00"}])
        preview=ops.preview_makeup(data,"reschedule_missed",{"session_id":"s1"},[{"source_id":"s1","date":day(1),"start":"15:00"}])
        self.assertEqual(preview["placements"][0]["to"]["end"],"16:30")

    def test_last_half_hour_can_end_at_midnight(self):
        data=blank()
        ops.apply(data,"update_settings",{"weekday_windows":[["23:30","24:00"]]})
        ops.apply(data,"add_goal",{"title":"背單字","due":day(1),"total_hours":.5})
        self.assertEqual([(s["start"],s["end"]) for s in data["sessions"]],[("23:30","24:00")])


if __name__ == "__main__":
    unittest.main()
