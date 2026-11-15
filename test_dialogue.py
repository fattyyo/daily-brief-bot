"""dialogue.step 的單元測試：直接餵 NLU 結果，不呼叫 Groq / Google。

執行：python3 -m unittest test_dialogue
"""
import unittest
from datetime import date

import date_expr
import dialogue
from dialogue import DialogueState, step

EVENTS = [
    {"id": "e1", "title": "組會", "start": "2026-10-27T10:00:00-05:00"},
    {"id": "e2", "title": "CS 511 office hour", "start": "2026-10-28T14:00:00-05:00"},
    {"id": "e3", "title": "Halloween", "start": "2026-10-31"},
]


def nlu(act="inform", intent=None, selection=None, remaining=None, **slots):
    return {"act": act, "intent": intent, "slots": slots, "selection": selection, "remaining_text": remaining}


class AddCalendarTest(unittest.TestCase):
    def test_single_utterance_executes_without_confirm(self):
        s = DialogueState()
        a = step(s, nlu("new_request", "add_calendar", title="開會", date="2026-10-26", time="15:00"))
        self.assertEqual(a.kind, "execute")

    def test_multi_turn_slot_filling_then_confirm(self):
        s = DialogueState()
        self.assertEqual(step(s, nlu("new_request", "add_calendar", title="會議")).text, "哪一天？")
        self.assertEqual(step(s, nlu(date="2026-10-26", time_hint="下午")).text, "下午幾點？")
        a = step(s, nlu(time="15:00", duration_minutes=90))
        self.assertEqual(a.kind, "confirm")
        self.assertIn("90 分鐘", a.text)
        self.assertEqual(step(s, nlu("affirm")).kind, "execute")

    def test_modify_during_confirm_reconfirms(self):
        s = DialogueState()
        step(s, nlu("new_request", "add_calendar", title="會議"))
        step(s, nlu(date="2026-10-26", time="10:00"))
        a = step(s, nlu(time="10:30"))
        self.assertEqual(a.kind, "confirm")
        self.assertIn("10:30", a.text)

    def test_deny_during_confirm_keeps_task(self):
        s = DialogueState()
        step(s, nlu("new_request", "add_calendar", title="會議"))
        step(s, nlu(date="2026-10-26", time="10:00"))
        self.assertEqual(step(s, nlu("deny")).kind, "reply")
        self.assertEqual(s.intent, "add_calendar")

    def test_title_missed_by_nlu_uses_raw_answer(self):
        s = DialogueState()
        self.assertEqual(step(s, nlu("new_request", "add_calendar")).text, "要記什麼事情？")
        step(s, nlu("other"), text="跟 Kevin 吃飯")
        self.assertEqual(s.slots["title"], "跟 Kevin 吃飯")

    def test_repeated_unanswered_slot_gives_up(self):
        s = DialogueState()
        step(s, nlu("new_request", "add_calendar", title="會議"))
        step(s, nlu("affirm"))
        a = step(s, nlu("affirm"))
        self.assertEqual(a.kind, "reply")
        self.assertIsNone(s.intent)


class NormalizationTest(unittest.TestCase):
    def _slots_after(self, **slots):
        s = DialogueState()
        step(s, nlu("new_request", "add_calendar", title="x", **slots))
        return s.slots

    def test_time_formats(self):
        self.assertEqual(self._slots_after(time="3pm")["time"], "15:00")
        self.assertEqual(self._slots_after(time="3:30 PM")["time"], "15:30")
        self.assertEqual(self._slots_after(time="15:00:00")["time"], "15:00")
        self.assertNotIn("time", self._slots_after(time="下午三點"))
        self.assertNotIn("time", self._slots_after(time="25:00"))

    def test_date_formats(self):
        self.assertEqual(self._slots_after(date="2026/10/26")["date"], "2026-10-26")
        self.assertTrue(self._slots_after(date="10/26")["date"].endswith("-10-26"))
        self.assertNotIn("date", self._slots_after(date="明天"))

    def test_bad_durations_are_dropped(self):
        for bad in ("一個半小時", -30, 0, 99999):
            self.assertNotIn("duration_minutes", self._slots_after(duration_minutes=bad), bad)
        self.assertEqual(self._slots_after(duration_minutes="90")["duration_minutes"], 90)

    def test_garbage_nlu_does_not_crash(self):
        for weird in ({}, {"act": None, "slots": None}, {"act": "new_request", "intent": "schedule"},
                      {"act": "inform", "slots": ["not", "a", "dict"]}):
            self.assertIsInstance(step(DialogueState(), weird), dialogue.Action)


