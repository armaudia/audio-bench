# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""VoiceBank preparation, sealing and paired-comparison regressions."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from audio_bench import canonical, voicebank
from audio_bench.bundle import validate_bundle
from audio_bench.errors import ValidationError
from audio_bench.schemas import Validator

ROOT = Path(__file__).resolve().parents[2]
NATIVE_BUILD = Path(os.environ.get("AUDIO_BENCH_NATIVE_BUILD", ROOT / "build/ci/native"))
SDK_PREFIX = Path(os.environ.get("AUDIO_SDK_PREFIX", ROOT / "build/ci/sdk/audio-sdk-0.1.0"))
SAMPLES = 48000


def _sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _write_cache(tmp_path: Path) -> tuple[Path, list[dict]]:
    cache = tmp_path / "cache" / voicebank.DATASET_ID
    clean_dir = cache / "clean_testset_wav" / "clean_testset_wav"
    noisy_dir = cache / "noisy_testset_wav" / "noisy_testset_wav"
    clean_dir.mkdir(parents=True)
    noisy_dir.mkdir(parents=True)
    (cache / "RIGHTS_NOTICE.json").write_text(
        json.dumps({"dataset_id": voicebank.DATASET_ID}), encoding="utf-8"
    )
    rng = np.random.default_rng(7)
    time = np.arange(SAMPLES, dtype=np.float64) / 48000.0
    records = []
    for index in range(2):
        case_id = f"p232_{index + 1:03d}"
        clean = 0.08 * np.sin(2.0 * np.pi * (180.0 + index * 20.0) * time)
        noisy = clean + 0.01 * rng.standard_normal(SAMPLES)
        clean_path = clean_dir / f"{case_id}.wav"
        noisy_path = noisy_dir / f"{case_id}.wav"
        sf.write(str(clean_path), clean.astype(np.float32), 48000, subtype="PCM_16")
        sf.write(str(noisy_path), noisy.astype(np.float32), 48000, subtype="PCM_16")
        records.append(
            {
                "case_id": case_id,
                "channels": 1,
                "clean": {
                    "archive_member": f"clean_testset_wav/{case_id}.wav",
                    "bytes": clean_path.stat().st_size,
                    "sha256": _sha(clean_path),
                },
                "noisy": {
                    "archive_member": f"noisy_testset_wav/{case_id}.wav",
                    "bytes": noisy_path.stat().st_size,
                    "sha256": _sha(noisy_path),
                },
                "sample_count": SAMPLES,
                "sample_rate_hz": 48000,
                "speaker_id": "p232",
            }
        )
    return tmp_path / "cache", records


