"""Checks on the kit's own arithmetic. Run: python -m pytest crash_test/test_kit.py"""
import pytest

from crash_test.repeat import overlapped, wilson


def test_wilson_matches_known_values():
    lo, hi = wilson(0, 30)
    assert lo == 0 and hi == pytest.approx(0.1135, abs=1e-3)
    lo, hi = wilson(30, 30)
    assert lo == pytest.approx(0.8865, abs=1e-3) and hi == 1
    lo, hi = wilson(5, 10)
    assert (lo, hi) == (pytest.approx(0.2366, abs=1e-3), pytest.approx(0.7634, abs=1e-3))


def test_overlap_needs_the_first_run_to_survive_the_second_start():
    def ev(event, pid, t):
        return {"event": event, "pid": pid, "t": t}
    killed_then_rerun = [ev("start", 1, 0), ev("start", 2, 5), ev("finish", 2, 8)]
    two_at_once = [ev("start", 1, 0), ev("start", 2, 5), ev("finish", 1, 6), ev("finish", 2, 8)]
    assert not overlapped(killed_then_rerun)
    assert overlapped(two_at_once)
