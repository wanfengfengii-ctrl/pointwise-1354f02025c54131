"""Adjacent-turn interleaving (/interrupt_round) and return (/resume_interrupted).

A session may interleave exactly one adjacent pair at a sealed clock beat:
the still-holding, not-yet-proven-exhausted 甲 turn yields the microphone
with a ``yield`` action, and the immediately following unopened 乙 turn opens
with an ``open`` action on the same beat.  The yield beat is billed to 甲;
billing for a segment starts on the beat after its start action.

After 乙 has actually cut under the original flow and the published unified
resume threshold is met, 甲 returns through /resume_interrupted with a
``resume`` action on the current beat.  Late evidence that proves 甲
exhausted already at the yield beat settles the turn on the original yield
without adding any cut action.
"""
import json
import os

from floor.history import (
    billing_intervals,
    current_holder_turn,
    round_actions,
    turn_is_holding,
    write_action,
)
from floor.receipts import first_action_receipt
from rounds.lineup import get_turn
from rounds.rules import BusinessError, require_text
from timing.clock import current_beat
from timing.coverage import known_beats
from timing.deadline import read_timing
from timing.segments import remaining_range, tally_segments

POLICIES = ('guaranteed', 'exact')
DEFAULT_POLICY = 'guaranteed'

# Resume states published on the in-progress round report.
STATE_TODO = 'todo'
STATE_AVAILABLE = 'available'
STATE_RETURNED = 'returned'
STATE_DISQUALIFIED = 'disqualified'


def current_policy():
    """The one unified threshold published for the whole service."""
    policy = os.environ.get('POINTWISE_RESUME_POLICY', DEFAULT_POLICY).strip().lower()
    return policy if policy in POLICIES else DEFAULT_POLICY


