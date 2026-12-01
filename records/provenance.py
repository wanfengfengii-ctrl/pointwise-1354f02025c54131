import sqlite3

from floor.history import round_actions, segment_pairs
from floor.receipts import floor_event
from timing.deadline import read_timing


def _interruption_role(db, session_id, turn_id):
    """Return ``'jia'``/``'yi'`` when the turn belongs to the session pair."""
    try:
        row = db.execute(
            'SELECT turn_id, next_turn_id FROM interruptions WHERE session_id = ?',
            (session_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    if row[0] == turn_id:
        return 'jia'
    if row[1] == turn_id:
        return 'yi'
    return None


def _receipts(db, session_id, turn_id, actions):
    return [
        floor_event(db, session_id, turn_id, action.action_id)
        for action in actions
    ]


def resolve_provenance(db, session_id, turn_id):
    timing = read_timing(db, session_id, turn_id)
    if timing is None or timing['business_end_beat'] is None:
        return None
    actions = round_actions(db, session_id, turn_id)
    if not actions or actions[0].kind != 'open':
        return None
    end = timing['business_end_beat']
    role = _interruption_role(db, session_id, turn_id)

    # Original ordinary rounds keep the exact open->cut attribution contract.
    if role is None:
        if tuple(action.kind for action in actions) != ('open', 'cut'):
            return None
        opening, cutoff = _receipts(db, session_id, turn_id, actions)
        if not opening['beat'] < end <= cutoff['beat'] or opening['ordinal'] >= cutoff['ordinal']:
            raise RuntimeError('round attribution conflicts with actual action provenance')
        return {
            'timing': timing,
            'opening': opening,
            'cutoff': cutoff,
            'business_end_beat': end,
            'actual_cut_beat': cutoff['beat'],
            'interleaved': False,
        }

    # Interleaved rounds: the terminal leave is either the original yield
    # (settlement without an added cut) or a real cut after a return.
    last = actions[-1]
    if last.kind not in ('yield', 'cut'):
        return None
    opening = _receipts(db, session_id, turn_id, [actions[0]])[0]
    cut_actions = [action for action in actions if action.kind == 'cut']
    cutoff_action = cut_actions[-1] if cut_actions else None
    cutoff = (
        floor_event(db, session_id, turn_id, cutoff_action.action_id)
        if cutoff_action is not None else None
    )
    leave_beat = last.beat
    if not opening['beat'] < end <= leave_beat or opening['ordinal'] >= last.ordinal:
        raise RuntimeError('interrupted round attribution conflicts with action provenance')

    pairs, open_start = segment_pairs([(action.kind, action.beat) for action in actions])
    if open_start is not None or not pairs:
        return None
    return {
        'timing': timing,
        'opening': opening,
        'cutoff': cutoff,
        'business_end_beat': end,
        'actual_cut_beat': cutoff['beat'] if cutoff is not None else None,
        'actual_leave_beat': leave_beat,
        'mic_segments': [[start, end_beat] for start, end_beat in pairs],
        'actions': _receipts(db, session_id, turn_id, actions),
        'interleaved': True,
    }
