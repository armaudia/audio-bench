# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""B2 score-row and paired-delta acceptance: context binding, exclusions and projections."""

import jsonschema
import pytest

from audio_bench import aggregate, canonical, export, ledger, report, scoring, stats, workloads
from audio_bench.errors import ValidationError
from audio_bench.schemas import Validator


DAILY = "si_sdr_db"


def _digest(value):
    return canonical.digest_of({"b2_test": value})


def _context(*, config_id, workload_shape_id="builtin.sequential.v1", control_id=None, ablation_id=None):
    return workloads.build_context(
        workload_shape_id=workload_shape_id,
        sdk_package_digest=_digest("sdk-package"),
        sdk_config_digest=config_id,
        control_id=control_id,
        ablation_id=ablation_id,
        validator=Validator(),
    )


def _observation(*, run_id, attempt_id, config_id, cohort_id, case_id, status="passed", value=1.0, reason=None):
    return scoring.observation(
        run_id=run_id, attempt_id=attempt_id, configuration_id=config_id,
        comparison_cohort_id=cohort_id, case_id=case_id, metric_id=DAILY,
        execution_status=status, value=value, reason=reason,
    )


def _ids():
    return (
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
    )


def test_context_aware_matrix_rejects_wrong_and_missing_rows():
    config_id, cohort_id, context = _digest("config"), _digest("cohort"), None
    run_id, attempt_id = _ids()
    context = _context(config_id=config_id)
    rows = [
        scoring.score_row(
            _observation(run_id=run_id, attempt_id=attempt_id, config_id=config_id,
                         cohort_id=cohort_id, case_id=case_id, value=float(index)),
            context=context, validator=Validator(),
        )
        for index, case_id in enumerate(("case-1", "case-2"))
    ]
    expected = [(case_id, DAILY) for case_id in ("case-1", "case-2")]
    context_id = context["execution_context_id"]
    assert aggregate.check_matrix(expected, rows, context_id=context_id)["complete"]

    wrong_context_id = _digest("other-context")
    shifted = [{**rows[0], "execution_context_id": wrong_context_id}, rows[1]]
    result = aggregate.check_matrix(expected, shifted, context_id=context_id)
    assert ("case-1", DAILY, context_id) in result["missing"]
    assert ("case-1", DAILY, wrong_context_id) in result["extra"]
    assert not result["complete"]
    assert aggregate.check_matrix(expected, rows[:1], context_id=context_id)["missing"]


