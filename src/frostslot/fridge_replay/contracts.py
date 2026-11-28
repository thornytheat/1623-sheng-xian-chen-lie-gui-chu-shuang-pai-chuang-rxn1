from dataclasses import dataclass, field

from ..coil_condition.contracts import Signal


@dataclass(frozen=True)
class Folds:
    train_before: int
    calibrate_before: int
    validate_before: int
    snapshot: int


@dataclass(frozen=True)
class Paired:
    case_id: str
    group: str
    actual: float
    predicted: float
    incumbent: float
    occurred: bool


@dataclass(frozen=True)
class Assessment:
    calibration: tuple[tuple[float, float], ...]
    radius: float | None
    test_passed: bool
    report: dict
    group_passed: dict[str, bool] = field(default_factory=dict)
    group_reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoreCard:
    signal: Signal
    estimate: float
    prior: float
    lower: float | None
    upper: float | None
