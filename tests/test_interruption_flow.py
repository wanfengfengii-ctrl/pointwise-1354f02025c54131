"""HTTP regression tests for adjacent-round interleaving and return."""
import json
import os
import unittest

from tests.scenario_fixture import Arena

CROSS_SAMPLE = {
    "session_id": "YQ-cross",
    "turns": [
        {"turn_id": "R1", "speaker": "甲", "quota": 2},
        {"turn_id": "R2", "speaker": "乙", "quota": 1},
        {"turn_id": "R3", "speaker": "丙", "quota": 1},
    ],
}

THREE_SAMPLE = {
    "session_id": "YQ-three",
    "turns": [
        {"turn_id": "R1", "speaker": "甲", "quota": 3},
        {"turn_id": "R2", "speaker": "乙", "quota": 1},
        {"turn_id": "R3", "speaker": "丙", "quota": 1},
    ],
}


def interrupt(arena, request_id="int-1", next_turn="R2", expect=200, **over):
    fields = dict(session_id=arena.session_id, turn_id="R1",
                  next_turn_id=next_turn, request_id=request_id)
    fields.update(over)
    return arena.post("interrupt_round", expect=expect, **fields)


def resume(arena, request_id="resume-1", expect=200, **over):
    fields = dict(session_id=arena.session_id, turn_id="R1", request_id=request_id)
    fields.update(over)
    return arena.post("resume_interrupted", expect=expect, **fields)


def prepare_yield_beat(arena, paused):
    """Open R1, charge beat 1, settle beat 2 with the host package held."""
    arena.register()
    opening = arena.open()
    arena.step(1)
    actions = (("host", "pause", "host-pause-2"),) if paused else ()
    before, pieces = arena.step(2, actions=actions, hold=("host",))
    assert (before["charged"], before["possible_charged"], before["mic_open"]) == (1, 2, True)
    return opening, pieces["host"]


class InterruptionContractTests(unittest.TestCase):
    def test_fields_unknown_turns_and_sealed_boundary(self):
        with Arena(CROSS_SAMPLE) as arena:
            self.assertEqual(
                arena.post("interrupt_round", session_id="missing", turn_id="R1",
                           next_turn_id="R2", request_id="i", expect=404)["error"]["code"],
                "unknown_session")
            arena.register()
            arena.open()
            self.assertEqual(
                interrupt(arena, request_id="i-bad-jia", next_turn="R9", expect=404)
                ["error"]["code"], "unknown_turn")
            self.assertEqual(
                interrupt(arena, request_id="i-bad-yi", next_turn="R9",
                          **{"turn_id": "R9"}, expect=404)["error"]["code"], "unknown_turn")
            self.assertEqual(
                interrupt(arena, request_id="i-adj", next_turn="R3", expect=409)
                ["error"]["code"], "not_adjacent_turn")
            arena.clock(1, seal=False)
            blocked = interrupt(arena, request_id="i-open-beat", expect=409)
            self.assertEqual(blocked["error"]["code"], "beat_not_sealed")
            raw = arena.request(
                "POST", "/interrupt_round",
                body=json.dumps({"session_id": arena.session_id, "turn_id": "R1",
                                 "request_id": "i-missing-next"}).encode(),
                expect=422)
            self.assertEqual(raw["error"]["code"], "invalid_fields")
            empty = interrupt(arena, request_id="   ", expect=422)
            self.assertEqual(empty["error"]["code"], "invalid_text")

    def test_resume_without_interruption_is_conflict(self):
        with Arena(CROSS_SAMPLE) as arena:
            arena.register()
            arena.open()
            missing = resume(arena, expect=409)
            self.assertEqual(missing["error"]["code"], "no_interruption")
            self.assertEqual(
                arena.post("resume_interrupted", session_id="nope", turn_id="R1",
                           request_id="r", expect=404)["error"]["code"], "unknown_session")