def test_sealed_attempt_binds_score_rows_and_paired_deltas(tmp_path):
    root = tmp_path / "bundle"
    root.mkdir()
    config_bytes = canonical.dumps({"synthetic_b2": "effective-config"})
    config_id = ledger.sha256_bytes(config_bytes)
    cohort_id = _digest("cohort")
    run_id, attempt_id = _ids()
    context = _context(config_id=config_id)
    request = {
        "schema_id": "audio-bench/request/0.1",
        "request_id": "00000000-0000-4000-8000-000000000003",
        "source_request_key": "b2-context-binding",
        "sequence": "1",
        "sdk_package_digest": _digest("sdk-package"),
        "harness_revision": "b2-test",
        "harness_digest": _digest("harness"),
        "registry_snapshot_id": _digest("registry"),
        "matrix": [{
            "configuration_id": config_id,
            "provider_digest": _digest("provider"),
            "cohort_id": cohort_id,
            "expected_case_ids": ["case-1", "case-2"],
            "expected_metric_ids": [DAILY],
            "expected_artifact_paths": sorted([
                "effective-config.json", "execution-context.json", "observations.jsonl",
                "score-rows.jsonl", "outputs.jsonl", "summary.json", "paired-deltas.jsonl",
            ]),
        }],
        "required_artifact_types": [
            "observation", "score-row", "output", "summary", "paired-delta", "inventory",
        ],
        "created_at": "2026-11-30T00:00:00Z",
        "resource_profile_id": "b2-synthetic",
        "requested_target_id": "synthetic-only",
    }
    ledger.store_request(root, request)
    run = {
        "schema_id": "audio-bench/run/0.1",
        "request_id": request["request_id"],
        "run_id": run_id,
        "attempt_id": attempt_id,
        "configuration_id": config_id,
        "comparison_cohort_id": cohort_id,
        "expected_case_metric_set_id": _digest("expected"),
        "sdk_package_digest": request["sdk_package_digest"],
        "provider_digest": None,
        "conformance_digest": None,
        "source_build_digest": _digest("source"),
        "toolchain_lock_digest": _digest("toolchain"),
        "environment_digest": _digest("environment"),
        "machine_fingerprint": "synthetic-b2-test",
        "collector_version": "not-run",
        "started_at": "2026-11-30T00:00:00Z",
        "ended_at": "2026-11-30T00:00:01Z",
        "status": "passed",
        "reason": None,
        "core_digest": None,
    }
    attempt = ledger.start_attempt(root, run)
    (attempt / "effective-config.json").write_bytes(config_bytes)
    ledger.sealed_write(attempt / "execution-context.json", canonical.dumps(context))
    observations = [
        _observation(run_id=run_id, attempt_id=attempt_id, config_id=config_id,
                     cohort_id=cohort_id, case_id=case_id, value=float(index + 1))
        for index, case_id in enumerate(("case-1", "case-2"))
    ]
    paired = aggregate.paired_summary(
        observations, observations, speakers={"case-1": "speaker-1", "case-2": "speaker-2"},
        metric_id=DAILY, candidate_configuration_id=config_id,
        baseline_configuration_id=_digest("baseline"), comparison_cohort_id=cohort_id,
    )
    ledger.seal_attempt(
        attempt, request=request, matrix_entry=request["matrix"][0],
        observations=observations, outputs=[], summary={"schema_id": "audio-bench/summary/0.1"},
        paired_deltas=[paired], dataset_id=_digest("dataset"), comparison_cohort_id=cohort_id,
        scored_interval_set_id=_digest("intervals"), metric_set_digest=_digest("metrics"),
        registry_snapshot_id=request["registry_snapshot_id"], validator=Validator(),
    )
    verified = ledger.verify_attempt(attempt, request=request, validator=Validator())
    assert len(verified["score_rows"]) == 2
    assert verified["score_rows"][0]["execution_context_id"] == context["execution_context_id"]
    assert len(verified["paired_deltas"]) == 1
    assert verified["core"]["score_rows_file_digest"]
    assert verified["core"]["paired_deltas_file_digest"]

    original_score_rows = (attempt / "score-rows.jsonl").read_bytes()
    rows = canonical.parse_jsonl(original_score_rows)
    (attempt / "score-rows.jsonl").write_bytes(canonical.jsonl_bytes(rows[:1]))
    with pytest.raises(ValidationError, match="score rows"):
        ledger.verify_attempt(attempt, request=request, validator=Validator())
    (attempt / "score-rows.jsonl").write_bytes(original_score_rows)

    original_core = (attempt / "core.json").read_bytes()
    for field, message in (
        ("score_rows_file_digest", "core does not bind sealed score rows"),
        ("paired_deltas_file_digest", "core does not bind sealed paired deltas"),
    ):
        core = canonical.require_canonical(original_core)
        core.pop(field)
        core["core_digest"] = canonical.content_id(
            dict(core, core_digest="sha256:" + "0" * 64), "core_digest"
        )
        (attempt / "core.json").write_bytes(canonical.dumps(core))
        with pytest.raises(ValidationError, match=message):
            ledger.verify_attempt(attempt, request=request, validator=Validator())
    (attempt / "core.json").write_bytes(original_core)


