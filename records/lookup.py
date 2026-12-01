from floor.history import round_actions, turn_is_holding
from records.round_report import freeze_round_report
from rounds.interruption import interruption_report_extras
from rounds.lineup import get_turn
from timing.deadline import read_timing


def round_report(db, session_id, turn_id):
    rule = get_turn(db, session_id, turn_id)
    report = freeze_round_report(db, session_id, rule)
    if report is not None:
        return report
    actions = round_actions(db, session_id, turn_id)
    report = {
        'session_id': session_id,
        'turn_id': turn_id,
        'speaker': rule.speaker,
        'position': rule.position,
        'quota': rule.quota,
        'status': 'in_progress',
        'mic_open': turn_is_holding(actions),
        'opening': actions[0].receipt() if actions else None,
        'cutoff': actions[-1].receipt() if actions and actions[-1].kind == 'cut' else None,
        'timing': read_timing(db, session_id, turn_id),
    }
    extras = interruption_report_extras(db, session_id, turn_id)
    if extras is not None:
        report.update(extras)
    return report
