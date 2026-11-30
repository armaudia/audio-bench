# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
import hashlib
import subprocess
import json
import wave
from pathlib import Path

import pytest

from audio_bench import canonical
from audio_bench.bundle import validate_bundle
from audio_bench.errors import ValidationError
from audio_bench.ledger import verify_attempt

ROOT = Path(__file__).resolve().parents[2]


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    (bundle / "requests").mkdir(parents=True)
    attempt = bundle / "runs/00000000-0000-4000-8000-000000000002/00000000-0000-4000-8000-000000000003"
    attempt.mkdir(parents=True)
    descriptor = {
        "schema_id": "audio-sdk/descriptor/0.1",
        "contract_version": "0.1",
        "provider_id": "bench.test.fake.v0",
        "implementation_id": "bench.fake",
        "implementation_version": "1.0.0",
        "source_revision": None,
        "source_digest": "sha256:" + "1" * 64,
        "configuration_schema_digest": "sha256:" + "2" * 64,
        "supported_formats": [{"sample_format": "f32", "sample_rate_hz": 16000, "channels": 1, "frame_samples": 160}],
        "native_hop_samples": 160,
        "buffering_delay_samples": 0,
        "edge_exclusions": {"start_samples": 0, "end_samples": 0},
        "max_drain_calls": 1,
        "callback_safe": False,
        "execution_modes": [2],
        "required_assets": [],
        "upstream": {"name": "test", "license": "MIT", "notice_path": "NOTICE"},
        "platform": {"architectures": ["arm64"], "cpu_requirements": "none"},
    }
    config = {
        "schema_id": "audio-sdk/effective-config/0.1",
        "application_contract": "audio-sdk/application/0.1",
        "provider_contract": "0.1",
        "descriptor_digest": _digest_path_bytes(canonical.dumps(descriptor)),
        "engine": "reference.sequential.v0",
        "execution_mode": 2,
        "worker_count": 0,
        "input_queue_capacity": 0,
        "output_queue_capacity": 0,
        "precision": "f32",
        "adaptation": "off",
        "resampling": "none",
        "batching": False,
        "clipping_policy": "clamp",
        "float_to_int_policy": "round",
        "input": {"sample_format": "f32", "sample_rate_hz": 16000, "channels": 1, "frame_samples": 160},
        "processors": [{"id": "bench.test.fake.v0", "asset_hashes": [], "settings": {}}],
    }
    (bundle / "provider-descriptor.json").write_bytes(canonical.dumps(descriptor))
    (bundle / "effective-config.json").write_bytes(canonical.dumps(config))
    request = {
        "schema_id": "audio-bench/request/0.1",
        "request_id": "00000000-0000-4000-8000-000000000001",
        "source_request_key": "k",
        "sequence": "1",
        "sdk_package_digest": "sha256:" + "2" * 64,
        "harness_revision": "test",
        "harness_digest": "sha256:" + "3" * 64,
        "registry_snapshot_id": "sha256:" + "4" * 64,
        "matrix": [{
            "configuration_id": _digest_path_bytes(canonical.dumps(config)),
            "provider_digest": _digest_path_bytes(canonical.dumps(descriptor)),
            "cohort_id": "sha256:" + "5" * 64,
            "expected_case_ids": ["case-1"],
            "expected_metric_ids": ["metric-1"],
        }],
        "required_artifact_types": ["observation", "output", "inventory", "summary"],
        "created_at": "2026-01-01T00:00:00Z",
        "resource_profile_id": "test",
        "requested_target_id": "test",
    }
    (bundle / "requests/req.json").write_bytes(canonical.dumps(request))
    (attempt / "provider-descriptor.json").write_bytes(canonical.dumps(descriptor))
    (attempt / "effective-config.json").write_bytes(canonical.dumps(config))
    run = {
        "schema_id": "audio-bench/run/0.1",
        "request_id": request["request_id"],
        "run_id": "00000000-0000-4000-8000-000000000002",
        "attempt_id": "00000000-0000-4000-8000-000000000003",
        "configuration_id": request["matrix"][0]["configuration_id"],
        "comparison_cohort_id": request["matrix"][0]["cohort_id"],
        "expected_case_metric_set_id": "sha256:" + "6" * 64,
        "sdk_package_digest": request["sdk_package_digest"],
        "provider_digest": request["matrix"][0]["provider_digest"],
        "conformance_digest": None,
        "source_build_digest": "sha256:" + "7" * 64,
        "toolchain_lock_digest": "sha256:" + "8" * 64,
        "environment_digest": "sha256:" + "9" * 64,
        "machine_fingerprint": "test",
        "collector_version": "test",
        "started_at": "2026-01-01T00:00:00Z",
        "ended_at": "2026-01-01T00:00:01Z",
        "status": "passed",
        "reason": None,
        "core_digest": None,
    }
    (attempt / "run.json").write_bytes(canonical.dumps(run))
    for name in ("observations.jsonl", "outputs.jsonl"):
        (attempt / name).write_bytes(b"")
    (attempt / "summary.json").write_bytes(canonical.dumps({"schema_id": "audio-bench/summary/0.1"}))
    (attempt / "inventory.json").write_bytes(canonical.dumps({
        "schema_id": "audio-bench/inventory/0.1",
        "expected_artifact_set_id": "sha256:" + "a" * 64,
        "actual_artifact_set_id": canonical.digest_of(sorted(["observations.jsonl", "outputs.jsonl", "summary.json"])),
        "expected_case_metric_count": "1",
        "actual_case_metric_count": "0",
        "missing_ids": [],
        "extra_ids": [],
        "complete": False,
        "files": [
            {"path": "observations.jsonl", "media_type": "application/jsonl", "sha256": _digest(attempt / "observations.jsonl"), "bytes": "0", "classification": "observation", "parent_digests": []},
            {"path": "outputs.jsonl", "media_type": "application/jsonl", "sha256": _digest(attempt / "outputs.jsonl"), "bytes": "0", "classification": "output", "parent_digests": []},
            {"path": "summary.json", "media_type": "application/json", "sha256": _digest(attempt / "summary.json"), "bytes": str(len((attempt / "summary.json").read_bytes())), "classification": "summary", "parent_digests": []},
        ],
    }))
    (attempt / "core.json").write_bytes(canonical.dumps({
        "schema_id": "audio-bench/core/0.1",
        "identity_algorithm": "jcs-sha256-v1",
        "core_digest": "sha256:" + "b" * 64,
        "run_manifest_digest": _digest(attempt / "run.json"),
        "request_digest": canonical.digest_of(request),
        "dataset_id": "sha256:" + "c" * 64,
        "comparison_cohort_id": request["matrix"][0]["cohort_id"],
        "configuration_id": request["matrix"][0]["configuration_id"],
        "scored_interval_set_id": "sha256:" + "d" * 64,
        "metric_set_digest": "sha256:" + "e" * 64,
        "registry_snapshot_id": request["registry_snapshot_id"],
        "observations_file_digest": _digest(attempt / "observations.jsonl"),
        "outputs_file_digest": _digest(attempt / "outputs.jsonl"),
        "summary_digest": _digest(attempt / "summary.json"),
        "inventory_digest": _digest(attempt / "inventory.json"),
        "predecessor_core_digest": None,
        "correction_reason": None,
    }))
    return bundle