class InterruptionFlowTests(unittest.TestCase):
    def test_pair_records_report_states_gap_rules_and_reopen(self):
        with Arena(CROSS_SAMPLE) as arena:
            opening, held = prepare_yield_beat(arena, paused=True)

            issued = interrupt(arena)
            self.assertEqual(set(issued), {"request_id", "yield", "opening"})
            yielded, first_open = issued["yield"], issued["opening"]
            self.assertEqual((yielded["kind"], yielded["turn_id"], yielded["beat"]),
                             ("yield", "R1", 2))
            self.assertEqual((first_open["kind"], first_open["turn_id"], first_open["beat"]),
                             ("open", "R2", 2))
            self.assertLess(yielded["ordinal"], first_open["ordinal"])
            self.assertEqual(arena.floor(yielded["action_id"]), yielded)
            self.assertEqual(arena.floor(first_open["action_id"], "R2"), first_open)
            self.assertEqual([a["kind"] for a in arena.history()], ["open", "yield"])
            self.assertEqual([a["kind"] for a in arena.history("R2")], ["open"])

            live = arena.report()
            self.assertEqual((live["active_turn_id"], live["mic_open"]), ("R2", False))
            self.assertEqual(live["remaining"], {"min": 0, "max": 1})
            self.assertIn(live["resume_policy"], ("guaranteed", "exact"))
            self.assertEqual(live["resume_state"], "todo")

            self.assertEqual(interrupt(arena), issued)
            changed = interrupt(arena, request_id="int-1", next_turn="R3", expect=409)
            self.assertEqual(changed["error"]["code"], "interrupt_conflict")
            second_id = interrupt(arena, request_id="int-2", expect=409)
            self.assertEqual(second_id["error"]["code"], "interrupt_already_recorded")

            waiting = resume(arena, expect=202)
            self.assertEqual(waiting["error"]["code"], "resume_pending")
            self.assertTrue(waiting.get("reason") or waiting["error"]["message"])
            self.assertTrue(waiting["error"]["message"])

            arena.clock(3, seal=False)
            gap_pause = arena.action("judge", "pause", "gap-pause", expect=409)
            self.assertEqual(gap_pause["error"]["code"], "mic_closed")

            second, _ = arena.step(3, turn="R2")
            self.assertEqual((second["business_end_beat"], second["cutoff"]["beat"]), (3, 3))
            self.assertEqual(arena.capture("host", 3, expect=409)["error"]["code"],
                             "outside_turn")
            r2_report = arena.report("R2")
            self.assertEqual(r2_report["mic_segments"], [[2, 3]])
            self.assertEqual([a["kind"] for a in r2_report["actions"]], ["open", "cut"])
            self.assertEqual(r2_report["actual_leave_beat"], 3)

            self.assertEqual(arena.report()["active_turn_id"], None)
            blocked_r3 = arena.open("R3", "open-3", expect=409)
            self.assertEqual(blocked_r3["error"]["code"], "interruption_unsettled")

            # The beat-2 host pause fact arrives late: beat 2 is exempt.
            arena.deliver(held)
            resolved = arena.tick(3)
            self.assertEqual([b["beat"] for b in resolved["beats"]], [1, 2])
            self.assertEqual(arena.report()["remaining"], {"min": 1, "max": 1})
            ready = arena.report()
            self.assertEqual(ready["resume_state"], "available")

            resumed = resume(arena)
            self.assertEqual(set(resumed), {"request_id", "resume"})
            self.assertEqual(resumed["resume"]["beat"], 3)
            self.assertEqual(resume(arena), resumed)
            returned_report = arena.report()
            self.assertEqual((returned_report["active_turn_id"], returned_report["mic_open"],
                              returned_report["resume_state"]), ("R1", True, "returned"))

            arena.open("R3", "open-3", expect=409)
            _, beat4 = arena.step(4)
            self.assertEqual(beat4["host"]["operation"], held["operation"])
            _, fifth = arena.step(5, actions=(("host", "resume", "host-resume-5"),),
                                  hold=("host",))
            arena.clock(6, seal=True)
            arena.deliver(fifth["host"])
            timed = arena.tick(6)
            self.assertEqual([b["beat"] for b in timed["beats"]], [1, 2, 4, 5])

            final = arena.report()
            self.assertEqual((final["status"], final["business_end_beat"],
                              final["actual_leave_beat"], final["actual_cut_beat"]),
                             ("final", 5, 6, 6))
            self.assertEqual(final["mic_segments"], [[0, 2], [3, 6]])
            self.assertEqual([a["kind"] for a in final["actions"]],
                             ["open", "yield", "resume", "cut"])
            self.assertEqual(final["actions"], arena.history())

            arena.open("R3", "open-3")
            arena.step(7, turn="R3")
            book = arena.book()
            self.assertEqual([item["turn_id"] for item in book["rounds"]], ["R1", "R2", "R3"])
            self.assertEqual(book["rounds"][0], final)
            self.assertEqual(book["rounds"][1], r2_report)

            arena.reopen()
            self.assertEqual(arena.open(), opening)
            self.assertEqual(interrupt(arena), issued)
            self.assertEqual(interrupt(arena, next_turn="R3", expect=409)["error"]["code"],
                             "interrupt_conflict")
            self.assertEqual(resume(arena), resumed)
            self.assertEqual(arena.history(), final["actions"])
            self.assertEqual(arena.book(), book)

    def test_late_exhaustion_settles_on_original_yield_without_cut(self):
        with Arena(CROSS_SAMPLE) as arena:
            opening, held = prepare_yield_beat(arena, paused=False)
            issued = interrupt(arena)
            arena.step(3, turn="R2")
            pending = arena.tick(3)
            self.assertEqual((pending["mic_open"], [b["beat"] for b in pending["beats"]]),
                             (False, [1, 2]))
            self.assertEqual(arena.report()["remaining"], {"min": 0, "max": 1})
            self.assertEqual(resume(arena, expect=202)["error"]["code"], "resume_pending")

            arena.reopen()
            arena.deliver(held)
            resolved = arena.tick(3)
            self.assertEqual((resolved["business_end_beat"], resolved["cutoff"]), (2, None))

            rejected = resume(arena, expect=409)
            self.assertEqual(rejected["error"]["code"], "resume_exhausted")

            final = arena.report()
            self.assertEqual((final["status"], final["business_end_beat"],
                              final["actual_leave_beat"], final["cutoff"],
                              final["actual_cut_beat"]),
                             ("final", 2, 2, None, None))
            self.assertEqual(final["mic_segments"], [[0, 2]])
            self.assertEqual([a["kind"] for a in final["actions"]], ["open", "yield"])
            self.assertEqual(arena.history(), final["actions"])

            # 甲 settled on the yield and 乙 actually cut: R3 may open.
            arena.open("R3", "open-3")
            arena.step(4, turn="R3")
            book = arena.book()
            self.assertEqual([item["turn_id"] for item in book["rounds"]], ["R1", "R2", "R3"])

            arena.reopen()
            self.assertEqual(arena.open(), opening)
            self.assertEqual(interrupt(arena), issued)
            self.assertEqual(arena.book(), book)

    def test_exact_policy_flow(self):
        old_policy = os.environ.get("POINTWISE_RESUME_POLICY")
        os.environ["POINTWISE_RESUME_POLICY"] = "exact"
        try:
            with Arena(THREE_SAMPLE) as arena:
                arena.register()
                arena.open()
                arena.step(1)
                before, pieces = arena.step(
                    2, actions=(("host", "pause", "host-pause-2"),), hold=("host",))
                self.assertEqual((before["charged"], before["possible_charged"]), (1, 2))
                held = pieces["host"]

                issued = interrupt(arena)
                arena.step(3, turn="R2")
                live = arena.report()
                self.assertEqual(live["resume_policy"], "exact")
                self.assertEqual(live["remaining"], {"min": 1, "max": 2})
                self.assertEqual(live["resume_state"], "todo")
                waiting = resume(arena, expect=202)
                self.assertEqual(waiting["error"]["code"], "resume_pending")
                self.assertEqual(waiting["reason"], "balance_evidence_not_confirmed")

                arena.clock(4, seal=True)
                self.assertEqual(arena.capture("host", 4, expect=409)["error"]["code"],
                                 "outside_turn")
                arena.deliver(held)
                arena.tick(4)
                confirmed = arena.report()
                self.assertEqual(confirmed["remaining"], {"min": 2, "max": 2})
                self.assertEqual(confirmed["resume_state"], "available")

                resumed = resume(arena)
                self.assertEqual(resumed["resume"]["beat"], 4)
                arena.step(5, actions=(("host", "resume", "host-resume-5"),))
                arena.step(6)
                final = arena.report()
                self.assertEqual((final["business_end_beat"], final["actual_leave_beat"]),
                                 (6, 6))
                self.assertEqual(final["mic_segments"], [[0, 2], [4, 6]])
                self.assertEqual([a["kind"] for a in final["actions"]],
                                 ["open", "yield", "resume", "cut"])
                self.assertEqual(interrupt(arena), issued)
                self.assertEqual(resume(arena), resumed)
        finally:
            if old_policy is None:
                os.environ.pop("POINTWISE_RESUME_POLICY", None)
            else:
                os.environ["POINTWISE_RESUME_POLICY"] = old_policy


if __name__ == "__main__":
    unittest.main()