def create_interruption_schema(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS interrupt_requests (
            session_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            next_turn_id TEXT NOT NULL,
            response TEXT NOT NULL,
            PRIMARY KEY (session_id, request_id),
            FOREIGN KEY (session_id, turn_id) REFERENCES turn_rules(session_id, turn_id),
            FOREIGN KEY (session_id, next_turn_id) REFERENCES turn_rules(session_id, turn_id)
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS interruptions (
            session_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
            request_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            next_turn_id TEXT NOT NULL,
            yield_action_id TEXT NOT NULL UNIQUE,
            open_action_id TEXT NOT NULL UNIQUE,
            beat INTEGER NOT NULL CHECK (beat >= 0),
            FOREIGN KEY (session_id, turn_id) REFERENCES turn_rules(session_id, turn_id),
            FOREIGN KEY (session_id, next_turn_id) REFERENCES turn_rules(session_id, turn_id),
            FOREIGN KEY (yield_action_id) REFERENCES mic_actions(action_id),
            FOREIGN KEY (open_action_id) REFERENCES mic_actions(action_id)
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS resume_requests (
            session_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            response TEXT NOT NULL,
            PRIMARY KEY (session_id, request_id),
            FOREIGN KEY (session_id, turn_id) REFERENCES turn_rules(session_id, turn_id)
        )
    ''')


def _load_json(payload):
    return json.loads(payload) if payload is not None else None


def get_interrupt_request(db, session_id, request_id):
    row = db.execute('''
        SELECT turn_id, next_turn_id, response FROM interrupt_requests
        WHERE session_id = ? AND request_id = ?
    ''', (session_id, request_id)).fetchone()
    if row is None:
        return None
    return {'turn_id': row[0], 'next_turn_id': row[1], 'response': _load_json(row[2])}


def get_resume_request(db, session_id, request_id):
    row = db.execute('''
        SELECT turn_id, response FROM resume_requests
        WHERE session_id = ? AND request_id = ?
    ''', (session_id, request_id)).fetchone()
    if row is None:
        return None
    return {'turn_id': row[0], 'response': _load_json(row[1])}


def get_interruption(db, session_id):
    row = db.execute('''
        SELECT session_id, request_id, turn_id, next_turn_id,
               yield_action_id, open_action_id, beat
        FROM interruptions WHERE session_id = ?
    ''', (session_id,)).fetchone()
    if row is None:
        return None
    keys = ('session_id', 'request_id', 'turn_id', 'next_turn_id',
            'yield_action_id', 'open_action_id', 'beat')
    return dict(zip(keys, row))


def _clock_state(db, session_id):
    row = db.execute(
        'SELECT beat, sealed FROM session_clock WHERE session_id = ?',
        (session_id,),
    ).fetchone()
    if row is None:
        return 0, True
    return row[0], bool(row[1])


def turn_tally(db, session_id, turn_id, rule, *, open_through=None):
    """Segment-aware tally of every billed beat of one turn's segments."""
    actions = round_actions(db, session_id, turn_id)
    if open_through is None:
        open_through = current_beat(db, session_id)
    intervals = billing_intervals([(action.kind, action.beat) for action in actions], open_through)
    known = {}
    if intervals:
        first = min(first_beat for first_beat, _ in intervals)
        through = max(last_beat for _, last_beat in intervals)
        known = known_beats(db, session_id, turn_id, first=first, through=through)
    fallback = actions[0].beat if actions else 0
    tally = tally_segments(rule.quota, intervals, known, fallback_through=fallback)
    return actions, intervals, tally


def evaluate_return(db, session_id, turn_id):
    """Current return state for 甲's interrupted turn.

    Returns ``None`` when the turn is not the 甲 side of a recorded
    interleaving, otherwise a dict with ``state``, optional ``reason``,
    ``remaining`` and the published ``policy``.
    """
    inter = get_interruption(db, session_id)
    if inter is None or inter['turn_id'] != turn_id:
        return None
    rule = get_turn(db, session_id, turn_id)
    actions, _, tally = turn_tally(db, session_id, turn_id, rule)
    remaining = remaining_range(rule.quota, tally)
    policy = current_policy()

    if any(action.kind == 'resume' for action in actions):
        state, reason = STATE_RETURNED, None
    elif tally.proven_end_beat is not None:
        state, reason = STATE_DISQUALIFIED, 'jia_proven_exhausted_at_yield'
    elif first_action_receipt(db, session_id, inter['next_turn_id'], 'cut') is None:
        state, reason = STATE_TODO, 'next_turn_not_actually_cut'
    elif policy == 'guaranteed':
        if remaining['min'] > 0:
            state, reason = STATE_AVAILABLE, None
        else:
            state, reason = STATE_TODO, 'balance_lower_bound_not_positive'
    else:
        accurate = tally.possible_charged == tally.charged
        if accurate and remaining['max'] > 0:
            state, reason = STATE_AVAILABLE, None
        elif not accurate:
            state, reason = STATE_TODO, 'balance_evidence_not_confirmed'
        else:
            state, reason = STATE_DISQUALIFIED, 'balance_fully_used'
    return {'state': state, 'reason': reason, 'remaining': remaining,
            'policy': policy, 'interruption': inter}


def interruption_report_extras(db, session_id, turn_id):
    evaluation = evaluate_return(db, session_id, turn_id)
    if evaluation is None:
        return None
    return {
        'active_turn_id': current_holder_turn(db, session_id),
        'remaining': evaluation['remaining'],
        'resume_policy': evaluation['policy'],
        'resume_state': evaluation['state'],
    }


def assert_downstream_openable(db, session_id, rule):
    """Gate /open_round for rounds after an interleaved pair.

    The pair's own turns are handled by their action gates.  Any later
    registered round may only open once 乙 has actually cut and 甲 has
    settled its quota attribution (the original yield or a later cut).
    """
    inter = get_interruption(db, session_id)
    if inter is None:
        return
    jia = get_turn(db, session_id, inter['turn_id'])
    if rule.position <= jia.position + 1:
        return
    if first_action_receipt(db, session_id, inter['next_turn_id'], 'cut') is None:
        raise BusinessError(
            'interruption_next_not_cut',
            'the interleaved adjacent turn has not actually cut yet',
            409,
        )
    timing = read_timing(db, session_id, inter['turn_id'])
    settled = (
        timing is not None
        and timing.get('status') == 'final'
        and timing.get('business_end_beat') is not None
    )
    if not settled:
        raise BusinessError(
            'interruption_unsettled',
            'the yielded turn has not settled its business exhaustion beat',
            409,
        )


def interrupt_round(db, session_id, turn_id, next_turn_id, request_id):
    require_text(request_id, 'request_id')
    original = get_interrupt_request(db, session_id, request_id)
    if original is not None:
        if original['turn_id'] != turn_id or original['next_turn_id'] != next_turn_id:
            raise BusinessError(
                'interrupt_conflict',
                'request_id was already completed with different parameters',
                409,
            )
        return original['response']

    if get_interruption(db, session_id) is not None:
        raise BusinessError(
            'interrupt_already_recorded',
            'each session may perform at most one adjacent-round interleaving',
            409,
        )

    jia = get_turn(db, session_id, turn_id)
    yi = get_turn(db, session_id, next_turn_id)
    if yi.position != jia.position + 1:
        raise BusinessError(
            'not_adjacent_turn',
            'next_turn_id must be the registered turn immediately after turn_id',
            409,
        )

    beat, sealed = _clock_state(db, session_id)
    if not sealed:
        raise BusinessError(
            'beat_not_sealed',
            'interrupt_round requires the current clock beat to be sealed',
            409,
        )

    jia_actions = round_actions(db, session_id, turn_id)
    if not jia_actions or jia_actions[0].kind != 'open':
        raise BusinessError('turn_not_opened', 'the yielding turn has no first opening', 409)
    if not turn_is_holding(jia_actions):
        raise BusinessError('mic_not_held', 'the yielding turn is not holding the microphone', 409)

    _, _, jia_tally = turn_tally(db, session_id, turn_id, jia, open_through=beat)
    if jia_tally.proven_end_beat is not None:
        raise BusinessError(
            'already_exhausted',
            'the yielding turn is already proven exhausted by delivered facts',
            409,
        )

    if round_actions(db, session_id, next_turn_id):
        raise BusinessError(
            'next_turn_already_opened',
            'the adjacent next turn already has a first opening',
            409,
        )

    # Real order matters: 甲's yield is written before 乙's opening even
    # though both take effect on the same sealed clock beat.
    yield_action = write_action(db, session_id, turn_id, 'yield', beat)
    opening_action = write_action(db, session_id, next_turn_id, 'open', beat)

    response = {
        'request_id': request_id,
        'yield': yield_action.receipt(),
        'opening': opening_action.receipt(),
    }
    db.execute('''
        INSERT INTO interruptions
            (session_id, request_id, turn_id, next_turn_id,
             yield_action_id, open_action_id, beat)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (session_id, request_id, turn_id, next_turn_id,
          yield_action.action_id, opening_action.action_id, beat))
    db.execute('''
        INSERT INTO interrupt_requests (session_id, request_id, turn_id, next_turn_id, response)
        VALUES (?, ?, ?, ?, ?)
    ''', (session_id, request_id, turn_id, next_turn_id,
          json.dumps(response, ensure_ascii=False, separators=(',', ':'))))
    return response


def resume_interrupted(db, session_id, turn_id, request_id):
    require_text(request_id, 'request_id')
    original = get_resume_request(db, session_id, request_id)
    if original is not None:
        if original['turn_id'] != turn_id:
            raise BusinessError(
                'resume_conflict',
                'request_id was already completed for a different turn',
                409,
            )
        return original['response']

    get_turn(db, session_id, turn_id)
    evaluation = evaluate_return(db, session_id, turn_id)
    if evaluation is None:
        raise BusinessError(
            'no_interruption',
            'the turn has no recorded interleaving to return from',
            409,
        )

    if evaluation['state'] == STATE_DISQUALIFIED:
        raise BusinessError(
            'resume_exhausted',
            f'甲 is disqualified from returning: {evaluation["reason"]}',
            409,
        )
    if evaluation['state'] != STATE_AVAILABLE:
        reason = evaluation['reason'] or 'resume_not_available'
        raise BusinessError(
            'resume_pending',
            f'return is temporarily blocked: {reason}',
            202,
            extra={'reason': reason, 'resume_state': evaluation['state'],
                   'remaining': evaluation['remaining'],
                   'resume_policy': evaluation['policy']},
        )

    beat = current_beat(db, session_id)
    resume_action = write_action(db, session_id, turn_id, 'resume', beat)
    response = {'request_id': request_id, 'resume': resume_action.receipt()}
    db.execute('''
        INSERT INTO resume_requests (session_id, request_id, turn_id, response)
        VALUES (?, ?, ?, ?)
    ''', (session_id, request_id, turn_id,
          json.dumps(response, ensure_ascii=False, separators=(',', ':'))))
    return response