def test_legacy_context_attempt_without_score_rows_stays_valid(tmp_path):
    """A B1-style context bundle stays valid until its request requires score rows."""
    root = tmp_path / "bundle"
    root.mkdir()
    config_bytes = canonical.dumps({"legacy_b1_context": True})
    config_id = ledger.sha256_bytes(config_bytes)
    cohort_id = _digest("cohort")
    run_id, attempt_id = _ids()
    request = {
        "schema_id": "audio-bench/request/0.1",
        "request_id": "00000000-0000-4000-8000-000000000004",
        "source_request_key": "b2-sealed-context",
        "sequence": "1",
        "sdk_package_digest": _digest("sdk-package"),
        "harness_revision": "b2-test",
        "harness_digest": _digest("harness"),
        "registry_snapshot_id": _digest("registry"),
        "matrix": [{
            "configuration_id": config_id,
            "provider_digest": _digest("provider"),
            "cohort_id": cohort_id,
            "expected_case_ids": ["case-1"],
            "expected_metric_ids": [DAILY],
            "expected_artifact_paths": [
                "effective-config.json", "execution-context.json", "observations.jsonl",
                "score-rows.jsonl", "outputs.jsonl", "summary.json", "paired-deltas.jsonl",
            ],
        }],
        "required_artifact_types": [
            "observation", "score-row", "output", "summary", "paired-delta", "inventory",
        ],
        "created_at": "2026-11-30T00:00:00Z",
        "resource_profile_id": "b2-legacy",
        "requested_target_id": "synthetic-only",
    }
    ledger.store_request(root, request)
    run = {
        "schema_id": "audio-bench/run/0.1",
        "request_id": request["request_id"], "run_id": run_id, "attempt_id": attempt_id,
        "configuration_id": config_id, "comparison_cohort_id": cohort_id,
        "expected_case_metric_set_id": _digest("expected"),
        "sdk_package_digest": request["sdk_package_digest"], "provider_digest": None,
        "conformance_digest": None, "source_build_digest": _digest("source"),
        "toolchain_lock_digest": _digest("toolchain"), "environment_digest": _digest("environment"),
        "machine_fingerprint": "synthetic-b2-test", "collector_version": "not-run",
        "started_at": "2026-11-30T00:00:00Z", "ended_at": "2026-11-30T00:00:01Z",
        "status": "passed", "reason": None, "core_digest": None,
    }
    attempt = ledger.start_attempt(root, run)
    (attempt / "effective-config.json").write_bytes(config_bytes)
    context = _context(config_id=config_id)
    ledger.sealed_write(attempt / "execution-context.json", canonical.dumps(context))
    observation = _observation(run_id=run_id, attempt_id=attempt_id, config_id=config_id,
                               cohort_id=cohort_id, case_id="case-1")
    ledger.seal_attempt(
        attempt, request=request, matrix_entry=request["matrix"][0],
        observations=[observation], outputs=[], summary={"schema_id": "audio-bench/summary/0.1"},
        dataset_id=_digest("dataset"), comparison_cohort_id=cohort_id,
        scored_interval_set_id=_digest("intervals"), metric_set_digest=_digest("metrics"),
        registry_snapshot_id=request["registry_snapshot_id"], validator=Validator(),
    )

    (attempt / "score-rows.jsonl").unlink()
    (attempt / "paired-deltas.jsonl").unlink()
    legacy_paths = [
        "effective-config.json", "execution-context.json", "observations.jsonl",
        "outputs.jsonl", "summary.json",
    ]
    legacy_request = dict(
        request,
        request_id="00000000-0000-4000-8000-000000000005",
        source_request_key="b2-legacy-context",
        required_artifact_types=["observation", "output", "summary", "inventory"],
        matrix=[dict(request["matrix"][0], expected_artifact_paths=legacy_paths)],
    )
    ledger.store_request(root, legacy_request)
    run["request_id"] = legacy_request["request_id"]
    (attempt / "run.json").write_bytes(canonical.dumps(run))
    inventory = canonical.require_canonical((attempt / "inventory.json").read_bytes())
    inventory["files"] = [row for row in inventory["files"] if row["path"] in legacy_paths]
    inventory["expected_artifact_set_id"] = canonical.digest_of(legacy_paths)
    inventory["actual_artifact_set_id"] = canonical.digest_of(
        sorted(row["path"] for row in inventory["files"])
    )
    inventory_payload = canonical.dumps(inventory)
    (attempt / "inventory.json").write_bytes(inventory_payload)
    core = canonical.require_canonical((attempt / "core.json").read_bytes())
    core["run_manifest_digest"] = ledger.sha256_bytes((attempt / "run.json").read_bytes())
    core["request_digest"] = ledger.request_digest(legacy_request)
    core["inventory_digest"] = ledger.sha256_bytes(inventory_payload)
    core.pop("score_rows_file_digest")
    core.pop("paired_deltas_file_digest")
    core["core_digest"] = canonical.content_id(dict(core, core_digest="sha256:" + "0" * 64), "core_digest")
    (attempt / "core.json").write_bytes(canonical.dumps(core))

    verified = ledger.verify_attempt(attempt, request=legacy_request, validator=Validator())
    assert verified["score_rows"] == []
    assert "score_rows_file_digest" not in verified["core"]


