"""plan_sync: the pure space planner."""
from datetime import date, timedelta

import pytest

from app.services.sync import plan_sync, reserve_bytes

GB = 10 ** 9
D = date(2026, 12, 1)


def d(offset: int) -> date:
    """Night relative to 2026-12-01 (negative = older)."""
    return D + timedelta(days=offset)


def check_invariants(plan, on_drive, candidates):
    assert plan.copy == sorted(plan.copy, reverse=True), "copies are newest first"
    assert plan.prune == sorted(plan.prune), "prunes are oldest first"
    assert set(plan.prune) <= set(on_drive)
    assert set(plan.copy) <= set(candidates)
    if plan.copy and plan.prune:
        assert max(plan.prune) < min(plan.copy), "never prune a night newer than one being copied"


def test_empty_drive_fits_all():
    cands = {d(0): 10 * GB, d(-1): 10 * GB, d(-2): 10 * GB}
    p = plan_sync(100 * GB, 100 * GB, 10, {}, cands)
    assert p.copy == [d(0), d(-1), d(-2)]
    assert p.prune == [] and p.skipped == [] and p.reason == ""
    assert p.reserve == 10 * GB and p.free_after == 70 * GB


def test_nothing_new():
    p = plan_sync(100 * GB, 50 * GB, 10, {d(0): 5 * GB}, {d(0): 5 * GB})
    assert p.copy == [] and p.reason == "nothing new"
    p = plan_sync(100 * GB, 50 * GB, 10, {}, {})
    assert p.reason == "nothing new"


def test_fits_partially_without_pruning_stops_at_first_misfit():
    # 0 and -1 fit (70 GB used), -2 needs 35 with only 30 free and a 10 GB reserve
    cands = {d(0): 35 * GB, d(-1): 35 * GB, d(-2): 35 * GB, d(-3): 1 * GB}
    p = plan_sync(100 * GB, 100 * GB, 10, {}, cands)
    assert p.copy == [d(0), d(-1)]
    assert [n for n, _ in p.skipped] == [d(-2), d(-3)]
    assert "no space" in p.skipped[0][1]
    assert "not attempted" in p.skipped[1][1], "older nights are not squeezed in after a misfit"
    assert p.reason.startswith("no space for 2026-11-29")


def test_needs_pruning_oldest_first():
    on = {d(-5): 20 * GB, d(-4): 20 * GB, d(-3): 20 * GB}
    p = plan_sync(100 * GB, 30 * GB, 10, on, {d(0): 25 * GB})
    assert p.copy == [d(0)] and p.prune == [d(-5)]
    assert p.free_after == 25 * GB
    check_invariants(p, on, {d(0): 1})


def test_prunes_accumulate_over_several_new_nights():
    on = {d(-3): 20 * GB, d(-2): 20 * GB}
    cands = {d(0): 25 * GB, d(-1): 25 * GB}
    p = plan_sync(100 * GB, 50 * GB, 10, on, cands)
    assert p.copy == [d(0), d(-1)] and p.prune == [d(-3)]
    check_invariants(p, on, cands)


def test_never_prunes_newer_than_copied():
    # An old back-filled night must not push out the newer night on the drive.
    on = {d(0): 70 * GB}
    p = plan_sync(100 * GB, 20 * GB, 10, on, {d(-10): 30 * GB})
    assert p.copy == [] and p.prune == []
    assert p.skipped and "no space" in p.skipped[0][1]


def test_prune_attempts_are_undone_when_still_no_fit():
    on = {d(-3): 5 * GB, d(1): 60 * GB}         # only 5 GB is older than the candidate
    p = plan_sync(100 * GB, 25 * GB, 10, on, {d(0): 30 * GB})
    assert p.copy == [] and p.prune == [], "pointless deletions are not planned"