def _digest_path_bytes(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def test_verify_attempt_rejects_descriptor_config_digest_mismatch(tmp_path):
    bundle = _fake_bundle(tmp_path)
    attempt = bundle / "runs/00000000-0000-4000-8000-000000000002/00000000-0000-4000-8000-000000000003"
    config = json.loads((attempt / "effective-config.json").read_bytes())
    config["descriptor_digest"] = "sha256:" + "f" * 64
    payload = canonical.dumps(config)
    (attempt / "effective-config.json").write_bytes(payload)
    run = json.loads((attempt / "run.json").read_bytes())
    run["configuration_id"] = "sha256:" + hashlib.sha256(payload).hexdigest()
    (attempt / "run.json").write_bytes(canonical.dumps(run))
    with pytest.raises(ValidationError, match="descriptor_digest"):
        verify_attempt(attempt)


def test_validate_bundle_rejects_descriptor_config_digest_mismatch(tmp_path):
    bundle = _fake_bundle(tmp_path)
    config = json.loads((bundle / "effective-config.json").read_bytes())
    config["descriptor_digest"] = "sha256:" + "f" * 64
    (bundle / "effective-config.json").write_bytes(canonical.dumps(config))
    report = validate_bundle(bundle)
    assert not report.valid
    assert any("descriptor_digest" in err for err in report.errors)


def test_validate_bundle_rejects_stale_provider_descriptor(tmp_path):
    bundle = _fake_bundle(tmp_path)
    # make descriptor stale by changing bytes but keep provider_digest reference?
    # Simulate stale: descriptor file differs from config descriptor_digest and not known legacy.
    stale = json.loads((bundle / "provider-descriptor.json").read_bytes())
    stale["implementation_version"] = "9.9.9"
    (bundle / "provider-descriptor.json").write_bytes(canonical.dumps(stale))
    report = validate_bundle(bundle)
    assert not report.valid
    assert any("digest is not referenced" in e or "descriptor_digest" in e for e in report.errors)


class _CollectorReached(RuntimeError):
    pass


def test_smoke_passes_sealed_descriptor_to_candidate_collector(monkeypatch, tmp_path):
    import audio_bench.smoke as smoke

    repo = tmp_path / "repo"
    for d in ["manifests/synthetic/synthetic-16k-v1", "suites/synthetic-smoke-v1", "registry",
              "locks", "native/src", "deps"]:
        (repo / d).mkdir(parents=True)
    for name, content in [("toolchain-lock.json", "{}"), ("deps/lock.json", "{}"),
                          ("pyproject.toml", ""), ("native/CMakeLists.txt", ""),
                          ("native/src/provider_plugin.hpp", ""),
                          ("registry/catalog.json", '{"providers":[]}')]:
        (repo / name).write_text(content)
    for name in ("d1", "d2", "d3"):
        (repo / f"locks/{name}.lock").write_text("")
    (repo / "suites/synthetic-smoke-v1/cohort.json").write_bytes(canonical.dumps({
        "comparison_cohort_id": "sha256:" + "0" * 64,
        "metric_set": [{"metric_id": "si_sdr"}],
    }))
    (repo / "suites/synthetic-smoke-v1/preprocessing-recipe.json").write_bytes(b"{}")
    (repo / "suites/synthetic-smoke-v1/alignment-recipe.json").write_bytes(b"{}")
    (repo / "manifests/synthetic/synthetic-16k-v1/dataset.json").write_bytes(canonical.dumps(
        {"rights": {"evaluation": {"decision": "allowed"}}}))
    (repo / "manifests/synthetic/synthetic-16k-v1/case-set.json").write_bytes(canonical.dumps(
        {"cases": [{"case_id": "c1"}]}))
    (repo / "manifests/synthetic/synthetic-16k-v1/cases-0000.jsonl").write_bytes(
        canonical.dumps({"case_id": "c1"}) + b"\n")
    (repo / "manifests/synthetic/synthetic-16k-v1/scored-intervals.json").write_bytes(
        canonical.dumps({"entries": [{"case_id": "c1"}]}))
    (repo / "manifests/synthetic/synthetic-16k-v1/audio").mkdir()
    with wave.open(str(repo / "manifests/synthetic/synthetic-16k-v1/audio/c1.noisy.wav"), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 160)

    sdk_prefix = tmp_path / "sdk/audio-sdk-0.1.0"
    (sdk_prefix / "bin").mkdir(parents=True)
    descriptor = {"schema_id": "audio-sdk/descriptor/0.1", "contract_version": "0.1",
                  "provider_id": "bench.test.fake.v0", "implementation_id": "x",
                  "implementation_version": "1", "source_revision": None,
                  "source_digest": "sha256:" + "1" * 64,
                  "configuration_schema_digest": "sha256:" + "2" * 64,
                  "supported_formats": [{"sample_format": "f32", "sample_rate_hz": 16000,
                                         "channels": 1, "frame_samples": 160}],
                  "native_hop_samples": 160, "buffering_delay_samples": 0,
                  "edge_exclusions": {"start_samples": 0, "end_samples": 0},
                  "max_drain_calls": 1, "callback_safe": False, "execution_modes": [2],
                  "required_assets": [],
                  "upstream": {"name": "x", "license": "MIT", "notice_path": "N"},
                  "platform": {"architectures": ["arm64"], "cpu_requirements": "none"}}
    descriptor_bytes = canonical.dumps(descriptor)
    descriptor_path = tmp_path / "plugin.descriptor.json"
    descriptor_path.write_bytes(descriptor_bytes)
    plugin_path = tmp_path / "libplugin.so"
    plugin_path.write_bytes(b"fake")
    native = tmp_path / "native"
    native.mkdir()
    (native / "audio_bench_collect").write_text("")
    (native / "audio_bench_driver").write_text("")
    config = {"schema_id": "audio-sdk/effective-config/0.1",
              "application_contract": "audio-sdk/application/0.1", "provider_contract": "0.1",
              "descriptor_digest": _digest_path_bytes(descriptor_bytes),
              "engine": "reference.sequential.v0", "execution_mode": 2, "worker_count": 0,
              "input_queue_capacity": 0, "output_queue_capacity": 0, "precision": "f32",
              "adaptation": "off", "resampling": "none", "batching": False,
              "clipping_policy": "clamp", "float_to_int_policy": "round",
              "input": {"sample_format": "f32", "sample_rate_hz": 16000, "channels": 1,
                        "frame_samples": 160},
              "processors": [{"id": descriptor["provider_id"], "asset_hashes": [], "settings": {}}]}

    captured: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        cmd = [str(item) for item in cmd]
        if cmd[:1] == ["uname"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="arm\n", stderr="")
        if cmd[:1] == ["file"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=b"Mach-O 64-bit executable arm64\n", stderr=b"")
        if "--effective-config" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=canonical.dumps(config).decode() + "\n", stderr="")
        if "--descriptor" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=descriptor_bytes.decode() + "\n", stderr="")
        if "--output-dir" in cmd:
            descriptor_flag = cmd.index("--descriptor-file")
            captured.append((cmd, Path(cmd[descriptor_flag + 1]).read_bytes()))
            raise _CollectorReached("collector reached")
        raise AssertionError(cmd)

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    monkeypatch.setattr(smoke, "_verify_python_environment", lambda repo: {})
    monkeypatch.setattr(smoke, "_verify_sdk_snapshot", lambda p, r: {"sha256": "sha256:" + "3" * 64, "build_id": "b"})

    with pytest.raises(_CollectorReached):
        smoke.run_sdk_smoke(tmp_path / "out", native_build=native, sdk_prefix=sdk_prefix,
                            repository=repo, provider_id=descriptor["provider_id"],
                            plugin_path=plugin_path, descriptor_path=descriptor_path)
    assert len(captured) == 1
    command, descriptor_payload = captured[0]
    assert command.index("--descriptor-file") >= 0
    assert descriptor_payload == descriptor_bytes


