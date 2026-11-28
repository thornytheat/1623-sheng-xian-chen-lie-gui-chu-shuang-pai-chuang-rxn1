from collections import defaultdict
from dataclasses import replace

from ..cabinet_telemetry.service import known_labels
from ..recovery_neighbors.service import score
from ..settings import (
    GROUPS,
    METRIC_LABEL,
    ONTIME_SHARE,
    REPLAY_MIN_RECEIPTS,
    TARGET,
    UPPER_COVERAGE,
)
from .contracts import Assessment, Folds, Paired, ScoreCard
from .evaluation import (
    apply_calibration,
    calibrate,
    evaluate,
    survival_quantile,
)


def split(as_of):
    return Folds(as_of - 63, as_of - 34, as_of - 11, as_of)


def paired(signals, intake, after, before, reference_day, model):
    labels = known_labels(intake, reference_day)
    return [
        Paired(
            item.record.case_id,
            item.record.group,
            labels[item.record.case_id].value,
            score(model, item),
            score(model, item, baseline=True),
            labels[item.record.case_id].occurred,
        )
        for item in signals
        if after <= item.record.day < before
        and item.record.arrived <= reference_day
        and item.record.case_id in labels
    ]


def backcheck(signals, intake, bounds, model):
    calibration = paired(
        signals,
        intake,
        bounds.train_before,
        bounds.calibrate_before,
        bounds.calibrate_before - 1,
        model,
    )
    holdout = paired(
        signals,
        intake,
        bounds.calibrate_before,
        bounds.validate_before,
        bounds.snapshot - 1,
        model,
    )
    steps = calibrate(calibration, model.incumbent)
    evidence = [
        replace(row, predicted=apply_calibration(row.predicted, steps))
        for row in holdout
    ]
    # 上界余量取校准段残差的删失生存分位：已复温回执按真实差值计，
    # 未复温回执只给出已观察到的差值并标记为删失，既不留短也不整笔丢弃。
    radius = (
        None
        if TARGET in {"binary", "anomaly"} or len(calibration) < 16
        else max(
            0.0,
            survival_quantile(
                [(row.actual - row.predicted, row.occurred) for row in calibration],
                UPPER_COVERAGE,
            ),
        )
    )
    overall = evaluate(evidence, radius)
    loss, benchmark = overall["loss"], overall["reference_loss"]
    if TARGET == "anomaly":
        rank = overall["auc"]
        passed = rank is not None and rank >= 0.48
    else:
        passed = (
            loss is not None
            and benchmark is not None
            and loss <= 1.25 * benchmark + 0.05
        )
    grouped = defaultdict(list)
    for row in evidence:
        grouped[row.group].append(row)
    groups = {k: evaluate(rows, radius) for k, rows in sorted(grouped.items())}
    group_passed = {}
    group_reasons = {}
    for name in GROUPS:
        rows, stats = grouped.get(name, []), groups.get(name)
        reasons = []
        if len(rows) < REPLAY_MIN_RECEIPTS:
            reasons.append("REPLAY_TOO_THIN")
        if stats is None or stats["on_time_share"] is None:
            reasons.append("REPLAY_TOO_THIN")
        elif stats["on_time_share"] < ONTIME_SHARE:
            reasons.append("ONTIME_SHARE_LOW")
        group_reasons[name] = tuple(reasons)
        group_passed[name] = not reasons
    # 没有独立回放的具体业务组按「不足十六份」转人工。
    for name in sorted(set(grouped) - set(GROUPS)):
        group_reasons[name] = ("REPLAY_TOO_THIN",)
        group_passed[name] = False
    report = {
        "metric": METRIC_LABEL,
        "overall": overall,
        "groups": groups,
        "group_gate": {
            "minimum_receipts": REPLAY_MIN_RECEIPTS,
            "minimum_on_time_share": ONTIME_SHARE,
            "passed": group_passed,
            "reasons": group_reasons,
        },
        "calibration_cases": len(calibration),
        "holdout_cases": len(holdout),
        "holdout_days": [bounds.calibrate_before, bounds.validate_before - 1],
        "label_cutoffs": [
            bounds.train_before - 1,
            bounds.calibrate_before - 1,
            bounds.snapshot - 1,
        ],
        "fold_start": [
            bounds.train_before,
            bounds.calibrate_before,
            bounds.validate_before,
        ],
        "calibration_points": len(steps),
        "interval_radius": radius,
    }
    gate = (
        passed
        and model.state is not None
        and len(calibration) >= 16
        and overall["observed_support"] >= 16
    )
    return Assessment(
        steps, radius, gate, report, group_passed, group_reasons
    )


def score_card(model, assessment, signal):
    estimate = apply_calibration(score(model, signal), assessment.calibration)
    prior = score(model, signal, baseline=True)
    lower = (
        max(0.0, estimate - assessment.radius)
        if assessment.radius is not None
        else None
    )
    upper = estimate + assessment.radius if assessment.radius is not None else None
    return ScoreCard(signal, estimate, prior, lower, upper)
