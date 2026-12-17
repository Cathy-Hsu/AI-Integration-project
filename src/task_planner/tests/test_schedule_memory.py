"""記住每週行程時同步行事曆，避免只存筆記、重複新增或誤判純記憶。"""
import copy
import unittest
from datetime import date

from test_planner import TODAY, blank, day
import agents
import planner_core as core
import planner_ops as ops
import schedule_memory as memory


class ScheduleMemoryTest(unittest.TestCase):
    def test_memory_keeps_the_complete_original_sentence(self):
        sentence = "我習慣在圖書館二樓讀書。"
        self.assertEqual(memory.verbatim_note(f"幫我記住{sentence}", sentence[:-1]), sentence)
        self.assertEqual(memory.verbatim_note(f"今天下雨。{sentence}", sentence), sentence)

    def test_memory_rejects_rewrites_fragments_and_questions(self):
        message = "我習慣在圖書館二樓讀書。"
        for proposed in ["習慣圖二讀", "圖書館二樓", "使用者喜歡在圖書館讀書", "", None]:
            self.assertIsNone(memory.verbatim_note(message, proposed))
        self.assertIsNone(memory.verbatim_note("你記得我在哪裡讀書嗎？", "你記得我在哪裡讀書嗎"))

    def test_only_notes_with_source_evidence_are_verified(self):
        self.assertTrue(memory.verified_note({"tags": [memory.VERBATIM_NOTE_TAG]}))
        self.assertTrue(memory.verified_note({"calendar_sync": True}))
        self.assertFalse(memory.verified_note({"tags": ["偏好"], "calendar_sync": False}))

    def test_dated_event_uses_next_calendar_week_and_requires_clear_times(self):
        today = date(2026, 12, 9)
        expected = {"title": "專題驗收", "date": "2026-12-14", "start": "12:00", "end": "12:30"}
        self.assertEqual(memory.parse_dated_event("下週一 １２：００～１２：３０ 有專題驗收", today), expected)
        for text in ["下週一12:00-12:30有專題驗收嗎？", "下週一12:00-12:30有什麼事",
                     "下週一12:00-12:30有專題驗收，只記筆記", "下週一12:00-12:60要專題驗收",
                     "下週一12:30-12:00要專題驗收", "每週一12:00-12:30要專題驗收"]:
            self.assertIsNone(memory.parse_dated_event(text, today), text)

    def test_dated_meeting_accepts_dotted_hours_with_or_without_a_request(self):
        today = date(2026, 12, 17)
        message = "明天晚上9.-10.要開會，跟許、蘇、高"
        expected = {"title": "開會", "date": "2026-12-18", "start": "21:00", "end": "22:00",
                    "participants": ["許", "蘇", "高"]}
        self.assertEqual(memory.parse_dated_event(message, today), expected)
        self.assertEqual(memory.parse_dated_event(f"幫我登記：{message}", today), expected)
        self.assertIsNone(memory.parse_dated_event(message.replace("晚上", ""), today))
        self.assertIsNone(memory.parse_dated_event(f"{message}，只記筆記", today))

    def test_traditional_and_simplified_examples_have_same_weekday_and_24h_times(self):
        expected = {"title": "讀書會", "kind": "event", "repeat": "weekly", "weekday": 2, "start": "15:00", "end": "17:00"}
        for text in ["幫我記得我每個禮拜三下午3~5點有讀書會", "每个礼拜三下午3~5点有读书会",
                     "請記住每週三下午三點到五點有讀書會", "記住每週三15:00–17:00有讀書會"]:
            self.assertEqual(memory.parse_weekly_event(text), expected, text)
        self.assertEqual(memory.parse_weekly_event("記住每週三15:00-17:00有會議")["title"], "會議")

    def test_preferences_unclear_times_and_opt_out_do_not_create_events(self):
        for text in ["幫我記得我喜歡安靜的地方", "每週三3到5點有讀書會", "每週三下午五點到三點有讀書會",
                     "每週三下午3到5點有讀書會，不用新增任何東西", "每週三下午3到5點有讀書會，只記筆記"]:
            self.assertIsNone(memory.parse_weekly_event(text), text)
        self.assertFalse(memory.is_memory_request("你記得我每週三下午3到5點有讀書會嗎？"))
        self.assertEqual(agents.classify_intent("幫我記得我每個禮拜三下午3~5點有讀書會"), "command")

    def test_old_duplicate_notes_sync_to_one_recurring_activity(self):
        data = blank()
        data["notes"] = [{"id": "n1", "text": "每个礼拜三下午3~5点有读书会"},
                         {"id": "n2", "text": "每個禮拜三下午3~5點有讀書會"}]
        ops.sync_schedule_notes(data)
        self.assertEqual(len(data["events"]), 1)
        event = data["events"][0]
        self.assertEqual(event["kind"], "event")
        self.assertEqual(data["notes"][0]["calendar_event_id"], data["notes"][1]["calendar_event_id"])
        self.assertTrue(core.occurs_on(event, date(2026, 12, 9)))
        self.assertTrue(core.occurs_on(event, date(2026, 12, 16)))
        self.assertFalse(core.occurs_on(event, date(2026, 12, 10)))
        before = copy.deepcopy(data)
        ops.sync_schedule_notes(data)
        self.assertEqual(data, before)
        ops.delete_event(data, event["id"])
        ops.sync_schedule_notes(data)
        self.assertEqual(data["events"], [])  # 手動刪除後不會被筆記重新建立。

    def test_note_only_metadata_blocks_automatic_calendar_sync(self):
        data = blank()
        data["notes"] = [{"id": "n1", "text": "每週三下午3到5點有讀書會", "calendar_sync": False}]
        ops.sync_schedule_notes(data)
        self.assertEqual(data["events"], [])

    def test_recurring_activity_can_be_edited_and_changed_to_one_off(self):
        data = blank()
        ops.add_event(data, "讀書會", weekday=2, start="15:00", end="17:00", repeat="weekly")
        ops.apply(data, "update_event", {"event_id": "e1", "weekday": 4, "repeat": "weekly", "start": "16:00", "end": "18:00"})
        event = data["events"][0]
        self.assertFalse(core.occurs_on(event, date(2026, 12, 9)))
        self.assertTrue(core.occurs_on(event, date(2026, 12, 11)))
        before = copy.deepcopy(data)
        args = {"event_id": "e1", "repeat": "none", "date": "2026-12-19"}
        ops.apply(data, "update_event", args)
        self.assertTrue(agents.verify_write("update_event", args, before, data)[0])
        self.assertFalse(core.is_weekly(data["events"][0]))
        self.assertTrue(core.occurs_on(data["events"][0], date(2026, 12, 19)))

    def test_study_schedule_avoids_every_weekly_occurrence(self):
        data = blank(weekday_hours=6, weekend_hours=6)
        data["settings"]["weekday_window"] = ["12:00", "22:00"]
        ops.add_event(data, "讀書會", weekday=2, start="15:00", end="17:00", repeat="weekly")
        ops.apply(data, "add_goal", {"title": "期末考", "due": day(20), "total_hours": 30})
        for s in data["sessions"]:
            if core.parse_date(s["date"]).weekday() == 2:
                self.assertFalse(core.minutes(s["start"]) < 17*60 and 15*60 < core.minutes(s["end"]))


if __name__ == "__main__":
    unittest.main()
