"""Historical causal research semantics, shared without script imports."""
from bisect import bisect_right
from ..features import SECOND


def cross_at(rows, times, at):
    j = bisect_right(times, at) - 1
    if j < 0:
        return None
    r = rows[j]
    return r if 0 <= at - r[0] <= 2 * SECOND and 0 <= at - r[1] <= 2 * SECOND else None


def book_at(rows, times, at):
    j = bisect_right(times, at) - 1
    if j < 0:
        return None
    r = rows[j]
    # Reject future source clocks as well as stale received/source timestamps.
    if not (0 <= at - r['received_us'] <= 2 * SECOND and 0 <= at - r['source_us'] <= 2 * SECOND):
        return None
    return r if r['best_ask'] is not None else None