def test_score_row_null_and_reason_semantics_fail_closed():
    validator = Validator()
    run_id, attempt_id = _ids()
    config_id, cohort_id = _digest("config"), _digest("cohort")
    context = _context(config_id=config_id)
    base = _observation(run_id=run_id, attempt_id=attempt_id, config_id=config_id,
                        cohort_id=cohort_id, case_id="case-1")
    row = scoring.score_row(base, context=context)
    validator.validate("score-row", row)

    passed_null = dict(row, value=None, reason=None)
    passed_null["score_row_id"] = canonical.content_id(passed_null, "score_row_id")
    with pytest.raises(ValidationError, match="null value requires a reason"):
        validator.validate("score-row", passed_null)

    failed_finite = dict(row, execution_status="failed", reason="invalid_input")
    failed_finite["score_row_id"] = canonical.content_id(failed_finite, "score_row_id")
    with pytest.raises(ValidationError, match="cannot carry a finite value"):
        validator.validate("score-row", failed_finite)

    failed_null = dict(row, execution_status="failed", value=None, reason="invalid_input")
    failed_null["score_row_id"] = canonical.content_id(failed_null, "score_row_id")
    validator.validate("score-row", failed_null)


def _paired_rows(case_id, *, status="passed", value=1.0, reason=None):
    run_id, attempt_id = _ids()
    config_id, cohort_id = _digest("candidate"), _digest("cohort")
    return _observation(run_id=run_id, attempt_id=attempt_id, config_id=config_id,
                        cohort_id=cohort_id, case_id=case_id, status=status,
                        value=value, reason=reason)


def test_paired_summary_counts_all_six_exclusion_buckets():
    statuses = ("missing", "failed", "blocked", "invalid", "undefined", "unpaired", "paired")
    candidate = [_paired_rows("paired", value=2.0)]
    baseline = [_paired_rows("paired", value=1.0)]
    for status in ("failed", "blocked", "invalid"):
        candidate.append(_paired_rows(status, status=status, value=None, reason="invalid_input"))
        baseline.append(_paired_rows(status, status=status, value=None, reason="invalid_input"))
    candidate.append(_paired_rows("undefined", value=None, reason="metric_undefined"))
    baseline.append(_paired_rows("undefined", value=None, reason="metric_undefined"))
    candidate.append(_paired_rows("unpaired", value=1.0))
    result = aggregate.paired_summary(
        candidate, baseline, speakers={status: "speaker-1" for status in statuses},
        metric_id=DAILY, candidate_configuration_id=_digest("candidate"),
        baseline_configuration_id=_digest("baseline"), comparison_cohort_id=_digest("cohort"),
        expected_case_ids=statuses,
    )
    assert result["finite_pair_count"] == "1"
    assert result["excluded"] == {
        "missing": "1", "failed": "1", "blocked": "1",
        "invalid": "1", "undefined": "1", "unpaired": "1",
    }
    assert result["label"] == "partial diagnostic comparison"
    assert result["complete"] is False


def test_paired_summary_and_validator_refuse_unfrozen_bootstrap_params():
    candidate = [_paired_rows("case-1", value=2.0)]
    baseline = [_paired_rows("case-1", value=1.0)]
    common = dict(
        speakers={"case-1": "speaker-1"}, metric_id=DAILY,
        candidate_configuration_id=_digest("candidate"),
        baseline_configuration_id=_digest("baseline"),
        comparison_cohort_id=_digest("cohort"),
    )
    with pytest.raises(ValidationError, match="frozen bootstrap seed"):
        aggregate.paired_summary(candidate, baseline, seed=stats.BOOTSTRAP_SEED + 1, **common)
    with pytest.raises(ValidationError, match="frozen bootstrap seed"):
        aggregate.paired_summary(candidate, baseline, draws=stats.BOOTSTRAP_DRAWS + 1, **common)

    valid = aggregate.paired_summary(candidate, baseline, **common)
    tampered = dict(valid, seed=stats.BOOTSTRAP_SEED + 1)
    tampered["paired_delta_id"] = canonical.content_id(tampered, "paired_delta_id")
    with pytest.raises(ValidationError, match="frozen bootstrap seed"):
        Validator().validate("paired-delta", tampered)


