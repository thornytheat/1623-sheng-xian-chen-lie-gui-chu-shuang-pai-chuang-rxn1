from dataclasses import replace
from math import ceil

from frostslot.cabinet_telemetry.contracts import Observation
from frostslot.cabinet_telemetry.service import known_labels, stage
from frostslot.coil_condition.contracts import Signal
from frostslot.fridge_replay.contracts import Paired, ScoreCard
from frostslot.fridge_replay.evaluation import evaluate, survival_quantile
from frostslot.settings import (
    CLOCK_MINUTES,
    FIELD_BOUNDS,
    ONTIME_SHARE,
    REPLAY_MIN_RECEIPTS,
)
from frostslot.store_regimes.contracts import Check, DriftReport, Gate
from frostslot.store_regimes.service import decide
from frostslot.trade_windows.contracts import Request
from frostslot.trade_windows.domain import grid_units, project_request
from frostslot.trade_windows.service import allocate_requests


def test_censored_receipts_raise_the_bound_without_being_counted_as_events():
    # 已复温回执 20/30/40；一条未复温回执已经超过这些分钟数（100 分钟仍未复温）。
    observed = [(20, True), (30, True), (40, True), (100, False)]
    bound = survival_quantile(observed, 0.9)
    # 上界必须覆盖这条仍未复温的单，而不是被「尚未复温」排到 40。
    assert bound >= 100
    # 只保留已复温回执会低估上界，正是要避免的排短。
    naive = survival_quantile([(t, True) for t, seen in observed if seen], 0.9)
    assert bound > naive


def test_censored_samples_are_kept_not_dropped():
    # 五条已复温 + 五条仍未复温：整笔丢弃会改变分布，应保留其观察时点。
    observed = [
        (10, True), (20, True), (30, True), (40, True), (50, True),
        (60, False), (70, False), (80, False), (90, False), (95, False),
    ]
    bound = survival_quantile(observed, 0.9)
    kept = survival_quantile([(t, seen) for t, seen in observed], 0.9)
    dropped = survival_quantile([(t, True) for t, seen in observed if seen], 0.9)
    assert kept == bound
    assert bound >= dropped


def test_all_censored_uses_observed_maximum_as_lower_bound():
    assert survival_quantile([(12, False), (25, False)], 0.9) == 25
    assert survival_quantile([], 0.9) is None


def test_overtime_counts_past_bound_even_when_not_recovered_and_pending_is_not_on_time():
    # 上界 = predicted + radius。A 已复温准时；B 已复温超时；
    # C 未复温但已越过上界，算超时；D 未复温且未越界，既非准时也非超时。
    rows = [
        Paired("A", "g", 50, 40, 40, True),
        Paired("B", "g", 70, 40, 40, True),
        Paired("C", "g", 65, 40, 40, False),
        Paired("D", "g", 45, 40, 40, False),
    ]
    stats = evaluate(rows, 20)
    assert stats["on_time"] == 1
    assert stats["overtime"] == 2
    assert stats["pending"] == 1
    assert stats["censored"] == 2


def test_thin_group_replay_forces_manual_and_never_spends():
    report = DriftReport(
        groups={
            "商场负一层": replace(
                _group("商场负一层"), status="STABLE", reference=20, live=20
            )
        },
        assessed=20,
        blocked=0,
    )
    signal = _signal("商场负一层")
    # 回放少于十六份：转人工。
    thin = decide(
        signal, report, True, [], {"商场负一层": False}, {"商场负一层": ("REPLAY_TOO_THIN",)}
    )
    assert not thin.allowed and thin.source == "incumbent"
    assert "REPLAY_TOO_THIN" in thin.reasons
    # 回放不足或准时占比不达标时，人工单不占工位。
    request = Request(
        "A", "商场负一层", 12, 36, "商场负一层", 3, 50, None, None, 9,
        thin.source, "manual", "TRUST_REVIEW", thin.reasons, "预约除霜与复温",
    )
    batch = allocate_requests([request], 14)
    assert batch.used == 0 and batch.decisions[0].status == "manual"


def test_thresholds_match_the_handover_rule():
    assert REPLAY_MIN_RECEIPTS == 16
    assert ONTIME_SHARE == 0.9


def test_upper_bound_is_folded_up_to_whole_clock_cells():
    assert grid_units(0.1) == 1
    assert grid_units(CLOCK_MINUTES) == 1
    assert grid_units(CLOCK_MINUTES + 0.1) == 2
    assert grid_units(3 * CLOCK_MINUTES) == 3


def test_ticket_whose_folded_bound_does_not_fit_window_is_not_scheduled():
    allowed = _gate(True)
    roomy_signal = _signal("商场负一层", idle_window=90.0, occupancy=20.0)
    roomy = project_request(_card(roomy_signal, upper=75.0), allowed)
    assert roomy.units == ceil(75.0 / CLOCK_MINUTES)
    assert roomy.status == "candidate"

    tight_signal = _signal("商场负一层", idle_window=30.0, occupancy=20.0)
    tight = project_request(_card(tight_signal, upper=75.0), allowed)
    assert tight.status == "held" and tight.reason == "WINDOW_TOO_SHORT"


def test_late_receipt_does_not_backfill_frozen_replay(observation):
    case = observation["case_id"]
    packet = {
        "observations": [observation],
        "outcomes": [
            {"case_id": case, "available": 23, "value": 40, "occurred": True},
        ],
    }
    frozen = stage(packet, 24)
    late = stage(
        {
            **packet,
            "outcomes": packet["outcomes"]
            + [{"case_id": case, "available": 25, "value": 90, "occurred": True}],
        },
        24,
    )
    # 冻结后晚到的回执不能回填更早的快照标签。
    assert known_labels(frozen, 23)[case].value == 40
    assert known_labels(late, 23)[case].value == 40
    assert known_labels(late, 24)[case].value == 40


# ---- helpers -------------------------------------------------------------

def _group(name):
    return Check(name, "STABLE", 20, 20, None, None, 0.0, {}, {})


def _signal(group, idle_window=None, occupancy=None):
    reported = {key: (lo + hi) / 2 for key, (lo, hi) in FIELD_BOUNDS.items()}
    if idle_window is not None:
        reported["idle_window"] = idle_window
    if occupancy is not None:
        reported["occupancy"] = occupancy
    record = Observation("A", group, 130, 130, 1, 40, reported)
    vector = (1.0, 1.0, 1.0, 1.0)
    return Signal(record, vector, vector, (), group)


def _card(signal, upper=75.0):
    return ScoreCard(signal=signal, estimate=60.0, prior=50.0, lower=40.0, upper=upper)


def _gate(allowed):
    return Gate(
        allowed,
        () if allowed else ("BACKTEST_GATE",),
        "trained" if allowed else "incumbent",
    )
