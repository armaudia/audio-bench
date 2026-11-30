# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Status precedence, expected-matrix completeness and paired summaries.

Rules from EVIDENCE_SPEC.md "Status, completeness and aggregation":

* precedence is ``invalid > failed > blocked > not_run > passed``; declared ``not_applicable`` rows
  do not fail an otherwise complete applicable matrix, but a *missing* row is ``invalid``;
* pairwise summaries use the explicitly displayed intersection of finite paired observations and
  show excluded/missing/failed counts next to the estimate;
* a headline full-cohort comparison requires no unexpected missing/failed cases, otherwise it is a
  partial diagnostic and must not be ranked as complete.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from . import canonical, metrics, stats
from .errors import ValidationError

STATUS_PRECEDENCE = ("invalid", "failed", "blocked", "not_run", "passed")
NON_SCORING_STATUSES = ("invalid", "failed", "blocked", "not_applicable", "not_run")
EXCLUSION_BUCKETS = ("missing", "failed", "blocked", "invalid", "undefined", "unpaired")


def aggregate_status(statuses: Iterable[str]) -> str:
    """Worst applicable status; a passed attempt requires every required row to pass."""
    present = [status for status in statuses if status != "not_applicable"]
    if not present:
        return "not_applicable" if statuses else "not_run"
    for status in STATUS_PRECEDENCE:
        if status in present:
            return status
    raise ValidationError(f"unknown execution status in {sorted(set(present))}")


def format_matrix_key(key: tuple[str, ...]) -> str:
    """Human-readable matrix key with context when the matrix is context-aware."""
    if len(key) == 3:
        return f"{key[0]}/{key[1]}@{key[2]}"
    return f"{key[0]}/{key[1]}"


def _expected_matrix_key(entry: Sequence[str], context_id: str | None) -> tuple[str, ...]:
    if context_id is None:
        if len(entry) != 2:
            raise ValidationError("expected matrix entries need case_id and metric_id")
        return (entry[0], entry[1])
    if len(entry) == 2:
        return (entry[0], entry[1], context_id)
    if len(entry) == 3:
        return (entry[0], entry[1], entry[2])
    raise ValidationError("expected matrix entries need case_id, metric_id and optional context_id")


def check_matrix(
    expected: Iterable[Sequence[str]],
    observations: Sequence[Mapping[str, Any]],
    *,
    context_id: str | None = None,
) -> dict[str, Any]:
    """Compare an exact case x metric [x context] set against delivered rows.

    Passing ``context_id`` switches to content-addressed case x metric x context keys; rows with
    a missing or different context become ``extra`` rather than being silently accepted.
    """
    expected_set = {_expected_matrix_key(entry, context_id) for entry in expected}
    seen: set[tuple[str, ...]] = set()
    duplicates: list[tuple[str, ...]] = []
    for row in observations:
        key = (
            (row["case_id"], row["metric_id"])
            if context_id is None
            else (row["case_id"], row["metric_id"], row.get("execution_context_id") or "missing_execution_context")
        )
        if key in seen:
            duplicates.append(key)
        seen.add(key)
    missing = sorted(expected_set - seen)
    extra = sorted(seen - expected_set)
    applicable = [row for row in observations if row["execution_status"] != "not_applicable"]
    return {
        "expected": len(expected_set),
        "delivered": len(seen),
        "missing": missing,
        "extra": extra,
        "duplicates": sorted(duplicates),
        "complete": not missing and not extra and not duplicates,
        "status": aggregate_status(row["execution_status"] for row in applicable) if observations else "not_run",
    }


