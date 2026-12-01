"""Segment-aware allowance tallying for interrupted rounds.

A round's floor actions alternate between segment starts (``open`` and a
return ``resume``) and segment ends (an actual ``cut`` or the original
``yield``).  Billing beats are the beats strictly after a segment start and
through its end (the end beat itself is billed to that segment).  Beats in
the gaps between segments -- the waiting empty-mic beats and the adjacent
turn's beats -- never enter this turn's quota.
"""
from floor.history import billing_intervals, segment_pairs  # re-exported
from timing.allowance import AllowanceTally, classify_beat

__all__ = ['billing_intervals', 'segment_pairs', 'tally_segments', 'remaining_range']


def tally_segments(quota, intervals, known, *, fallback_through=0):
    """Tally allowance over disjoint billing intervals sharing one quota."""
    beats = []
    charged = possible = 0
    earliest = proven = None
    last = None
    for first, through in intervals:
        for beat in range(first, through + 1):
            kind = classify_beat(known.get(beat, {}))
            beats.append((beat, kind))
            last = beat
            if kind != 'paused':
                possible += 1
                if possible == quota and earliest is None:
                    earliest = beat
            if kind == 'charged':
                charged += 1
                if charged == quota:
                    proven = beat
                    break
        if proven is not None:
            break
    return AllowanceTally(
        quota=quota,
        beats=tuple(beats),
        through_beat=last if last is not None else fallback_through,
        charged=charged,
        possible_charged=possible,
        possible_end_beat=earliest,
        proven_end_beat=proven,
    )


def remaining_range(quota, tally):
    """``{'min': ..., 'max': ...}`` with both bounds floored at zero.

    The lower bound deducts every possibly-chargeable beat (including
    unresolved ones); the upper bound deducts only proven charged beats.
    """
    minimum = max(0, quota - tally.possible_charged)
    maximum = max(0, quota - tally.charged)
    return {'min': minimum, 'max': maximum}