def _write_manifest(tmp_path: Path, records: list[dict]) -> tuple[Path, Path]:
    cases = tmp_path / "cases-0000.jsonl"
    cases.write_bytes(canonical.jsonl_bytes(records))
    provenance = tmp_path / "provenance.json"
    provenance.write_text(
        json.dumps(
            {
                "schema_id": "audio-bench/paired-corpus-provenance/0.1",
                "case_manifest_sha256": _sha(cases),
                "archives": [
                    {
                        "id": "clean_testset_wav",
                        "filename": "clean_testset_wav.zip",
                        "url": "https://example.invalid/clean.zip",
                        "sha256": "sha256:" + "1" * 64,
                        "bytes": 1,
                    },
                    {
                        "id": "noisy_testset_wav",
                        "filename": "noisy_testset_wav.zip",
                        "url": "https://example.invalid/noisy.zip",
                        "sha256": "sha256:" + "2" * 64,
                        "bytes": 2,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return cases, provenance


def _prepare(tmp_path: Path, cache: Path, records: list[dict], output: Path | None = None) -> Path:
    cases, provenance = _write_manifest(tmp_path, records)
    output = output or tmp_path / "prepared"
    voicebank.prepare_dataset(
        cache_root=cache,
        output=output,
        repository=ROOT,
        cases_manifest=cases,
        provenance_path=provenance,
        rights_path=ROOT / "manifests/voicebank.status.json",
        expected_cases=len(records),
    )
    return output


@pytest.fixture()
def setup(tmp_path):
    cache, records = _write_cache(tmp_path)
    return tmp_path, cache, records


def test_catalog_lists_the_voicebank_candidates():
    from audio_bench.registry import load_catalog

    catalog = load_catalog(ROOT / "registry/catalog.json")
    ids = {entry["id"] for entry in catalog["entries"]}
    assert {"speex.ns.v0", "enh.wiener-reference.v0",
            "bench.control.voicebank-passthrough.v0"} <= ids


def test_prepare_is_deterministic_and_schema_valid(setup):
    tmp_path, cache, records = setup
    first = _prepare(tmp_path, cache, records)
    second = _prepare(tmp_path, cache, records, output=tmp_path / "prepared-2")
    validator = Validator()
    dataset = canonical.require_canonical((first / "dataset.json").read_bytes())
    validator.validate("dataset", dataset)
    cases = canonical.parse_jsonl((first / "cases-0000.jsonl").read_bytes())
    assert [row["case_id"] for row in cases] == ["p232_001", "p232_002"]
    for row in cases:
        validator.validate("case", row)
        assert row["sample_rate_hz"] == 16000
        assert row["sample_count"] == "16000"
    assert len(canonical.parse_jsonl((first / "files-0000.jsonl").read_bytes())) == 4
    assert dataset["rights"]["evaluation"]["decision"] == "allowed"
    assert dataset["rights"]["redistribution"]["decision"] == "denied"
    assert dataset["rights"]["public_playback"]["decision"] == "denied"
    for name in (
        "dataset.json",
        "cases-0000.jsonl",
        "files-0000.jsonl",
        "case-set.json",
        "scored-intervals.json",
        "cohort.json",
        "preprocessing-recipe.json",
        "alignment-recipe.json",
    ):
        assert (first / name).read_bytes() == (second / name).read_bytes()
    for path in sorted((first / "audio").glob("*.wav")):
        assert path.read_bytes() == (second / "audio" / path.name).read_bytes()


def test_prepare_rejects_tampered_source_audio(setup):
    tmp_path, cache, records = setup
    victim = cache / voicebank.DATASET_ID / "noisy_testset_wav/noisy_testset_wav/p232_001.wav"
    victim.write_bytes(victim.read_bytes() + b"x")
    with pytest.raises(ValidationError, match="digest mismatch"):
        _prepare(tmp_path, cache, records)


def test_prepare_rejects_denied_rights(setup):
    tmp_path, cache, records = setup
    status = json.loads((ROOT / "manifests/voicebank.status.json").read_text())
    status["rights"]["evaluation"] = "denied"
    rights = tmp_path / "status.json"
    rights.write_text(json.dumps(status))
    cases, provenance = _write_manifest(tmp_path, records)
    with pytest.raises(ValidationError, match="rights"):
        voicebank.prepare_dataset(
            cache_root=cache,
            output=tmp_path / "out",
            repository=ROOT,
            cases_manifest=cases,
            provenance_path=provenance,
            rights_path=rights,
            expected_cases=2,
        )


def test_prepare_rejects_existing_output(setup):
    tmp_path, cache, records = setup
    output = _prepare(tmp_path, cache, records)
    with pytest.raises(ValidationError, match="fresh/empty"):
        _prepare(tmp_path, cache, records, output=output)


def _native_ready() -> bool:
    return (
        (NATIVE_BUILD / "audio_bench_collect").is_file()
        and (NATIVE_BUILD / "audio_bench_driver").is_file()
        and (NATIVE_BUILD / "candidates/audio_bench_control_provider.so").is_file()
        and (SDK_PREFIX / "include/audio_sdk/provider_v0.h").is_file()
    )


@pytest.mark.sdk
@pytest.mark.skipif(not _native_ready(), reason="native build or candidate plugins are absent")
def test_run_seals_control_and_candidate_with_paired_deltas(setup):
    tmp_path, cache, records = setup
    prepared = _prepare(tmp_path, cache, records)
    control = tmp_path / "control"
    candidate = tmp_path / "candidate"
    voicebank.run_candidate(
        control,
        dataset_dir=prepared,
        native_build=NATIVE_BUILD,
        sdk_prefix=SDK_PREFIX,
        provider_id="bench.control.voicebank-passthrough.v0",
        label="control",
        plugin_path=NATIVE_BUILD / "candidates/audio_bench_control_provider.so",
        workload_shape_id="control.passthrough.v1",
        control_id="voicebank-control",
        ablation_id="voicebank-control-reference",
        repository=ROOT,
    )
    report = validate_bundle(control)
    assert report.valid, report.errors
    voicebank.run_candidate(
        candidate,
        dataset_dir=prepared,
        native_build=NATIVE_BUILD,
        sdk_prefix=SDK_PREFIX,
        provider_id="speex.ns.v0",
        label="speex",
        baseline_bundle=control,
        repository=ROOT,
    )
    report = validate_bundle(candidate)
    assert report.valid, report.errors
    from audio_bench import ledger

    attempt = ledger.find_attempts(candidate)[0]
    deltas = canonical.parse_jsonl((attempt / "paired-deltas.jsonl").read_bytes())
    assert {row["metric_id"] for row in deltas} == set(voicebank.METRIC_IDS)
    assert all(row["candidate_configuration_id"] != row["baseline_configuration_id"] for row in deltas)
    summary = canonical.require_canonical((attempt / "summary.json").read_bytes())
    assert summary["complete"] is True
    assert summary["paired_delta_count"] == "4"
    reproduced = voicebank.verify_reproduction(
        pairs=[("speex", candidate, candidate)], output=tmp_path / "reproduction"
    )
    assert reproduced["all_matched"] is True

    comparison = voicebank.compare_bundles(
        baseline=control,
        candidates=[("speex", candidate)],
        output=tmp_path / "comparison",
    )
    assert comparison["case_count"] == "2"
    assert len(comparison["candidates"]) == 1
    assert all(item["paired_delta"]["finite_pair_count"] == "2" for item in comparison["candidates"][0]["metrics"])
    for name in ("comparison.json", "comparison.csv", "comparison.md"):
        assert (tmp_path / "comparison" / name).is_file()
    import csv as csv_module

    with (tmp_path / "comparison/comparison.csv").open(newline="") as handle:
        parsed = list(csv_module.DictReader(handle))
    assert len(parsed) == 4
    assert set(parsed[0]) == {
        "candidate", "metric_id", "mean", "median", "finite_count", "delta", "ci_low",
        "ci_high", "pairs", "excluded", "complete", "label",
    }
    assert json.loads(parsed[0]["excluded"])["missing"] == "0"
    with pytest.raises(ValidationError, match="no sealed paired deltas"):
        voicebank.compare_bundles(
            baseline=control, candidates=[("control", control)], output=tmp_path / "bad"
        )

    exported = voicebank.export_per_case(
        baseline=control,
        candidates=[("speex", candidate)],
        output=tmp_path / "per-case",
    )
    assert exported["observations"] == 16
    assert exported["paired_deltas"] == 4
    index = json.loads((tmp_path / "per-case/index.json").read_text())
    assert index["audio_included"] is False
    assert index["public_playback"] == "not_authorized"
    assert index["candidates"][1]["label"] == "speex"
    assert sorted(path.name for path in (tmp_path / "per-case").iterdir()) == [
        "index.json",
        "noisy-control.observations.jsonl",
        "noisy-control.paired-deltas.jsonl",
        "noisy-control.score-rows.jsonl",
        "speex.observations.jsonl",
        "speex.paired-deltas.jsonl",
        "speex.score-rows.jsonl",
    ]
    projected = canonical.parse_jsonl(
        (tmp_path / "per-case/speex.score-rows.jsonl").read_bytes()
    )
    assert projected[0]["schema_id"] == "audio-bench/public-score-row/0.1"
    assert "attempt_id" in projected[0] and "run_id" in projected[0]
    assert str(tmp_path) not in (tmp_path / "per-case/index.json").read_text()
    assert index["candidates"][1]["provider_id"] == "speex.ns.v0"
    for bad_label in ("../escape", "/tmp/p1-escape", "bad/label", "", "UPPER"):
        with pytest.raises(ValidationError, match="bounded identifier"):
            voicebank.export_per_case(
                baseline=control,
                candidates=[(bad_label, candidate)],
                output=tmp_path / f"bad-{abs(hash(bad_label))}",
            )
    bad_baseline = tmp_path / "bad-baseline"
    with pytest.raises(ValidationError, match="baseline must be the sealed noisy control"):
        voicebank.export_per_case(
            baseline=candidate, candidates=[("speex", candidate)], output=bad_baseline
        )
    assert not bad_baseline.exists()
    with pytest.raises(ValidationError, match="does not match provider"):
        voicebank.export_per_case(
            baseline=control, candidates=[("speex", control)], output=tmp_path / "bad-provider"
        )
    with pytest.raises(ValidationError, match="baseline must be the sealed VoiceBank noisy control"):
        voicebank.compare_bundles(
            baseline=candidate, candidates=[("speex", control)], output=tmp_path / "bad-compare"
        )

    from audio_bench.report import build_report

    report = build_report(candidate, tmp_path / "report")
    assert report["media_bytes"] == 0
    assert report["rows"] == 1
    assert (tmp_path / "report/data/rows.csv").is_file()

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_site_results", ROOT / "scripts/build_site_results.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    site_row = module.result_from_bundle(candidate)
    assert site_row["task"] == "Noise cancellation"
    assert site_row["case_count"] == 2
    assert site_row["suite_id"] == "voicebank-demand-paired-v1"
    assert any(metric.get("paired_delta") is not None for metric in site_row["metrics"])
    deltas_path = attempt / "paired-deltas.jsonl"
    sealed = canonical.parse_jsonl(deltas_path.read_bytes())
    assert site_row["baseline"]["configuration_id"] == sealed[0]["baseline_configuration_id"]
    assert site_row["baseline"]["configuration_id"] != site_row["evidence"]["configuration_id"]
    control_row = module.result_from_bundle(control)
    assert control_row["baseline"]["configuration_id"] == control_row["evidence"]["configuration_id"]
    unpaired = tmp_path / "unpaired"
    voicebank.run_candidate(
        unpaired,
        dataset_dir=prepared,
        native_build=NATIVE_BUILD,
        sdk_prefix=SDK_PREFIX,
        provider_id="speex.ns.v0",
        label="unpaired",
        repository=ROOT,
    )
    with pytest.raises(ValueError, match="require sealed paired deltas"):
        module.result_from_bundle(unpaired)
    with pytest.raises(ValueError, match="different baseline"):
        module.voicebank_baseline_configuration(
            {
                "stoi": {"baseline_configuration_id": "sha256:" + "1" * 64},
                "estoi": {"baseline_configuration_id": "sha256:" + "2" * 64},
            },
            "sha256:" + "3" * 64,
        )


def test_comparison_identity_helper_rejects_mixed_cohorts_and_revisions():
    digest = lambda tag: "sha256:" + (tag * 64)[:64]
    baseline_dataset = {"dataset_id": digest("a")}
    baseline_cohort = {
        "comparison_cohort_id": digest("b"),
        "metric_set": [{"metric_id": "stoi", "metric_revision": "v1"}],
    }
    same = {
        "dataset": {**baseline_dataset},
        "cohort": {**baseline_cohort},
        "run": {"comparison_cohort_id": digest("b")},
    }
    voicebank._require_same_comparison_identity(
        baseline_dataset=baseline_dataset,
        baseline_cohort=baseline_cohort,
        label="ok",
        **same,
    )
    with pytest.raises(ValidationError, match="different dataset"):
        voicebank._require_same_comparison_identity(
            baseline_dataset=baseline_dataset,
            baseline_cohort=baseline_cohort,
            dataset={"dataset_id": digest("c")},
            cohort=same["cohort"],
            run=same["run"],
            label="bad",
        )
    with pytest.raises(ValidationError, match="different comparison cohort"):
        voicebank._require_same_comparison_identity(
            baseline_dataset=baseline_dataset,
            baseline_cohort=baseline_cohort,
            dataset=baseline_dataset,
            cohort={"comparison_cohort_id": digest("c"), "metric_set": baseline_cohort["metric_set"]},
            run=same["run"],
            label="bad",
        )
    with pytest.raises(ValidationError, match="metric revisions"):
        voicebank._require_same_comparison_identity(
            baseline_dataset=baseline_dataset,
            baseline_cohort=baseline_cohort,
            dataset=baseline_dataset,
            cohort={
                "comparison_cohort_id": digest("b"),
                "metric_set": [{"metric_id": "stoi", "metric_revision": "v2"}],
            },
            run=same["run"],
            label="bad",
        )


def test_float_tolerance_and_status_are_checked():
    row = {
        "case_id": "a",
        "metric_id": "stoi",
        "execution_status": "passed",
        "reason": None,
        "value": 0.5,
    }
    assert voicebank._metric_rows_match([row], [{**row, "value": 0.5 + 5e-10}])
    assert not voicebank._metric_rows_match([row], [{**row, "value": 0.5 + 5e-9}])
    assert not voicebank._metric_rows_match(
        [row], [{**row, "execution_status": "failed", "reason": "backend_failure"}]
    )
    with pytest.raises(ValidationError, match="at least one"):
        voicebank.verify_reproduction(pairs=[], output=Path("/tmp/never-written"))


@pytest.mark.sdk
@pytest.mark.skipif(not _native_ready(), reason="native build or candidate plugins are absent")
def test_comparison_rejects_foreign_baseline(setup):
    tmp_path, cache, records = setup
    prepared = _prepare(tmp_path, cache, records)
    control = tmp_path / "control"
    voicebank.run_candidate(
        control,
        dataset_dir=prepared,
        native_build=NATIVE_BUILD,
        sdk_prefix=SDK_PREFIX,
        provider_id="bench.control.voicebank-passthrough.v0",
        label="control",
        plugin_path=NATIVE_BUILD / "candidates/audio_bench_control_provider.so",
        workload_shape_id="control.passthrough.v1",
        control_id="voicebank-control",
        ablation_id="voicebank-control-reference",
        repository=ROOT,
    )
    with pytest.raises(ValidationError, match="paired baseline bundle is invalid"):
        voicebank.run_candidate(
            tmp_path / "candidate",
            dataset_dir=prepared,
            native_build=NATIVE_BUILD,
            sdk_prefix=SDK_PREFIX,
            provider_id="speex.ns.v0",
            label="speex",
            baseline_bundle=tmp_path / "missing",
            repository=ROOT,
        )