def summarize_metric(
    observations: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Counts and finite-value statistics for one metric over one configuration."""
    counts: dict[str, int] = defaultdict(int)
    values: list[float] = []
    reasons: dict[str, int] = defaultdict(int)
    for row in observations:
        counts[str(row["execution_status"])] += 1
        if row["execution_status"] == "passed":
            if row["value"] is None:
                reasons[str(row["reason"] or "undefined")] += 1
            else:
                values.append(float(row["value"]))
        elif row["reason"]:
            reasons[str(row["reason"])] += 1
    summary: dict[str, Any] = {
        "counts": {status: counts.get(status, 0) for status in (*STATUS_PRECEDENCE, "not_applicable")},
        "finite_count": len(values),
        "undefined_reasons": dict(sorted(reasons.items())),
    }
    if values:
        array = np.asarray(values, dtype=np.float64)
        summary.update(
            {
                "mean": float(array.mean()),
                "median": float(np.median(array)),
                "min": float(array.min()),
                "max": float(array.max()),
            }
        )
    else:
        summary.update({"mean": None, "median": None, "min": None, "max": None})
    return summary


def paired_summary(
    candidate: Sequence[Mapping[str, Any]],
    baseline: Sequence[Mapping[str, Any]],
    *,
    speakers: Mapping[str, str],
    metric_id: str,
    candidate_configuration_id: str,
    baseline_configuration_id: str,
    comparison_cohort_id: str,
    metric_revision: str | None = None,
    expected_case_ids: Sequence[str] | None = None,
    seed: int = stats.BOOTSTRAP_SEED,
    draws: int = stats.BOOTSTRAP_DRAWS,
) -> dict[str, Any]:
    """Produce a sealed ``paired-delta/0.1`` record from two attempt row sets.

    ``speakers`` maps case_id -> speaker_id. Only finite paired observations enter the estimate;
    every other expected case lands in exactly one of the six display buckets. The frozen seed,
    draw count and quantile rule are mandatory: a caller cannot quietly change comparability.
    """
    if seed != stats.BOOTSTRAP_SEED or draws != stats.BOOTSTRAP_DRAWS:
        raise ValidationError("paired summaries must use the frozen bootstrap seed and draw count")
    if candidate_configuration_id == baseline_configuration_id:
        raise ValidationError("paired summary needs distinct candidate and baseline configurations")
    spec = metrics.METRICS.get(metric_id)
    revision = metric_revision or (spec.revision if spec is not None else None)
    if revision is None:
        raise ValidationError(f"cannot resolve metric_revision for {metric_id!r}")

    def rows_by_case(rows: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
        selected: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            if row["metric_id"] != metric_id:
                continue
            case_id = row["case_id"]
            if case_id in selected:
                raise ValidationError(f"duplicate {metric_id} row for case {case_id}")
            selected[case_id] = row
        return selected

    candidate_all = rows_by_case(candidate)
    baseline_all = rows_by_case(baseline)
    all_cases = sorted(set(expected_case_ids or ()) | set(candidate_all) | set(baseline_all))
    paired: dict[str, list[float]] = defaultdict(list)
    excluded: dict[str, int] = {bucket: 0 for bucket in EXCLUSION_BUCKETS}
    status_buckets = {
        "invalid": "invalid", "failed": "failed", "blocked": "blocked",
        "not_run": "unpaired", "not_applicable": "unpaired",
    }
    for case_id in all_cases:
        left = candidate_all.get(case_id)
        right = baseline_all.get(case_id)
        if left is None and right is None:
            excluded["missing"] += 1
            continue
        if left is None or right is None:
            excluded["unpaired"] += 1
            continue
        bucket = next(
            (status_buckets[row["execution_status"]] for row in (left, right)
             if row["execution_status"] in status_buckets),
            None,
        )
        if bucket is None and (left["value"] is None or right["value"] is None):
            bucket = "undefined"
        if bucket is not None:
            excluded[bucket] += 1
            continue
        if case_id not in speakers:
            raise ValidationError(f"case {case_id} has no speaker mapping")
        paired[speakers[case_id]].append(float(left["value"]) - float(right["value"]))

    finite = sum(len(values) for values in paired.values())
    complete = finite > 0 and not any(excluded.values())
    if finite == 0:
        delta: float | None = None
        interval: dict[str, float] | None = None
        label = "insufficient paired evidence"
    else:
        bootstrap = stats.paired_bootstrap(paired, seed=seed, draws=draws)
        delta = bootstrap.delta
        interval = {"low": bootstrap.low, "high": bootstrap.high}
        label = "full cohort paired comparison" if complete else "partial diagnostic comparison"
    record: dict[str, Any] = {
        "schema_id": "audio-bench/paired-delta/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "paired_delta_id": None,
        "candidate_configuration_id": candidate_configuration_id,
        "baseline_configuration_id": baseline_configuration_id,
        "comparison_cohort_id": comparison_cohort_id,
        "metric_id": metric_id,
        "metric_revision": revision,
        "estimand": "paired_mean_delta_within_speaker_bootstrap",
        "delta": delta,
        "confidence_interval": interval,
        "seed": seed,
        "draws": draws,
        "quantile_rule": "linear_2.5_97.5",
        "inference_scope": "conditional_on_observed_speakers",
        "finite_pair_count": str(finite),
        "excluded": {bucket: str(excluded[bucket]) for bucket in EXCLUSION_BUCKETS},
        "complete": complete,
        "label": label,
    }
    record["paired_delta_id"] = canonical.content_id(record, "paired_delta_id")
    return record


def summarize_attempt(
    observations: Sequence[Mapping[str, Any]],
    *,
    expected: Iterable[Sequence[str]],
    metric_ids: Sequence[str],
    context_id: str | None = None,
) -> dict[str, Any]:
    """Deterministic summary payload written next to the observations."""
    matrix = check_matrix(expected, observations, context_id=context_id)
    by_metric = {
        metric_id: summarize_metric([row for row in observations if row["metric_id"] == metric_id])
        for metric_id in sorted(set(metric_ids))
    }
    return {
        "schema_id": "audio-bench/summary/0.1",
        "attempt_status": matrix["status"],
        "complete": matrix["complete"],
        "expected_case_metric_count": str(matrix["expected"]),
        "delivered_case_metric_count": str(matrix["delivered"]),
        "missing": [format_matrix_key(key) for key in matrix["missing"]],
        "extra": [format_matrix_key(key) for key in matrix["extra"]],
        "duplicates": [format_matrix_key(key) for key in matrix["duplicates"]],
        "metrics": by_metric,
    }
