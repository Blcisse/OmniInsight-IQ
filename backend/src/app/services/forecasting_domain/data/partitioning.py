"""Four-way chronological partitioning with an access-guarded final holdout."""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Any, Sequence

import pandas as pd

from ..config import PartitionLayout
from ..contracts import (
    PARTITION_ORDER,
    EvaluationStage,
    ForecastTask,
    PartitionName,
    PartitionSpec,
    PartitionWindow,
)

GAP_LABEL = "gap"
DEVELOPMENT_PARTITIONS = (PartitionName.TRAIN, PartitionName.BASELINE_EVAL, PartitionName.RECENT_DIAGNOSTIC)


class PartitionError(ValueError):
    pass


class HoldoutAccessError(PermissionError):
    """Raised on any attempt to read ``recent_holdout`` outside final verification."""


def plan_partitions(
    time_min: date,
    time_max: date,
    layout: PartitionLayout,
    task: ForecastTask,
    *,
    required_history_days: int = 0,
) -> PartitionSpec:
    """Lay out the four windows backwards from ``time_max``; train takes the remainder.

    The train window must hold ``required_history_days`` of feature warm-up plus
    ``layout.min_train_days`` usable days.
    """
    if time_min > time_max:
        raise PartitionError("time_min is after time_max")
    gap = layout.gap_days
    if gap < task.required_gap_days:
        raise PartitionError(f"gap_days={gap} is below the required {task.required_gap_days} for this task")
    one = timedelta(days=1)

    hold_end = time_max
    hold_start = hold_end - timedelta(days=layout.recent_holdout_days - 1)
    diag_end = hold_start - timedelta(days=gap) - one
    diag_start = diag_end - timedelta(days=layout.recent_diagnostic_days - 1)
    base_end = diag_start - timedelta(days=gap) - one
    base_start = base_end - timedelta(days=layout.baseline_eval_days - 1)
    train_end = base_start - timedelta(days=gap) - one
    train_start = time_min

    available = (train_end - train_start).days + 1
    needed = required_history_days + layout.min_train_days
    if available < needed:
        raise PartitionError(
            f"insufficient history: train window has {max(available, 0)} days but "
            f"{needed} are required ({required_history_days} warm-up + {layout.min_train_days} training)"
        )
    windows = [
        PartitionWindow(name=PartitionName.TRAIN, start=train_start, end=train_end),
        PartitionWindow(name=PartitionName.BASELINE_EVAL, start=base_start, end=base_end),
        PartitionWindow(name=PartitionName.RECENT_DIAGNOSTIC, start=diag_start, end=diag_end),
        PartitionWindow(name=PartitionName.RECENT_HOLDOUT, start=hold_start, end=hold_end),
    ]
    spec = PartitionSpec(windows=windows, gap_days=gap)
    spec.assert_compatible(task)
    return spec


def assign_partition_labels(times: pd.Series, spec: PartitionSpec) -> pd.Series:
    """Label each timestamp with its partition name or ``gap``; outside the spec raises."""
    t = pd.to_datetime(times).dt.normalize()
    labels = pd.Series(GAP_LABEL, index=times.index, dtype=object)
    for w in spec.windows:
        inside = (t >= pd.Timestamp(w.start)) & (t <= pd.Timestamp(w.end))
        labels[inside] = w.name.value
    outside = (t < pd.Timestamp(spec.start)) | (t > pd.Timestamp(spec.end))
    if outside.any():
        raise PartitionError(f"{int(outside.sum())} rows fall outside the partition range {spec.start}..{spec.end}")
    return labels


class PartitionedData:
    """Development partitions are freely readable; the holdout is released only for final verification."""

    def __init__(
        self,
        spec: PartitionSpec,
        frames: dict[PartitionName, pd.DataFrame],
        holdout: pd.DataFrame,
        gap_rows: int,
    ) -> None:
        if set(frames) != set(DEVELOPMENT_PARTITIONS):
            raise PartitionError("development partitions must be train, baseline_eval and recent_diagnostic")
        self.spec = spec
        self._frames = frames
        self.__holdout = holdout
        self.gap_rows = gap_rows
        self._holdout_access_log: list[dict[str, Any]] = []

    @property
    def train(self) -> pd.DataFrame:
        return self._frames[PartitionName.TRAIN]

    @property
    def baseline_eval(self) -> pd.DataFrame:
        return self._frames[PartitionName.BASELINE_EVAL]

    @property
    def recent_diagnostic(self) -> pd.DataFrame:
        return self._frames[PartitionName.RECENT_DIAGNOSTIC]

    def get(self, name: PartitionName | str) -> pd.DataFrame:
        name = PartitionName(name)
        if name == PartitionName.RECENT_HOLDOUT:
            raise HoldoutAccessError(
                "recent_holdout is reserved for final verification; "
                "use release_holdout_for_final_verification(stage=EvaluationStage.FINAL_VERIFICATION)"
            )
        return self._frames[name]

    def development_partitions(self) -> dict[PartitionName, pd.DataFrame]:
        return dict(self._frames)

    def release_holdout_for_final_verification(self, *, stage: EvaluationStage, reason: str) -> pd.DataFrame:
        if EvaluationStage(stage) != EvaluationStage.FINAL_VERIFICATION:
            raise HoldoutAccessError(f"holdout access denied for stage {EvaluationStage(stage).value!r}")
        if not reason.strip():
            raise HoldoutAccessError("a reason is required to release the holdout")
        self._holdout_access_log.append({"at": datetime.now(timezone.utc).isoformat(), "reason": reason})
        return self.__holdout.copy()

    @property
    def holdout_accessed(self) -> bool:
        return bool(self._holdout_access_log)

    @property
    def holdout_access_log(self) -> list[dict[str, Any]]:
        return list(self._holdout_access_log)

    def fingerprint(self, key_columns: Sequence[str]) -> str:
        """sha256 of the partition spec and of which keys fall in each development partition.

        The holdout contributes only its row count (its contents are never read here).
        """
        digest = hashlib.sha256(self.spec.model_dump_json().encode("utf-8"))
        for name in DEVELOPMENT_PARTITIONS:
            keys = self._frames[name].loc[:, list(key_columns)].sort_values(list(key_columns), kind="mergesort")
            digest.update(name.value.encode("utf-8"))
            digest.update(pd.util.hash_pandas_object(keys, index=False).to_numpy().tobytes())
        digest.update(f"holdout_rows={len(self.__holdout)}".encode("utf-8"))
        return digest.hexdigest()

    def summary(self) -> list[dict[str, Any]]:
        """Boundaries and row counts (metadata only; no holdout values)."""
        rows = {**{n: len(f) for n, f in self._frames.items()}, PartitionName.RECENT_HOLDOUT: len(self.__holdout)}
        return [
            {"partition": w.name.value, "start": w.start.isoformat(), "end": w.end.isoformat(),
             "days": w.days, "rows": int(rows[w.name])}
            for w in self.spec.windows
        ]


def apply_partitions(frame: pd.DataFrame, spec: PartitionSpec, time_column: str) -> PartitionedData:
    labels = assign_partition_labels(frame[time_column], spec)
    frames: dict[PartitionName, pd.DataFrame] = {}
    for name in PARTITION_ORDER:
        part = frame.loc[labels == name.value].reset_index(drop=True)
        if part.empty:
            raise PartitionError(f"partition {name.value} contains no rows")
        frames[name] = part
    holdout = frames.pop(PartitionName.RECENT_HOLDOUT)
    return PartitionedData(spec, frames, holdout, gap_rows=int((labels == GAP_LABEL).sum()))
