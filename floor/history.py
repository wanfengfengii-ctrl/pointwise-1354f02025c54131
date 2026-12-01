from dataclasses import asdict, dataclass
import sqlite3


@dataclass(frozen=True)
class MicAction:
    session_id: str
    turn_id: str
    action_id: str
    kind: str
    beat: int
    ordinal: int

    def receipt(self):
        return asdict(self)


_MIC_ACTION_DDL = '''
        CREATE TABLE IF NOT EXISTS mic_actions (
            session_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            action_id TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('open', 'cut', 'yield', 'resume')),
            beat INTEGER NOT NULL CHECK (beat >= 0),
            ordinal INTEGER PRIMARY KEY,
            FOREIGN KEY (session_id, turn_id) REFERENCES turn_rules(session_id, turn_id)
        )
    '''

_MIC_ACTION_REBUILD_DDL = '''
        CREATE TABLE mic_actions_new (
            session_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            action_id TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('open', 'cut', 'yield', 'resume')),
            beat INTEGER NOT NULL CHECK (beat >= 0),
            ordinal INTEGER PRIMARY KEY,
            FOREIGN KEY (session_id, turn_id) REFERENCES turn_rules(session_id, turn_id)
        )
    '''


def create_floor_schema(db):
    db.execute(_MIC_ACTION_DDL)


def migrate_legacy_mic_actions(database):
    """Rebuild a pre-interruption mic_actions table on a private connection.

    The original table only allowed open/cut and carried a per-turn unique
    kind constraint.  The rebuild drops the parent table while child tables
    (e.g. open_requests) still reference it, so foreign-key enforcement is
    disabled on this one migration connection.  The rebuilt table keeps the
    name ``mic_actions`` and the original action identities.
    """
    conn = sqlite3.connect(database, timeout=5)
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'mic_actions'"
        ).fetchone()
        if row is None or "'yield'" in (row[0] or ''):
            return
        conn.execute('PRAGMA foreign_keys = OFF')
        conn.execute(_MIC_ACTION_REBUILD_DDL)
        conn.execute('''
            INSERT INTO mic_actions_new
                (session_id, turn_id, action_id, kind, beat, ordinal)
            SELECT session_id, turn_id, action_id, kind, beat, ordinal
            FROM mic_actions
        ''')
        conn.execute('DROP TABLE mic_actions')
        conn.execute('ALTER TABLE mic_actions_new RENAME TO mic_actions')
        conn.commit()
    finally:
        conn.close()


def write_action(db, session_id, turn_id, kind, beat):
    ordinal, = db.execute('SELECT COALESCE(MAX(ordinal), 0) + 1 FROM mic_actions').fetchone()
    action_id = f'mic-{ordinal}'
    db.execute('''
        INSERT INTO mic_actions (session_id, turn_id, action_id, kind, beat, ordinal)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (session_id, turn_id, action_id, kind, beat, ordinal))
    return MicAction(session_id, turn_id, action_id, kind, beat, ordinal)


def find_action(db, action_id):
    row = db.execute('''
        SELECT session_id, turn_id, action_id, kind, beat, ordinal
        FROM mic_actions WHERE action_id = ?
    ''', (action_id,)).fetchone()
    return MicAction(*row) if row is not None else None


def round_actions(db, session_id, turn_id):
    rows = db.execute('''
        SELECT session_id, turn_id, action_id, kind, beat, ordinal
        FROM mic_actions WHERE session_id = ? AND turn_id = ? ORDER BY ordinal
    ''', (session_id, turn_id))
    return tuple(MicAction(*row) for row in rows)


def turn_is_holding(actions):
    """A turn holds the microphone while its last floor action starts a segment."""
    return bool(actions) and actions[-1].kind in ('open', 'resume')


HOLDING_KINDS = ('open', 'resume')
LEAVE_KINDS = ('yield', 'cut')


def segment_pairs(action_kinds_beats):
    """Return ``(closed_segments, open_start_beat)`` from ordered actions.

    ``closed_segments`` is an ordered list of ``(start_beat, leave_beat)``
    pairs for completed holding intervals; ``open_start_beat`` is the start
    of a segment without a leave action yet, or ``None``.
    """
    segments = []
    start = None
    for kind, beat in action_kinds_beats:
        if kind in HOLDING_KINDS:
            start = beat
        elif kind in LEAVE_KINDS and start is not None:
            segments.append((start, beat))
            start = None
    return segments, start


def billing_intervals(action_kinds_beats, open_through):
    """Ordered disjoint ``(first_billed_beat, last_billed_beat)`` intervals.

    Billing starts on the beat after a segment start and includes the
    segment's leave beat.  An open segment ends at ``open_through``.
    """
    segments, open_start = segment_pairs(action_kinds_beats)
    intervals = [(start + 1, end) for start, end in segments if start + 1 <= end]
    if open_start is not None and open_through is not None and open_start + 1 <= open_through:
        intervals.append((open_start + 1, open_through))
    return intervals


def mic_is_open(db, session_id, turn_id):
    return turn_is_holding(round_actions(db, session_id, turn_id))


def current_holder_turn(db, session_id):
    """Return the turn_id currently holding the session microphone, or None."""
    rows = db.execute('''
        SELECT m.turn_id, m.kind
        FROM mic_actions AS m
        JOIN (
            SELECT turn_id, MAX(ordinal) AS max_ordinal
            FROM mic_actions WHERE session_id = ?
            GROUP BY turn_id
        ) AS last ON last.turn_id = m.turn_id AND last.max_ordinal = m.ordinal
        WHERE m.session_id = ? AND m.kind IN ('open', 'resume')
        ORDER BY m.ordinal
    ''', (session_id, session_id)).fetchall()
    if not rows:
        return None
    # Business invariants guarantee at most one holder; the lowest ordinal is
    # only a deterministic tie-break for unexpected historical states.
    return rows[0][0]
