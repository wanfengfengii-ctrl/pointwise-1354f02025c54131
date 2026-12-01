import argparse
import json

from rounds.http_service import main as http_main
from tests.scenario_fixture import Arena


def same(actual, expected):
    if actual != expected:
        raise AssertionError(f"expected {expected!r}, got {actual!r}")


def sample(quota):
    return {"session_id": "YQ-cross", "turns": [
        {"turn_id": "R1", "speaker": "甲", "quota": quota},
        {"turn_id": "R2", "speaker": "乙", "quota": 1},
        {"turn_id": "R3", "speaker": "丙", "quota": 1},
    ]}


def prepare(arena, paused):
    arena.register()
    opening = arena.open()
    arena.step(1)
    actions = (("host", "pause", "host-pause-2"),) if paused else ()
    before, pieces = arena.step(2, actions=actions, hold=("host",))
    same((before["charged"], before["possible_charged"], before["mic_open"]), (1, 2, True))
    return opening, pieces["host"]


def baseline():
    with Arena(sample(2)) as arena:
        prepare(arena, paused=True)
        blocked = arena.open("R2", "open-2", expect=409)
        actual = [blocked["error"]["code"], [a["kind"] for a in arena.history()], arena.history("R2")]
        same(actual, ["previous_mic_open", ["open"], []])
        print(json.dumps({"before_interrupt": actual}, ensure_ascii=False))


def interrupt(arena, next_turn="R2", expect=200):
    return arena.post("interrupt_round", expect=expect, session_id=arena.session_id,
                      turn_id="R1", next_turn_id=next_turn, request_id="interrupt-1")


def resume(arena, expect=200):
    result = arena.post("resume_interrupted", expect=expect, session_id=arena.session_id,
                        turn_id="R1", request_id="resume-1")
    if expect == 202:
        if not (result.get("reason") or result.get("error", {}).get("message")):
            raise AssertionError("waiting reply lacks its reason")
    return result


def take_next(arena):
    issued = interrupt(arena)
    yielded, opening = issued["yield"], issued["opening"]
    same(issued["request_id"], "interrupt-1")
    same((yielded["kind"], yielded["turn_id"], yielded["beat"]), ("yield", "R1", 2))
    same((opening["kind"], opening["turn_id"], opening["beat"]), ("open", "R2", 2))
    same(arena.history("R2"), [opening])
    same(yielded, arena.floor(yielded["action_id"]))
    same(opening, arena.floor(opening["action_id"], "R2"))
    same(yielded["ordinal"] < opening["ordinal"], True)
    report = arena.report()
    same((report["active_turn_id"], report["mic_open"]), ("R2", False))
    resume(arena, expect=202)
    arena.open("R3", "open-3", expect=409)
    arena.clock(3, seal=False)
    arena.action("judge", "pause", "gap-pause", expect=409)
    second, _ = arena.step(3, turn="R2")
    same((second["business_end_beat"], second["cutoff"]["beat"]), (3, 3))
    arena.capture("host", 3, expect=409)
    arena.open("R3", "open-3", expect=409)
    same(arena.report()["active_turn_id"], None)
    return issued


def finish(arena, opening, issued, resumed, end, leave, segments):
    report = arena.report()
    same((report["status"], report["business_end_beat"], report["actual_leave_beat"]), ("final", end, leave))
    same(report["mic_segments"], segments)
    actions = arena.history()
    same(report["actions"], actions)
    same(actions[:2], [opening["opening"], issued["yield"]])
    same([a["kind"] for a in actions], ["open", "yield", "resume", "cut"] if resumed else ["open", "yield"])
    if resumed:
        same(actions[2], resumed["resume"])
        same(resumed["request_id"], "resume-1")
    else:
        same(report["cutoff"], None)
    second = arena.report("R2")
    same((second["business_end_beat"], second["cutoff"]["beat"]), (3, 3))
    same(second["mic_segments"], [[2, 3]])
    arena.open("R3", "open-3")
    arena.step(max(leave, 3) + 1, turn="R3")
    book = arena.book()
    same([item["turn_id"] for item in book["rounds"]], ["R1", "R2", "R3"])
    same(book["rounds"][:2], [report, second])
    arena.reopen()
    same(arena.open(), opening)
    same(interrupt(arena), issued)
    interrupt(arena, next_turn="R3", expect=409)
    if resumed:
        same(resume(arena), resumed)
    same(arena.history(), actions)
    same(arena.book(), book)
    print(json.dumps({"resume_beat": resumed["resume"]["beat"] if resumed else None,
                      "business_end": end, "actual_leave": leave, "segments": segments}))


def two_beats(paused):
    with Arena(sample(2)) as arena:
        opening, held = prepare(arena, paused)
        issued = take_next(arena)
        pending = arena.tick(3)
        same((pending["mic_open"], [b["beat"] for b in pending["beats"]]), (False, [1, 2]))
        same(arena.report()["remaining"], {"min": 0, "max": 1})
        resume(arena, expect=202)
        arena.reopen()
        arena.deliver(held)
        resolved = arena.tick(3)
        if not paused:
            same((resolved["business_end_beat"], resolved["cutoff"]), (2, None))
            resume(arena, expect=409)
            finish(arena, opening, issued, None, 2, 2, [[0, 2]])
            return
        same(arena.report()["remaining"], {"min": 1, "max": 1})
        resumed = resume(arena)
        same(resumed["resume"]["beat"], 3)
        arena.open("R3", "open-3", expect=409)
        _, returned = arena.step(4)
        same(returned["host"]["operation"], held["operation"])
        _, fifth = arena.step(5, actions=(("host", "resume", "host-resume-5"),), hold=("host",))
        arena.clock(6, seal=True)
        arena.deliver(fifth["host"])
        timed = arena.tick(6)
        same([b["beat"] for b in timed["beats"]], [1, 2, 4, 5])
        finish(arena, opening, issued, resumed, 5, 6, [[0, 2], [3, 6]])


def three_beats():
    with Arena(sample(3)) as arena:
        opening, held = prepare(arena, paused=True)
        issued = take_next(arena)
        arena.tick(3)
        live = arena.report()
        same(live["remaining"], {"min": 1, "max": 2})
        policy = live["resume_policy"]
        if policy == "guaranteed":
            resumed = resume(arena)
            before, _ = arena.step(4, actions=(("host", "resume", "host-resume-4"),))
            same((before["mic_open"], before["charged"], before["possible_charged"]), (True, 2, 3))
            arena.deliver(held)
            same(arena.tick(4)["mic_open"], True)
            start, end = 3, 5
        else:
            same(policy, "exact")
            resume(arena, expect=202)
            arena.clock(4, seal=True)
            arena.capture("host", 4, expect=409)
            arena.deliver(held)
            arena.tick(4)
            resumed = resume(arena)
            arena.step(5, actions=(("host", "resume", "host-resume-5"),))
            start, end = 4, 6
        same(resumed["resume"]["beat"], start)
        arena.step(end)
        finish(arena, opening, issued, resumed, end, end, [[0, 2], [start, end]])


def main():
    parser = argparse.ArgumentParser(description="Replay the adjacent-round handoff over HTTP")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("baseline")
    modes.add_parser("feature")
    serve = modes.add_parser("serve")
    serve.add_argument("host", choices=["127.0.0.1"])
    serve.add_argument("port", type=int)
    args = parser.parse_args()
    if args.mode == "serve":
        return http_main(["--db", "debate.sqlite3", "--port", str(args.port),
                          "--session-file", "examples/session.json"])
    if args.mode == "baseline":
        baseline()
    else:
        two_beats(paused=False)
        two_beats(paused=True)
        three_beats()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
