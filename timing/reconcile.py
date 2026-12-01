from floor.cutoff import cut_mic
from floor.history import round_actions
from rounds.lineup import get_turn
from rounds.rules import BusinessError
from timing.clock import advance_clock
from timing.coverage import known_beats
from timing.deadline import adjudicate_deadline, commit_timing, read_timing
from timing.segments import billing_intervals, tally_segments


def _view(session_id, turn_id, timing, opening, cutoff, *, mic_open):
    return {
        **timing,
        'session_id': session_id,
        'turn_id': turn_id,
        'mic_open': mic_open,
        'opening': opening,
        'cutoff': cutoff,
    }


def tick(db, session_id, turn_id, beat):
    rule = get_turn(db, session_id, turn_id)
    actions = round_actions(db, session_id, turn_id)
    if not actions:
        raise BusinessError('turn_not_opened', 'timing requires a first opening')
    advance_clock(db, session_id, beat)
    opening = actions[0]
    last = actions[-1]
    cutoff_action = last if last.kind == 'cut' else None
    holding = last.kind in ('open', 'resume')
    prior = read_timing(db, session_id, turn_id)
    cutoff_receipt = cutoff_action.receipt() if cutoff_action is not None else None
    if prior is not None and prior['status'] == 'final':
        # A final attribution is immutable.  Yield-settled interrupted rounds
        # have no cut action; normal and returned rounds do.
        return _view(
            session_id, turn_id, prior, opening.receipt(), cutoff_receipt,
            mic_open=holding and cutoff_receipt is None,
        )

    kinds_beats = [(action.kind, action.beat) for action in actions]
    intervals = billing_intervals(kinds_beats, open_through=beat)
    scan_through = max((end for _, end in intervals), default=opening.beat)
    known = (
        known_beats(db, session_id, turn_id, first=opening.beat + 1, through=scan_through)
        if scan_through > opening.beat else {}
    )
    tally = tally_segments(rule.quota, intervals, known, fallback_through=opening.beat)
    decision = adjudicate_deadline(tally)
    timing = commit_timing(db, session_id, turn_id, decision)

    if decision.can_cut and cutoff_receipt is None and holding:
        cutoff_receipt = cut_mic(db, session_id, turn_id, beat, authorized=decision.can_cut)
    return _view(
        session_id, turn_id, timing, opening.receipt(), cutoff_receipt,
        mic_open=holding and cutoff_receipt is None,
    )