def test_report_separates_control_dimensions_from_badges(tmp_path):
    root = tmp_path / "bundle"
    attempt_dir = root / "runs" / "run-1" / "attempt-1"
    attempt_dir.mkdir(parents=True)
    config_id, cohort_id = _digest("config"), _digest("cohort")
    run_id, attempt_id = _ids()
    context = _context(
        config_id=config_id, workload_shape_id="control.passthrough.v1",
        control_id="control-1", ablation_id="ablation-1",
    )
    observation = _observation(run_id=run_id, attempt_id=attempt_id, config_id=config_id,
                               cohort_id=cohort_id, case_id="case-1")
    score_row = scoring.score_row(observation, context=context, validator=Validator())
    paired = aggregate.paired_summary(
        [observation], [observation], speakers={"case-1": "speaker-1"}, metric_id=DAILY,
        candidate_configuration_id=config_id, baseline_configuration_id=_digest("baseline"),
        comparison_cohort_id=cohort_id,
    )
    (attempt_dir / "run.json").write_bytes(canonical.dumps({
        "schema_id": "audio-bench/run/0.1", "request_id": "request-1", "run_id": run_id,
        "attempt_id": attempt_id, "configuration_id": config_id,
        "comparison_cohort_id": cohort_id, "machine_fingerprint": "synthetic-b2",
        "started_at": "2026-11-30T00:00:00Z", "status": "passed",
    }))
    (attempt_dir / "core.json").write_bytes(canonical.dumps({
        "schema_id": "audio-bench/core/0.1", "core_digest": _digest("core"),
    }))
    (attempt_dir / "observations.jsonl").write_bytes(canonical.jsonl_bytes([observation]))
    (attempt_dir / "score-rows.jsonl").write_bytes(canonical.jsonl_bytes([score_row]))
    (attempt_dir / "paired-deltas.jsonl").write_bytes(canonical.jsonl_bytes([paired]))

    rows = report.collect_rows(root)
    assert len(rows) == 1
    attempt = rows[0]["attempts"][0]
    assert attempt["workload"]["control_id"] == "control-1"
    assert attempt["workload"]["ablation_id"] == "ablation-1"
    assert attempt["workload"]["eligibility"] == "control"
    assert "control_id" not in attempt["badges"]
    assert attempt["paired_deltas"][0]["excluded"]["missing"] == "0"
    assert attempt["paired_deltas"][0]["label"] == "full cohort paired comparison"


def test_public_projections_keep_b2_dimensions_and_drop_private_fields():
    run_id, attempt_id = _ids()
    config_id, cohort_id = _digest("config"), _digest("cohort")
    context = _context(config_id=config_id)
    observation = _observation(run_id=run_id, attempt_id=attempt_id, config_id=config_id,
                               cohort_id=cohort_id, case_id="case-1")
    score_row = scoring.score_row(dict(observation, private_path="/Users/secret"), context=context)
    public_row = export.project_record(score_row, record_type="score-row")
    jsonschema.Draft202012Validator(export.PUBLIC_RECORD_SCHEMAS["score-row"]).validate(public_row)
    assert public_row["schema_id"] == "audio-bench/public-score-row/0.1"
    assert public_row["execution_context_id"] == context["execution_context_id"]
    assert "private_path" not in public_row

    paired = aggregate.paired_summary(
        [observation], [observation], speakers={"case-1": "speaker-1"}, metric_id=DAILY,
        candidate_configuration_id=config_id, baseline_configuration_id=_digest("baseline"),
        comparison_cohort_id=cohort_id,
    )
    public_paired = export.project_record(dict(paired, private_path="/Users/secret"), record_type="paired-delta")
    jsonschema.Draft202012Validator(export.PUBLIC_RECORD_SCHEMAS["paired-delta"]).validate(public_paired)
    assert public_paired["excluded"]["unpaired"] == "0"
    assert "private_path" not in public_paired

    summary = {
        "schema_id": "audio-bench/summary/0.1",
        "score_row_count": "824",
        "paired_delta_count": "4",
        "private_path": "/Users/secret",
    }
    public_summary = export.project_record(summary, record_type="summary")
    jsonschema.Draft202012Validator(export.PUBLIC_RECORD_SCHEMAS["summary"]).validate(public_summary)
    assert public_summary["score_row_count"] == "824"
    assert public_summary["paired_delta_count"] == "4"
    assert "private_path" not in public_summary