LEGACY_DESCRIPTOR_BYTES = (
    b'{"buffering_delay_samples":0,"callback_safe":false,"configuration_schema_digest":'
    b'"sha256:988b0eda43c6156b5c34173c32c0be5c0a3251ccc300e4ffed25c35dae79eed3",'
    b'"contract_version":"0.1","edge_exclusions":{"end_samples":0,"start_samples":0},'
    b'"execution_modes":[2,3],"implementation_id":"dsp.highpass.biquad.f64",'
    b'"implementation_version":"1.0.0","max_drain_calls":1,"native_hop_samples":160,'
    b'"platform":{"architectures":["arm64","x86_64"],"cpu_requirements":"baseline"},'
    b'"provider_id":"dsp.highpass80.v0","required_assets":[],'
    b'"schema_id":"audio-sdk/descriptor/0.1","source_digest":'
    b'"sha256:4942fa9083c0d42da76798a177fbaa1cf36d9fda995b7a4906e33b4105a9f337",'
    b'"source_revision":null,"supported_formats":[{"channels":1,"frame_samples":160,'
    b'"sample_format":"f32","sample_rate_hz":16000}],"upstream":{"license":'
    b'"MIT (existing first-party source; release license decision pending)",'
    b'"name":"audio-sdk first-party high-pass",'
    b'"notice_path":"licenses/first-party-MIT.txt"}}'
)