class DeleteTest(unittest.TestCase):
    def test_reference_to_last_results_needs_confirm(self):
        s = DialogueState(last_results=list(EVENTS))
        a = step(s, nlu("new_request", "delete_calendar", selection=2))
        self.assertEqual(a.kind, "confirm")
        self.assertIn("CS 511 office hour", a.text)
        self.assertEqual(step(s, nlu("affirm")).kind, "execute")

    def test_reference_denied(self):
        s = DialogueState(last_results=list(EVENTS))
        step(s, nlu("new_request", "delete_calendar", selection=1))
        step(s, nlu("deny"))
        self.assertIsNone(s.intent)

    def test_pick_from_candidate_list_executes(self):
        s = DialogueState(intent="delete_calendar", awaiting="select", candidates=EVENTS[:2],
                          slots={"title": "x"})
        self.assertEqual(step(s, nlu("select", selection=1)).kind, "execute")
        self.assertEqual(s.slots["target"]["id"], "e1")

    def test_float_selection(self):
        s = DialogueState(last_results=list(EVENTS))
        step(s, nlu("new_request", "delete_calendar", selection=2.0))
        self.assertEqual(s.slots["target"]["id"], "e2")

    def test_out_of_range_selection_says_how_many(self):
        s = DialogueState(last_results=list(EVENTS))
        a = step(s, nlu("new_request", "delete_calendar", selection=5))
        self.assertIn("只有 3 筆", a.text)
        self.assertEqual(step(s, nlu(selection=3)).kind, "confirm")

    def test_zero_cancels_candidate_list(self):
        s = DialogueState(intent="delete_calendar", awaiting="select", candidates=EVENTS[:2],
                          slots={"title": "x"})
        step(s, nlu("select", selection=0))
        self.assertIsNone(s.intent)

    def test_all_day_event_shown_as_all_day(self):
        s = DialogueState(last_results=list(EVENTS))
        a = step(s, nlu("new_request", "delete_calendar", selection=3))
        self.assertIn("整天", a.text)
        self.assertNotIn("00:00", a.text)


class FlowTest(unittest.TestCase):
    def test_cancel_clears_task_and_queue(self):
        s = DialogueState()
        step(s, nlu("new_request", "add_calendar", title="會議", remaining="後天看牙醫"))
        self.assertEqual(s.queue, ["後天看牙醫"])
        step(s, nlu("cancel"))
        self.assertIsNone(s.intent)
        self.assertEqual(s.queue, [])

    def test_new_request_switches_task(self):
        s = DialogueState()
        step(s, nlu("new_request", "add_calendar", title="會議"))
        self.assertEqual(step(s, nlu("new_request", "query")).kind, "execute")
        self.assertEqual(s.intent, "query")

    def test_affirm_with_no_task_falls_back(self):
        self.assertEqual(step(DialogueState(), nlu("affirm")).text, dialogue.FALLBACK_REPLY)

    def test_generic_task_title_asks_for_content(self):
        s = DialogueState()
        a = step(s, nlu("new_request", "add_task", title="待辦"))
        self.assertEqual(a.kind, "ask")
        self.assertEqual(step(s, nlu(title="繳電費")).kind, "execute")

    def test_generic_calendar_title_asks_for_content(self):
        s = DialogueState()
        self.assertEqual(step(s, nlu("new_request", "add_calendar", title="行程")).text, "要記什麼事情？")

    def test_meeting_is_not_generic(self):
        s = DialogueState()
        self.assertEqual(step(s, nlu("new_request", "add_calendar", title="會議")).text, "哪一天？")

    def test_intent_written_into_act_is_repaired(self):
        s = DialogueState()
        a = step(s, nlu("query", "query", query_start="2026-10-26", query_end="2026-10-26"))
        self.assertEqual(a.kind, "execute")


class DateExprTest(unittest.TestCase):
    SUNDAY = date(2026, 10, 25)
    WEDNESDAY = date(2026, 10, 28)

    def check(self, expr, expected, today=SUNDAY):
        self.assertEqual(date_expr.resolve(expr, today), date.fromisoformat(expected) if expected else None, expr)

    def test_relative_days(self):
        self.check("今天", "2026-10-25")
        self.check("明天", "2026-10-26")
        self.check("明天下午", "2026-10-26")
        self.check("後天", "2026-10-27")
        self.check("大後天", "2026-10-28")
        self.check("tomorrow", "2026-10-26")

    def test_bare_weekday_is_nearest_upcoming(self):
        # 評估時錯過的兩個案例
        self.check("週五", "2026-10-30")
        self.check("禮拜二", "2026-10-27")
        self.check("星期日", "2026-10-25")
        self.check("週三", "2026-10-28", today=self.WEDNESDAY)
        self.check("週一", "2026-11-02", today=self.WEDNESDAY)
        self.check("Friday", "2026-10-30")

    def test_this_and_next_week(self):
        self.check("下週三", "2026-10-28")
        self.check("下禮拜一", "2026-10-26")
        self.check("這週五", "2026-10-23")
        self.check("下下週一", "2026-11-02")
        self.check("下週三", "2026-11-04", today=self.WEDNESDAY)
        self.check("next friday", "2026-10-30")

    def test_explicit_dates(self):
        self.check("11/20", "2026-11-20")
        self.check("11月20日", "2026-11-20")
        self.check("2027/1/5", "2027-01-05")
        self.check("1/5", "2027-01-05")
        self.check("10/20", "2026-10-20")
        self.check("2/30", None)

    def test_unknown_returns_none(self):
        self.check("月底", None)
        self.check("", None)


if __name__ == "__main__":
    unittest.main()
