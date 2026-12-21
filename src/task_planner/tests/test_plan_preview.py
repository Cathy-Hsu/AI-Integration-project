"""排程預覽：確認前不寫入、看到什麼就存什麼、可以自己改時間、不合規則的時間會擋下。"""
import copy
import random
import re
import unittest

from test_planner import TODAY, blank, day
import agents
import planner_core as core
import planner_ops as ops

GOAL = {"name": "add_goal", "args": {"title": "期末報告", "due": day(12), "total_hours": 6, "kind": "report"}}


def plan(*steps):
    return {"steps": list(steps)}


def future(data):
    return {s["id"]: (s["goal_id"], s["date"], s["start"], s["end"]) for s in data["sessions"]
            if s["status"] == "planned" and s["date"] >= TODAY.isoformat()}


class PlanPreviewTest(unittest.TestCase):
    def setUp(self):
        self.d = blank()
        ops.apply(self.d, "add_goal", {"title": "多益", "due": day(20), "total_hours": 10, "kind": "exam"})

    def confirm(self, args, preview, slots=()):
        before = copy.deepcopy(self.d)
        ops.confirm_makeup(self.d, "plan", args, preview["revision"], list(slots))
        ok, detail = agents.verify_write("confirm_makeup", {"action": "plan", "args": args, "slots": list(slots)}, before, self.d)
        self.assertTrue(ok, detail)

    def test_nothing_is_saved_until_confirm_and_saved_plan_matches_preview(self):
        before, args = copy.deepcopy(self.d), plan(GOAL)
        preview = ops.preview_makeup(self.d, "plan", args)
        self.assertEqual(self.d, before)
        shown = {(x["id"], x["date"], x["start"], x["end"]) for x in preview["changes"]["added"]}
        self.assertTrue(shown)
        self.confirm(args, preview)
        saved = {(k, *v[1:]) for k, v in future(self.d).items() if v[0] == "g2"}
        self.assertEqual(saved, shown)

    def test_edited_time_is_saved_pinned_and_total_hours_unchanged(self):
        args = plan(GOAL)
        x = ops.preview_makeup(self.d, "plan", args)["changes"]["added"][0]
        slot = {"id": x["id"], "date": day(11), "start": "21:30" if core.minutes(x["end"]) - core.minutes(x["start"]) <= 90 else "21:00"}
        preview = ops.preview_makeup(self.d, "plan", args, [slot])
        self.assertEqual(preview["edited"], [x["id"]])
        self.confirm(args, preview, [slot])
        s = ops.find_session(self.d, x["id"])
        self.assertEqual((s["date"], s["start"], s["pinned"]), (slot["date"], slot["start"], True))
        self.assertEqual(sum(core.session_hours(s) for s in self.d["sessions"] if s["goal_id"] == "g2"), 6)
        ops.apply(self.d, "add_goal", {"title": "另一個", "due": day(9), "total_hours": 4})  # 之後再排別的，改過的那段不動
        self.assertEqual(future(self.d)[x["id"]][1:3], (slot["date"], slot["start"]))

    def test_existing_session_can_be_moved(self):
        sid, (_, d0, start, _) = next(iter(future(self.d).items()))
        slot = {"id": sid, "date": d0, "start": core.hhmm(core.minutes(start) + 60)}
        preview = ops.preview_makeup(self.d, "plan", plan(), [slot])
        self.assertEqual([m["to"]["start"] for m in preview["changes"]["moves"] if m["to"]["id"] == sid], [slot["start"]])
        self.confirm(plan(), preview, [slot])

    def test_bad_times_are_rejected(self):
        ops.apply(self.d, "add_event", {"title": "社團", "kind": "event", "date": day(3), "start": "18:00", "end": "21:00"})
        ops.apply(self.d, "add_goal", {"title": "運動", "type": "weekly", "weekly_hours": 2})
        sid = next(k for k, v in future(self.d).items() if v[0] == "g1")
        weekly = next(k for k, v in future(self.d).items() if v[0] == "g2")
        before = copy.deepcopy(self.d)
        for slot in ({"id": sid, "date": day(3), "start": "19:00"},   # 撞行程
                     {"id": sid, "date": day(1), "start": "03:00"},   # 不在可讀書時間
                     {"id": sid, "date": day(20), "start": "19:00"},  # 截止日當天
                     {"id": sid, "date": day(-1), "start": "19:00"},  # 過去
                     {"id": sid, "date": "明天", "start": "19:00"},
                     {"id": "nope", "date": day(1), "start": "19:00"},
                     {"id": weekly, "date": day(15), "start": "19:00"}):  # 每週目標換到別週
            with self.subTest(slot), self.assertRaises(ValueError):
                ops.preview_makeup(self.d, "plan", plan(), [slot])
        self.assertEqual(self.d, before)

    def test_rejected_time_suggests_starts_that_really_work(self):
        ops.apply(self.d, "add_event", {"title": "社團", "kind": "event", "date": day(3), "start": "18:00", "end": "20:00"})
        sid = next(k for k, v in future(self.d).items() if v[1] != day(3))
        with self.assertRaisesRegex(ValueError, "可以從") as caught:
            ops.preview_makeup(self.d, "plan", plan(), [{"id": sid, "date": day(3), "start": "19:00"}])
        for start in re.findall(r"\d\d:\d\d", str(caught.exception)):
            ops.preview_makeup(self.d, "plan", plan(), [{"id": sid, "date": day(3), "start": start}])  # 建議的都真的能用

    def test_stale_preview_and_other_actions_are_rejected(self):
        args = plan(GOAL)
        preview = ops.preview_makeup(self.d, "plan", args)
        ops.apply(self.d, "add_event", {"title": "聚餐", "kind": "event", "date": day(2), "start": "18:00", "end": "20:00"})
        with self.assertRaises(ValueError):
            ops.confirm_makeup(self.d, "plan", args, preview["revision"], [])
        for bad in ({}, plan({"name": "delete_goal", "args": {"goal_id": "g1"}}), {"steps": "x"}):
            with self.assertRaises(ValueError):
                ops.preview_makeup(self.d, "plan", bad)

    def test_random_moves_never_overlap_or_exceed_limits(self):
        """隨便亂改 300 次：不是被擋下，就是存下來仍然不重疊、不超過每日上限。"""
        rng, accepted = random.Random(20261221), 0
        ops.apply(self.d, "add_goal", dict(GOAL["args"]))
        for _ in range(300):
            sid = rng.choice(list(future(self.d)))
            slot = {"id": sid, "date": day(rng.randint(0, 14)), "start": core.hhmm(rng.randrange(16 * 60, 23 * 60, 15))}
            try:
                preview = ops.preview_makeup(self.d, "plan", plan(), [slot])
            except ValueError:
                continue
            accepted += 1
            self.confirm(plan(), preview, [slot])
            by_day = {}
            for s in self.d["sessions"]:
                by_day.setdefault(s["date"], []).append((core.minutes(s["start"]), core.minutes(s["end"])))
            for iso, spans in by_day.items():
                spans.sort()
                self.assertTrue(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), (iso, spans))
                self.assertLessEqual(sum(b - a for a, b in spans), core.capacity_minutes(self.d["settings"], core.parse_date(iso)))
        self.assertGreater(accepted, 30)


if __name__ == "__main__":
    unittest.main()