def test_known_legacy_descriptor_mismatch_is_recognized_and_warned(tmp_path, monkeypatch):
    from audio_bench import bundle as bundle_module
    from audio_bench.legacy import LEGACY_DESCRIPTOR_MISMATCHES

    known = LEGACY_DESCRIPTOR_MISMATCHES["dsp.highpass80.v0"]
    assert _digest_path_bytes(LEGACY_DESCRIPTOR_BYTES) == known["sealed_provider_digest"]
    bundle = _fake_bundle(tmp_path)
    attempt = bundle / "runs/00000000-0000-4000-8000-000000000002/00000000-0000-4000-8000-000000000003"
    (bundle / "provider-descriptor.json").write_bytes(LEGACY_DESCRIPTOR_BYTES)
    (attempt / "provider-descriptor.json").write_bytes(LEGACY_DESCRIPTOR_BYTES)
    config = json.loads((bundle / "effective-config.json").read_bytes())
    config["descriptor_digest"] = known["driver_descriptor_digest"]
    config["processors"][0]["id"] = "dsp.highpass80.v0"
    config_bytes = canonical.dumps(config)
    (bundle / "effective-config.json").write_bytes(config_bytes)
    (attempt / "effective-config.json").write_bytes(config_bytes)
    config_digest = _digest_path_bytes(config_bytes)
    request_path = bundle / "requests/req.json"
    request = json.loads(request_path.read_bytes())
    request["matrix"][0]["configuration_id"] = config_digest
    request["matrix"][0]["provider_digest"] = known["sealed_provider_digest"]
    request_bytes = canonical.dumps(request)
    request_path.write_bytes(request_bytes)
    run_path = attempt / "run.json"
    run = json.loads(run_path.read_bytes())
    run["configuration_id"] = config_digest
    run["provider_digest"] = known["sealed_provider_digest"]
    run_path.write_bytes(canonical.dumps(run))
    core_path = attempt / "core.json"
    core = json.loads(core_path.read_bytes())
    core["request_digest"] = _digest_path_bytes(request_bytes)
    core["configuration_id"] = config_digest
    core["run_manifest_digest"] = _digest(run_path)
    core["core_digest"] = canonical.content_id(core, "core_digest")
    core_path.write_bytes(canonical.dumps(core))

    assert bundle_module._is_legacy_descriptor_mismatch(
        bundle, config_record=config, descriptor_digest=known["sealed_provider_digest"]
    ) is True
    from audio_bench import ledger as ledger_module
    assert ledger_module._is_legacy_descriptor_mismatch(
        config, run_digest=known["sealed_provider_digest"]
    ) is True
    monkeypatch.setattr(bundle_module, "_is_legacy_descriptor_mismatch", lambda *args, **kwargs: True)
    report = validate_bundle(bundle)
    assert any("preserved legacy bundle identity" in warning for warning in report.warnings)


