# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
import pytest

from audio_bench import adapter, canonical, smoke, workloads
from audio_bench.errors import BlockedError, ValidationError
from audio_bench.schemas import Validator

D = "sha256:" + "a" * 64


def _descriptor() -> dict:
    record = {
        "schema_id": "audio-bench/adapter-descriptor/0.1",
        "identity_algorithm": "jcs-sha256-v1",
        "adapter_descriptor_id": D,
        "protocol_id": "audioml-adapter/1",
        "descriptor_id": "evidence-bridge",
        "descriptor_digest": D,
        "entrypoint_id": "worker-entrypoint",
        "worker_command_id": "audioml-worker-single-attempt",
        "cli": {"single_attempt": True, "request_flag": "--request", "result_flag": "--result"},
        "workspace_root_id": "workspace",
        "attempt_root_id": "attempt",
        "writable_roots": ["attempt"],
        "read_grants": ["workspace"],
        "sandbox_profile_digest": D,
        "deny_network": True,
        "downloads": "denied",
        "nested_sandbox_policy": "fail_closed",
        "production_callback": "none",
        "registration": "unregistered",
        "assets": [],
        "status": "proposal_only_not_qualified",
        "release_gate": "DEFER",
    }
    record["adapter_descriptor_id"] = canonical.content_id(record, "adapter_descriptor_id")
    return record


def test_native_context_is_frozen_and_validated():
    context = workloads.build_context(
        workload_shape_id="builtin.sequential.v1",
        sdk_package_digest=D,
        sdk_config_digest=D,
    )
    assert context["protocol_id"] == "native-ipc/1"
    assert context["compatibility_identity"]["native_protocol_version"] == 1
    assert context["compatibility_identity"]["adapter_protocol_id"] is None
    assert context["claim_boundary"] == "local execution evidence; not qualification"
    Validator().validate("execution-context", context)
    result = workloads.execute(context, lambda _: {"execution_status": "passed"})
    assert result["execution_context_id"] == context["execution_context_id"]
    assert "collector-summary" not in result["required_artifacts"]


def test_paced_context_requires_collector_evidence():
    context = workloads.build_context(
        workload_shape_id="paced.continuous.v1",
        sdk_package_digest=D,
        sdk_config_digest=D,
    )
    result = workloads.execute(context, lambda _: {"execution_status": "passed"})
    assert "collector-summary" in result["required_artifacts"]
    assert "pacing" in result["required_artifacts"]
    Validator().validate("workload-result", result)


def test_workload_execution_requires_explicit_status_and_reason():
    context = workloads.build_context(
        workload_shape_id="builtin.sequential.v1",
        sdk_package_digest=D,
        sdk_config_digest=D,
    )
    with pytest.raises(ValidationError, match="explicit execution_status"):
        workloads.execute(context, lambda _: {})
    with pytest.raises(ValidationError, match="requires a reason"):
        workloads.execute(context, lambda _: {"execution_status": "blocked"})
    with pytest.raises(ValidationError, match="cannot carry a reason"):
        workloads.execute(context, lambda _: {"execution_status": "passed", "reason": "backend_failure"})
    blocked = workloads.execute(
        context, lambda _: {"execution_status": "blocked", "reason": "incompatible_contract"}
    )
    assert blocked["execution_status"] == "blocked"


def test_native_context_rejects_adapter_descriptor_and_protocol_mismatch():
    context = workloads.build_context(
        workload_shape_id="builtin.sequential.v1",
        sdk_package_digest=D,
        sdk_config_digest=D,
    )
    with pytest.raises(ValidationError, match="does not accept an adapter descriptor"):
        workloads.build_context(
            workload_shape_id="builtin.sequential.v1",
            sdk_package_digest=D,
            sdk_config_digest=D,
            adapter_descriptor=_descriptor(),
        )
    compatibility = dict(
        context["compatibility_identity"],
        adapter_protocol_id="audioml-adapter/1",
        worker_command_digest=D,
    )
    mutated = dict(context, protocol_id="audioml-adapter/1", compatibility_identity=compatibility)
    mutated["execution_context_id"] = canonical.content_id(mutated, "execution_context_id")
    with pytest.raises(ValidationError, match="context protocol does not match"):
        workloads.execute(mutated, lambda _: {"execution_status": "passed"})


@pytest.mark.parametrize("shape_id", [
    "adapter.single_attempt.v1",
    "paced.multistream.v1",
    "paced.intermittent.v1",
    "target.device.continuous.v1",
    "dns5.no_reference.v1",
    "unknown.shape.v1",
])
def test_unsupported_shapes_fail_closed(shape_id):
    with pytest.raises(BlockedError) as exc:
        workloads.resolve(shape_id)
    assert exc.value.reason == "incompatible_contract"


def test_cli_keeps_unsupported_shapes_visible_for_explicit_block():
    from audio_bench.__main__ import parser

    args = parser().parse_args([
        "smoke", "--output", "bundle", "--sdk-prefix", "sdk",
        "--workload-shape", "adapter.single_attempt.v1",
    ])
    assert args.workload_shape == "adapter.single_attempt.v1"
    with pytest.raises(BlockedError) as exc:
        workloads.resolve(args.workload_shape)
    assert exc.value.reason == "incompatible_contract"


def test_adapter_descriptor_is_boundary_only(tmp_path):
    record = _descriptor()
    path = tmp_path / "adapter.json"
    path.write_bytes(canonical.dumps(record))
    loaded = adapter.load_descriptor(path)
    assert loaded["adapter_descriptor_id"] == record["adapter_descriptor_id"]
    assert loaded["release_gate"] == "DEFER"
    with pytest.raises(ValidationError):
        adapter.load_descriptor(tmp_path / "absent.json")