def test_stops_when_older_candidate_would_need_newer_prunes():
    on = {d(-10): 40 * GB, d(-4): 40 * GB}
    cands = {d(0): 40 * GB, d(-6): 40 * GB}
    p = plan_sync(100 * GB, 20 * GB, 10, on, cands)
    # d(0) prunes d(-10) then d(-4); d(-6) would only fit as an older night than a pruned one.
    assert p.copy == [d(0)]
    assert d(-6) not in p.copy
    check_invariants(p, on, cands)


def test_corrupt_night_replaced_frees_its_bytes():
    on = {d(-1): 40 * GB}
    cands = {d(0): 30 * GB}
    p = plan_sync(100 * GB, 15 * GB, 10, on, cands, discard={d(0): 30 * GB})
    assert p.copy == [d(0)] and p.discard == [d(0)] and p.prune == []
    assert p.free_after == 15 * GB


def test_bad_copy_not_recopied_is_prunable_like_any_other():
    on = {d(-9): 30 * GB, d(-1): 20 * GB}          # d(-9) is a corrupt copy no longer on headset
    p = plan_sync(100 * GB, 20 * GB, 10, on, {d(0): 30 * GB}, discard={})
    assert p.prune == [d(-9)] and p.copy == [d(0)] and p.discard == []


def test_too_big_for_drive():
    cands = {d(0): 95 * GB, d(-1): 5 * GB}
    p = plan_sync(100 * GB, 100 * GB, 10, {}, cands)
    assert p.copy == []
    assert "larger" in p.skipped[0][1]
    assert p.skipped[1][0] == d(-1) and "not attempted" in p.skipped[1][1]


def test_too_big_never_prunes():
    on = {d(-2): 50 * GB}
    p = plan_sync(100 * GB, 50 * GB, 10, on, {d(0): 91 * GB})
    assert p.copy == [] and p.prune == []


def test_reserve_zero_fills_drive_exactly():
    p = plan_sync(100, 100, 0, {}, {d(0): 60, d(-1): 40, d(-2): 1})
    assert p.reserve == 0
    assert p.copy == [d(0), d(-1)] and p.free_after == 0
    assert p.skipped[0][0] == d(-2)


def test_reserve_fifty_percent():
    on = {d(-3): 30, d(-2): 10}
    p = plan_sync(100, 60, 50, on, {d(0): 30})
    # need free - 30 >= 50 → must free 20 more → prune d(-3) (30) → 90-30 = 60 ≥ 50
    assert p.reserve == 50 and p.copy == [d(0)] and p.prune == [d(-3)] and p.free_after == 60
    p = plan_sync(100, 100, 50, {}, {d(0): 51})
    assert p.copy == [] and "larger" in p.skipped[0][1]


def test_candidates_already_on_drive_are_ignored():
    on = {d(-1): 10 * GB}
    p = plan_sync(100 * GB, 80 * GB, 10, on, {d(0): 10 * GB, d(-1): 10 * GB})
    assert p.copy == [d(0)]


@pytest.mark.parametrize("total,pct,expected", [
    (1001, 10, 101), (1000, 10, 100), (0, 10, 0), (100, 0, 0), (100, 50, 50), (1001, 12.5, 126),
])
def test_reserve_bytes(total, pct, expected):
    assert reserve_bytes(total, pct) == expected


def test_randomized_invariants():
    import random
    rng = random.Random(321)
    for _ in range(400):
        total = rng.randint(50, 500)
        on = {d(-rng.randint(1, 40)): rng.randint(1, 60) for _ in range(rng.randint(0, 6))}
        used = sum(on.values())
        if used > total:
            continue
        cands = {d(-rng.randint(-3, 40)): rng.randint(1, 80) for _ in range(rng.randint(0, 6))}
        pct = rng.choice([0, 10, 25, 50])
        p = plan_sync(total, total - used, pct, on, cands)
        check_invariants(p, on, cands)
        freed = sum(on[n] for n in p.prune)
        need = sum(cands[n] for n in p.copy)
        assert p.free_after == total - used + freed - need
        if p.copy:
            assert p.free_after >= p.reserve
        if p.skipped:
            assert all(c > p.skipped[0][0] for c in p.copy), \
                "copied nights are all newer than the first skipped one"
