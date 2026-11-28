from bisect import bisect_left
from itertools import groupby
from math import ceil, log
from statistics import mean

from ..settings import TARGET


def percentile(values, coverage):
    ordered = sorted(values)
    if not ordered:
        return None
    rank = min(len(ordered), max(1, ceil((len(ordered) + 1) * coverage)))
    return ordered[rank - 1]


def survival_quantile(samples, coverage):
    """右删失样本的生存分位数（Kaplan–Meier）。

    ``samples`` 为 ``(time, observed)``：回执已复温用真实耗时，仍未复温的
    回执只给出已观察分钟数并标记为删失。这样既不会把「尚未复温」当成实际
    耗时排短，也不会整笔丢弃而让样本分布偏移。
    """
    data = sorted((float(time), bool(observed)) for time, observed in samples)
    if not data:
        return None
    survival = 1.0
    for moment in sorted({time for time, _ in data}):
        at_risk = sum(1 for time, _ in data if time >= moment)
        events = sum(1 for time, seen in data if time == moment and seen)
        if events:
            survival *= 1 - events / at_risk
        if survival <= 1 - coverage + 1e-12:
            return moment
    # 删失过多、生存曲线未降到目标覆盖时，用观察到的最大分钟数兜底。
    return data[-1][0]


def primary_loss(actual, predicted):
    return abs(actual - predicted)


def calibrate(records, prior):
    if (
        TARGET != "binary"
        or len(records) < 32
        or len({row.actual for row in records}) < 2
    ):
        return ()
    # 合并相邻反序概率区间，先按原始打分聚合再给局部基率小样本收缩。
    pools = []
    for prob, group in groupby(
        sorted(records, key=lambda row: row.predicted), key=lambda row: row.predicted
    ):
        entries = list(group)
        shrink = 0.65
        pools.append(
            [
                prob,
                sum(row.actual for row in entries) + shrink * prior,
                len(entries) + shrink,
            ]
        )
        while (
            len(pools) > 1 and pools[-2][1] * pools[-1][2] > pools[-1][1] * pools[-2][2]
        ):
            edge, yes, weight = pools.pop()
            lower = pools[-1]
            lower[:] = [edge, lower[1] + yes, lower[2] + weight]
    return tuple(
        (edge, min(0.995, max(0.005, yes / weight))) for edge, yes, weight in pools
    )


def apply_calibration(prediction, steps):
    if not steps:
        return prediction
    index = bisect_left([edge for edge, _ in steps], prediction)
    return steps[min(index, len(steps) - 1)][1]


def reliability(records, *, baseline=False):
    levels = [[0, 0.0, 0.0] for _ in range(5)]
    for row in records:
        prob = row.incumbent if baseline else row.predicted
        count = levels[min(4, max(0, int(prob * 5)))]
        count[0] += 1
        count[1] += prob
        count[2] += row.actual
    return [
        {
            "from": i / 5,
            "until": (i + 1) / 5,
            "count": count,
            "mean_score": estimate / count if count else None,
            "event_rate": hits / count if count else None,
        }
        for i, (count, estimate, hits) in enumerate(levels)
    ]


def paired_auc(rows, *, baseline=False):
    if not rows:
        return None
    prior_neg = 0
    gain = 0.0
    positives = sum(row.actual == 1 for row in rows)
    negatives = len(rows) - positives
    if not positives or not negatives:
        return None
    key = (lambda row: row.incumbent) if baseline else (lambda row: row.predicted)
    for _, tied in groupby(sorted(rows, key=key), key=key):
        rows_at_score = tuple(tied)
        pos = sum(row.actual == 1 for row in rows_at_score)
        neg = len(rows_at_score) - pos
        gain += pos * (prior_neg + neg / 2)
        prior_neg += neg
    return gain / (positives * negatives)


def censored_order(rows, *, baseline=False):
    pairs = 0
    correct = 0.0
    for ended in rows:
        if not ended.occurred:
            continue
        p = ended.incumbent if baseline else ended.predicted
        for later in rows:
            if later.actual <= ended.actual:
                continue
            other = later.incumbent if baseline else later.predicted
            pairs += 1
            correct += 1 if p < other else 0.5 if p == other else 0
    return correct / pairs if pairs else None


def evaluate(rows, radius):
    observed = [row for row in rows if row.occurred]
    actual = [row.actual for row in observed]
    losses = [primary_loss(row.actual, row.predicted) for row in observed]
    control = [primary_loss(row.actual, row.incumbent) for row in observed]
    result = {
        "support": len(rows),
        "observed_support": len(observed),
        "loss": mean(losses) if losses else None,
        "reference_loss": mean(control) if control else None,
        "average_actual": mean(actual) if actual else None,
        "mean_bias": mean(row.predicted - row.actual for row in observed)
        if observed
        else None,
    }
    if TARGET in {"binary", "anomaly"}:
        result.update(
            auc=paired_auc(observed),
            reference_auc=paired_auc(observed, baseline=True),
            reliability=reliability(observed),
        )
    elif TARGET == "censored":
        bound = None if radius is None else [row.predicted + radius for row in rows]
        if bound is None:
            on_time = overtime = None
        else:
            # 超过上界即超时，无论回执是否已复温；未复温但未越界的单仍待定，
            # 既不算准时也不计超时。
            overtime = sum(
                1 for row, limit in zip(rows, bound) if row.actual > limit
            )
            on_time = sum(
                1
                for row, limit in zip(rows, bound)
                if row.occurred and row.actual <= limit
            )
        result.update(
            concordance=censored_order(rows),
            reference_concordance=censored_order(rows, baseline=True),
            censored=len(rows) - len(observed),
            on_time=on_time,
            overtime=overtime,
            pending=None
            if on_time is None
            else len(rows) - on_time - overtime,
            on_time_share=on_time / len(rows) if on_time is not None and rows else None,
            overtime_share=overtime / len(rows)
            if overtime is not None and rows
            else None,
        )
    if radius is not None and observed:
        result["interval_coverage"] = sum(
            abs(row.actual - row.predicted) <= radius for row in observed
        ) / len(observed)
    return result