def test_adapter_result_parses_and_maps_without_execution(tmp_path):
    result = {
        "schema_id": "audio-bench/adapter-result/0.1",
        "protocol_id": "audioml-adapter/1",
        "request_id": "request-1",
        "status": "failed",
        "reason": "backend_failure",
        "result_manifest_digest": D,
        "metrics": {},
        "assets": [],
    }
    parsed = adapter.parse_result(canonical.dumps(result))
    assert adapter.map_status(parsed) == {"execution_status": "failed", "reason": "backend_failure"}
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(canonical.dumps({"files": []}))
    expected = "sha256:" + canonical.digest_of({"files": []}).removeprefix("sha256:")
    assert adapter.verify_manifest_digest(manifest, expected) == expected
    completed = dict(result, status="completed", reason=None)
    assert adapter.map_status(adapter.parse_result(canonical.dumps(completed)))[
        "execution_status"
    ] == "passed"
    bad = dict(result, status="completed", reason=None, result_manifest_digest=None)
    with pytest.raises(ValidationError):
        adapter.map_status(adapter.parse_result(canonical.dumps(bad)))


def test_adapter_results_reject_network_fields_and_unknown_status():
    result = {
        "schema_id": "audio-bench/adapter-result/0.1",
        "protocol_id": "audioml-adapter/1",
        "request_id": "request-1",
        "status": "failed",
        "reason": "backend_failure",
        "result_manifest_digest": D,
        "metrics": {},
        "assets": [],
    }
    with pytest.raises(ValidationError):
        adapter.parse_result(canonical.dumps(dict(result, network={})))
    with pytest.raises(ValidationError):
        adapter.parse_result(canonical.dumps(dict(result, download="https://example.invalid")))
    with pytest.raises(ValidationError, match="unmapped status"):
        adapter.map_status(dict(result, status="unknown"))
    with pytest.raises(ValidationError, match="ungranted assets"):
        adapter.allowed_assets({"assets": ["secret-asset"]}, set())
    assert adapter.allowed_assets({"assets": []}, set()) == []


def test_collector_and_pacing_schemas_validate_existing_artifact_shape():
    summary = {
        "schema_id": "audio-bench/local-collector-summary/0.1",
        "sdk_build_id": "local-build",
        "sdk_package_digest": D,
        "sdk_config_digest": D,
        "provider_id": "dsp.highpass80.v0",
        "mode": "paced",
        "frame_period_ns": "10000000",
        "warmup_ms": 10,
        "protocol_version": 1,
        "clock": "collector CLOCK_MONOTONIC",
        "wall_ns": "1000",
        "collector_cpu_ns": "100",
        "direct_child_cpu_ns": "100",
        "direct_child_max_rss_bytes": "1000",
        "collector_max_rss_bytes": "1000",
        "rss_semantics": "per-process high-water marks; not process-tree peak",
        "cases": [{
            "case_id": "case-1", "source_samples": "160", "accepted_samples": "160",
            "produced_samples": "160", "output_messages": 1, "coverage": "complete",
        }],
        "execution_context_id": D,
        "workload_id": "paced.continuous.v1",
        "stream_index": "0",
        "label": "synthetic local collector evidence; not qualification",
    }
    pacing = {
        "frame": 0,
        "scheduled_submit_ns": "10000000",
        "send_begin_ns": "9999000",
        "submitted_ns": "10000000",
        "completed_ns": "10000001",
        "in_flight_at_send": 0,
        "submission_lateness_ns": "0",
        "completion_lateness_ns": "1",
        "send_backpressure_ns": "0",
    }
    validator = Validator()
    validator.validate("collector-summary", summary)
    validator.validate("pacing-record", pacing)
    with pytest.raises(ValidationError):
        validator.validate("pacing-record", dict(pacing, in_flight_at_send=-1))


def test_output_reconstruction_handles_paced_warmup_origin(tmp_path):
    raw = tmp_path / "raw.f32"
    raw.write_bytes((b"\x00\x00\x80\x3f" * 2))
    source_map = tmp_path / "intervals.jsonl"
    source_map.write_text(
        canonical.dumps({
            "source_start": "1600", "source_end": "1602",
            "output_offset_samples": "0", "valid_offset": "0", "valid_count": "2",
        }).decode() + "\n",
        encoding="utf-8",
    )
    output = smoke._reconstruct_output(raw, source_map, 2)
    assert output.tolist() == [1.0, 1.0]


def test_paired_delta_schema_enforces_partial_labels():
    delta = {
        "schema_id": "audio-bench/paired-delta/0.1",
        "identity_algorithm": "jcs-sha256-v1",
        "paired_delta_id": D,
        "candidate_configuration_id": D,
        "baseline_configuration_id": D,
        "comparison_cohort_id": D,
        "metric_id": "pesq",
        "metric_revision": "r1",
        "estimand": "paired_mean_delta_within_speaker_bootstrap",
        "delta": 0.5,
        "confidence_interval": {"low": 0.1, "high": 0.9},
        "seed": 20261111,
        "draws": 10000,
        "quantile_rule": "linear_2.5_97.5",
        "inference_scope": "conditional_on_observed_speakers",
        "finite_pair_count": "800",
        "excluded": {key: "0" for key in ("missing", "failed", "blocked", "invalid", "undefined", "unpaired")},
        "complete": False,
        "label": "partial diagnostic comparison",
    }
    delta["paired_delta_id"] = canonical.content_id(delta, "paired_delta_id")
    Validator().validate("paired-delta", delta)
    with pytest.raises(ValidationError):
        Validator().validate("paired-delta", dict(delta, complete=True))