def test_verify_attempt_rejects_substituted_config(tmp_path):
    bundle = _fake_bundle(tmp_path)
    attempt = bundle / "runs/00000000-0000-4000-8000-000000000002/00000000-0000-4000-8000-000000000003"
    config = json.loads((attempt / "effective-config.json").read_bytes())
    config["processors"][0]["settings"] = {"evil": True}
    payload = canonical.dumps(config)
    (attempt / "effective-config.json").write_bytes(payload)
    # keep run.configuration_id stale -> should fail on config bytes mismatch
    with pytest.raises(ValidationError, match="effective config bytes do not match"):
        verify_attempt(attempt)


def test_verify_attempt_rejects_changed_asset_descriptor_bytes(tmp_path):
    bundle = _fake_bundle(tmp_path)
    attempt = bundle / "runs/00000000-0000-4000-8000-000000000002/00000000-0000-4000-8000-000000000003"
    descriptor = json.loads((attempt / "provider-descriptor.json").read_bytes())
    descriptor["implementation_version"] = "tampered"
    (attempt / "provider-descriptor.json").write_bytes(canonical.dumps(descriptor))
    with pytest.raises(ValidationError, match="provider descriptor bytes do not match"):
        verify_attempt(attempt)


def test_smoke_rejects_stale_runtime_descriptor(monkeypatch, tmp_path):
    import audio_bench.smoke as smoke

    repo = tmp_path / "repo"
    (repo / "manifests/synthetic/synthetic-16k-v1").mkdir(parents=True)
    (repo / "suites/synthetic-smoke-v1").mkdir(parents=True)
    (repo / "schemas/sdk/providers").mkdir(parents=True)
    (repo / "schema_data/sdk/providers").mkdir(parents=True)
    (repo / "registry").mkdir(parents=True)
    (repo / "locks").mkdir(parents=True)
    (repo / "native/src").mkdir(parents=True)
    (repo / "src/audio_bench").mkdir(parents=True)
    (repo / "deps").mkdir(parents=True)
    (repo / "toolchain-lock.json").write_text("{}")
    (repo / "deps/lock.json").write_text("{}")
    (repo / "pyproject.toml").write_text("")
    (repo / "schemas/index.json").write_text("{}")
    (repo / "native/CMakeLists.txt").write_text("")
    (repo / "native/src/provider_plugin.hpp").write_text("")
    (repo / "registry/catalog.json").write_text('{"providers":[]}')
    for n in ["d1","d2","d3"]:
        (repo / f"locks/{n}.lock").write_text("")
    (repo / "suites/synthetic-smoke-v1/cohort.json").write_bytes(canonical.dumps({"comparison_cohort_id":"sha256:"+"0"*64,"metric_set":[{"metric_id":"si_sdr"}]}))
    (repo / "suites/synthetic-smoke-v1/preprocessing-recipe.json").write_bytes(b"{}")
    (repo / "suites/synthetic-smoke-v1/alignment-recipe.json").write_bytes(b"{}")
    (repo / "manifests/synthetic/synthetic-16k-v1/dataset.json").write_bytes(canonical.dumps({"rights":{"evaluation":{"decision":"allowed"}}}))
    (repo / "manifests/synthetic/synthetic-16k-v1/case-set.json").write_bytes(canonical.dumps({"cases":[{"case_id":"c1"}]}))
    (repo / "manifests/synthetic/synthetic-16k-v1/cases-0000.jsonl").write_bytes(canonical.dumps({"case_id":"c1"})+b"\n")
    (repo / "manifests/synthetic/synthetic-16k-v1/scored-intervals.json").write_bytes(canonical.dumps({"entries":[{"case_id":"c1"}]}))

    sdk_prefix = tmp_path / "sdk/audio-sdk-0.1.0"
    (sdk_prefix / "bin").mkdir(parents=True)
    # No authoritative descriptor in sdk_prefix/share: fallback to packaged schema_data, which is stale.
    driver_desc = {"schema_id":"audio-sdk/descriptor/0.1","contract_version":"0.1","provider_id":"dsp.highpass80.v0","implementation_id":"x","implementation_version":"1","source_revision":None,"source_digest":"sha256:"+"1"*64,"configuration_schema_digest":"sha256:"+"2"*64,"supported_formats":[{"sample_format":"f32","sample_rate_hz":16000,"channels":1,"frame_samples":160}],"native_hop_samples":160,"buffering_delay_samples":0,"edge_exclusions":{"start_samples":0,"end_samples":0},"max_drain_calls":1,"callback_safe":False,"execution_modes":[2],"required_assets":[],"upstream":{"name":"x","license":"MPL-2.0","notice_path":"N"},"platform":{"architectures":["arm64"],"cpu_requirements":"none"}}
    stale = dict(driver_desc)
    stale["upstream"] = {"name":"x","license":"BSD-3-Clause","notice_path":"OLD"}
    (repo / "schema_data/sdk/providers/dsp.highpass80.v0.descriptor.json").write_bytes(canonical.dumps(stale))
    (repo / "schemas/sdk/providers/dsp.highpass80.v0.descriptor.json").write_bytes(canonical.dumps(stale))

    native = tmp_path / "native"
    native.mkdir()
    (native / "audio_bench_collect").write_text("")
    (native / "audio_bench_driver").write_text("")

    cfg = {"schema_id":"audio-sdk/effective-config/0.1","application_contract":"audio-sdk/application/0.1","provider_contract":"0.1","descriptor_digest":"sha256:"+hashlib.sha256(canonical.dumps(driver_desc)).hexdigest(),"engine":"reference.sequential.v0","execution_mode":2,"worker_count":0,"input_queue_capacity":0,"output_queue_capacity":0,"precision":"f32","adaptation":"off","resampling":"none","batching":False,"clipping_policy":"clamp","float_to_int_policy":"round","input":{"sample_format":"f32","sample_rate_hz":16000,"channels":1,"frame_samples":160},"processors":[{"id":"dsp.highpass80.v0","asset_hashes":[],"settings":{}}]}

    def fake_run(cmd, **kw):
        cmd = list(cmd)
        if cmd[:1] == ["uname"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="arm\n", stderr="")
        if cmd[:1] == ["file"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=b"Mach-O 64-bit executable arm64\n", stderr=b"")
        if "--effective-config" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=canonical.dumps(cfg).decode()+ "\n", stderr="")
        if "--descriptor" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=canonical.dumps(driver_desc).decode()+ "\n", stderr="")
        raise AssertionError(cmd)
    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    monkeypatch.setattr(smoke.platform, "platform", lambda: "test")
    monkeypatch.setattr(smoke.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(smoke.platform, "python_version", lambda: "3.12.16")
    monkeypatch.setattr(smoke.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(smoke, "_verify_python_environment", lambda repo: {})
    monkeypatch.setattr(smoke, "_verify_sdk_snapshot", lambda p,r: {"sha256":"sha256:"+"3"*64,"build_id":"b"})

    with pytest.raises(ValidationError, match="pinned provider descriptor does not match the driver's registered descriptor"):
        smoke.run_sdk_smoke(tmp_path/"out", native_build=native, sdk_prefix=sdk_prefix, repository=repo)


def test_smoke_rejects_substituted_plugin_descriptor(monkeypatch, tmp_path):
    import audio_bench.smoke as smoke

    repo = tmp_path / "repo"
    for d in ["manifests/synthetic/synthetic-16k-v1","suites/synthetic-smoke-v1","schemas/sdk/providers","schema_data/sdk/providers","registry","locks","native/src","src/audio_bench","deps"]:
        (repo/d).mkdir(parents=True)
    for f, c in [("toolchain-lock.json","{}"),("deps/lock.json","{}"),("pyproject.toml",""),("schemas/index.json","{}"),("native/CMakeLists.txt",""),("native/src/provider_plugin.hpp",""),("registry/catalog.json",'{"providers":[]}')]:
        (repo/f).write_text(c)
    for n in ["d1","d2","d3"]:
        (repo/f"locks/{n}.lock").write_text("")
    (repo/"suites/synthetic-smoke-v1/cohort.json").write_bytes(canonical.dumps({"comparison_cohort_id":"sha256:"+"0"*64,"metric_set":[{"metric_id":"si_sdr"}]}))
    (repo/"suites/synthetic-smoke-v1/preprocessing-recipe.json").write_bytes(b"{}")
    (repo/"suites/synthetic-smoke-v1/alignment-recipe.json").write_bytes(b"{}")
    (repo/"manifests/synthetic/synthetic-16k-v1/dataset.json").write_bytes(canonical.dumps({"rights":{"evaluation":{"decision":"allowed"}}}))
    (repo/"manifests/synthetic/synthetic-16k-v1/case-set.json").write_bytes(canonical.dumps({"cases":[{"case_id":"c1"}]}))
    (repo/"manifests/synthetic/synthetic-16k-v1/cases-0000.jsonl").write_bytes(canonical.dumps({"case_id":"c1"})+b"\n")
    (repo/"manifests/synthetic/synthetic-16k-v1/scored-intervals.json").write_bytes(canonical.dumps({"entries":[{"case_id":"c1"}]}))

    sdk_prefix = tmp_path / "sdk/audio-sdk-0.1.0"
    (sdk_prefix / "bin").mkdir(parents=True)
    driver_desc = {"schema_id":"audio-sdk/descriptor/0.1","contract_version":"0.1","provider_id":"bench.test.fake.v0","implementation_id":"x","implementation_version":"1","source_revision":None,"source_digest":"sha256:"+"1"*64,"configuration_schema_digest":"sha256:"+"2"*64,"supported_formats":[{"sample_format":"f32","sample_rate_hz":16000,"channels":1,"frame_samples":160}],"native_hop_samples":160,"buffering_delay_samples":0,"edge_exclusions":{"start_samples":0,"end_samples":0},"max_drain_calls":1,"callback_safe":False,"execution_modes":[2],"required_assets":[],"upstream":{"name":"x","license":"MIT","notice_path":"N"},"platform":{"architectures":["arm64"],"cpu_requirements":"none"}}
    plugin_desc = dict(driver_desc); plugin_desc["implementation_version"]="tampered"
    plugin_desc_path = tmp_path / "plugin.descriptor.json"
    plugin_desc_path.write_bytes(canonical.dumps(plugin_desc))
    plugin_path = tmp_path / "libplugin.so"
    plugin_path.write_bytes(b"fake")

    native = tmp_path / "native"; native.mkdir()
    (native / "audio_bench_collect").write_text("")
    (native / "audio_bench_driver").write_text("")

    cfg = {"schema_id":"audio-sdk/effective-config/0.1","application_contract":"audio-sdk/application/0.1","provider_contract":"0.1","descriptor_digest":"sha256:"+hashlib.sha256(canonical.dumps(driver_desc)).hexdigest(),"engine":"reference.sequential.v0","execution_mode":2,"worker_count":0,"input_queue_capacity":0,"output_queue_capacity":0,"precision":"f32","adaptation":"off","resampling":"none","batching":False,"clipping_policy":"clamp","float_to_int_policy":"round","input":{"sample_format":"f32","sample_rate_hz":16000,"channels":1,"frame_samples":160},"processors":[{"id":"bench.test.fake.v0","asset_hashes":[],"settings":{}}]}

    def fake_run(cmd, **kw):
        cmd=list(cmd)
        if cmd[:1]==["uname"]:
            return subprocess.CompletedProcess(cmd,0,stdout="arm\n",stderr="")
        if "--effective-config" in cmd:
            return subprocess.CompletedProcess(cmd,0,stdout=canonical.dumps(cfg).decode()+"\n",stderr="")
        if "--descriptor" in cmd:
            return subprocess.CompletedProcess(cmd,0,stdout=canonical.dumps(driver_desc).decode()+"\n",stderr="")
        raise AssertionError(cmd)
    monkeypatch.setattr(smoke.subprocess,"run",fake_run)
    monkeypatch.setattr(smoke.platform,"platform",lambda:"test")
    monkeypatch.setattr(smoke.platform,"machine",lambda:"arm64")
    monkeypatch.setattr(smoke.platform,"python_version",lambda:"3.12.16")
    monkeypatch.setattr(smoke.platform,"system",lambda:"Darwin")
    monkeypatch.setattr(smoke,"_verify_python_environment",lambda repo:{})
    monkeypatch.setattr(smoke,"_verify_sdk_snapshot",lambda p,r:{"sha256":"sha256:"+"3"*64,"build_id":"b"})

    with pytest.raises(ValidationError, match="authoritative SDK provider descriptor does not match|driver"):
        smoke.run_sdk_smoke(tmp_path/"out", native_build=native, sdk_prefix=sdk_prefix, repository=repo,
                            provider_id="bench.test.fake.v0", plugin_path=plugin_path, descriptor_path=plugin_desc_path)

def test_validate_bundle_rejects_inconsistent_but_valid_looking_bundle(tmp_path):
    bundle = _fake_bundle(tmp_path)
    # make request matrix point to descriptor digest that doesn't exist in sealed descriptor bytes
    req = json.loads((bundle / "requests/req.json").read_bytes())
    req["matrix"][0]["provider_digest"] = "sha256:" + "0" * 64
    (bundle / "requests/req.json").write_bytes(canonical.dumps(req))
    report = validate_bundle(bundle)
    assert not report.valid


def test_verify_attempt_rejects_changed_asset_bytes(tmp_path):
    bundle = _fake_bundle(tmp_path)
    attempt = bundle / "runs/00000000-0000-4000-8000-000000000002/00000000-0000-4000-8000-000000000003"
    # add an extra asset file and mutate it; inventory/core should catch? simplest: change existing file bytes without updating inventory
    (attempt / "summary.json").write_bytes(canonical.dumps({"schema_id": "audio-bench/summary/0.1", "tampered": True}))
    with pytest.raises(ValidationError):
        verify_attempt(attempt)
