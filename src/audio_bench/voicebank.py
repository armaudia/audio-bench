# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Sealed VoiceBank+DEMAND paired comparison.

Two entry points:

* :func:`prepare_dataset` derives a frozen 16 kHz paired dataset from the verified 48 kHz
  corpus cache. Audio, manifests and recipes stay in a local build directory; source audio is
  never written into Git, Pages, artifacts or results.
* :func:`run_candidate` executes one provider over the frozen cohort and seals a bundle with
  observations, context-bound score rows, outputs and (optionally) ``paired-delta/0.1`` records.

The legacy ``scripts/evaluate_voicebank.py`` runner stays research-only. This module always uses
``audio_bench.aggregate.paired_summary()`` and therefore the frozen bootstrap constants.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import platform
import re
import shutil
import sys
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

from . import aggregate, audio, canonical, ledger, metrics, workloads
from .errors import ValidationError
from .manifests import make_case_set, make_intervals
from .schemas import (
    Validator,
    case_inventory_digest,
    dataset_content_id,
    verify_dataset_identity,
)
from .scoring import case_input_from_arrays, score_case
from .smoke import (
    _FailurePreservingWorkspace,
    _digest_file,
    _implementation_digest,
    _reconstruct_output,
    _utc_now,
    _verify_python_environment,
    _verify_sdk_snapshot,
)

DATASET_ID = "voicebank-demand-test-v1"
SUITE_ID = "voicebank-demand-paired-v1"
TASK = "noise_suppression.voicebank-demand.v1"
METRIC_IDS = ("si_sdr_db", "si_sdr_improvement_db", "stoi", "estoi")
SOURCE_RATE = 48000
CASE_COUNT = 824
CASES_MANIFEST = Path("manifests/voicebank-demand/voicebank-demand-test-v1/cases-0000.jsonl")
PROVENANCE = Path("manifests/voicebank-demand/voicebank-demand-test-v1/provenance.json")
RIGHTS_STATUS = Path("manifests/voicebank.status.json")
PROTOCOL = Path("suites/voicebank-demand-paired-v1/protocol.json")
REFERENCE_ARCHIVE = "noisy_testset_wav"
CONTROL_PROVIDER_ID = "bench.control.voicebank-passthrough.v0"
LABEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
EXPECTED_RESAMPLING = (
    "scipy.signal.resample_poly(up=1, down=3, window=('kaiser', 5.0), padtype='constant')"
)

BUNDLE_INPUTS = (
    "dataset.json",
    "cases-0000.jsonl",
    "files-0000.jsonl",
    "case-set.json",
    "scored-intervals.json",
    "cohort.json",
)
RECIPE_COPIES = (
    ("preprocessing-recipe.json", "recipe-preprocessing.json"),
    ("alignment-recipe.json", "recipe-alignment.json"),
)


def _source_root() -> Path:
    root = Path(__file__).resolve().parents[2]
    return root if (root / CASES_MANIFEST).is_file() else Path(__file__).resolve().parent / "runtime_data"


def _rights_entry(status: Mapping[str, Any], decision: str, *, evidence_ref: str | None = None) -> dict[str, str]:
    rights = status["rights"]
    reviewed_at = str(rights.get("reviewed_at", "1970-01-01"))
    if len(reviewed_at) == 10:
        reviewed_at += "T00:00:00Z"
    return {
        "decision": decision,
        "evidence_ref": evidence_ref or "manifests/voicebank.status.json",
        "reviewer": str(rights.get("reviewer", "unassigned role")),
        "reviewed_at": reviewed_at,
    }


def _metric_set(repository: Path) -> list[dict[str, Any]]:
    code = _digest_file(repository / "src/audio_bench/metrics.py")
    lock = _digest_file(repository / "locks/requirements-ci.txt")
    return [
        {
            "metric_id": metric_id,
            "metric_revision": metrics.METRICS[metric_id].revision,
            "code_digest": code,
            "lock_digest": lock,
            "settings_digest": canonical.digest_of(metrics.METRICS[metric_id].settings),
        }
        for metric_id in METRIC_IDS
    ]


def _read_48k(path: Path) -> np.ndarray:
    samples, rate = sf.read(str(path), dtype="float32", always_2d=True)
    if rate != SOURCE_RATE or samples.shape[1] != 1 or not np.isfinite(samples).all():
        raise ValidationError(f"expected 48 kHz mono finite PCM: {path}", path=str(path))
    return np.ascontiguousarray(samples[:, 0], dtype=np.float32)


def resample_16k(samples: np.ndarray) -> np.ndarray:
    """Frozen protocol resampler: 48 kHz -> 16 kHz rational polyphase, no extra filtering."""
    result = resample_poly(
        np.asarray(samples, dtype=np.float64), 1, 3, window=("kaiser", 5.0), padtype="constant"
    )
    result = np.asarray(result, dtype=np.float32)
    if not len(result) or not np.isfinite(result).all():
        raise ValidationError("resampled audio is empty or non-finite")
    return result


def prepare_dataset(
    *,
    cache_root: Path,
    output: Path,
    repository: Path | None = None,
    cases_manifest: Path | None = None,
    provenance_path: Path | None = None,
    rights_path: Path | None = None,
    audio_root: Path | None = None,
    expected_cases: int = CASE_COUNT,
) -> dict[str, Any]:
    """Write frozen 16 kHz paired WAVs plus dataset/case/interval/cohort/recipe manifests."""
    repository = repository or _source_root()
    cases_manifest = cases_manifest or repository / CASES_MANIFEST
    provenance_path = provenance_path or repository / PROVENANCE
    rights_path = rights_path or repository / RIGHTS_STATUS
    protocol_path = repository / PROTOCOL
    audio_root = audio_root or cache_root / DATASET_ID
    validator = Validator()

    status = json.loads(rights_path.read_text(encoding="utf-8"))
    if status.get("status") != "allowed" or status.get("rights", {}).get("evaluation") != "allowed":
        raise ValidationError("VoiceBank evaluation is disabled by the repository rights gate")
    provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    if provenance.get("schema_id") != "audio-bench/paired-corpus-provenance/0.1":
        raise ValidationError("unsupported VoiceBank provenance schema")
    if provenance.get("case_manifest_sha256") != _digest_file(cases_manifest):
        raise ValidationError("VoiceBank case manifest does not match its pinned digest")
    protocol = json.loads(protocol_path.read_text(encoding="utf-8"))
    if protocol.get("dataset_id") != DATASET_ID or protocol.get("sample_rate_hz") != 16000:
        raise ValidationError("VoiceBank protocol does not describe the 16 kHz paired cohort")
    if protocol.get("resampling") != EXPECTED_RESAMPLING:
        raise ValidationError(
            "VoiceBank protocol resampling differs from the implemented 1/3 Kaiser resampler"
        )

    cases = canonical.parse_jsonl(cases_manifest.read_bytes())
    if len(cases) != expected_cases or len({case["case_id"] for case in cases}) != len(cases):
        raise ValidationError(f"VoiceBank cohort must contain {expected_cases} unique cases")
    clean_root = audio_root / "clean_testset_wav/clean_testset_wav"
    noisy_root = audio_root / "noisy_testset_wav/noisy_testset_wav"
    notice = audio_root / "RIGHTS_NOTICE.json"
    if not clean_root.is_dir() or not noisy_root.is_dir():
        raise ValidationError(f"verified VoiceBank cache is missing at {audio_root}")
    if not notice.is_file() or json.loads(notice.read_text(encoding="utf-8")).get("dataset_id") != DATASET_ID:
        raise ValidationError("VoiceBank cache lacks a matching attribution/rights notice")

    archives = {item["id"]: item for item in provenance["archives"]}
    division = archives.get(REFERENCE_ARCHIVE)
    if division is None:
        raise ValidationError("VoiceBank provenance lacks the noisy input archive")
    clean_archive = archives.get("clean_testset_wav")
    if clean_archive is None:
        raise ValidationError("VoiceBank provenance lacks the paired clean archive")

    if output.exists() and any(output.iterdir()):
        raise ValidationError(f"prepared dataset output must be fresh/empty: {output}")
    audio_dir = output / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    case_records: list[dict[str, Any]] = []
    file_records: list[dict[str, Any]] = []
    for case in cases:
        speaker = case["speaker_id"]
        session = f"{speaker}-test"
        clean_source = clean_root / Path(case["clean"]["archive_member"]).name
        noisy_source = noisy_root / Path(case["noisy"]["archive_member"]).name
        resampled: dict[str, np.ndarray] = {}
        for role, path, expectation in (
            ("clean", clean_source, case["clean"]),
            ("noisy", noisy_source, case["noisy"]),
        ):
            if not path.is_file():
                raise ValidationError(f"missing {role} source audio for {case['case_id']}", path=str(path))
            if _digest_file(path) != expectation["sha256"]:
                raise ValidationError(f"{role} source audio digest mismatch for {case['case_id']}")
            samples = resample_16k(_read_48k(path))
            resampled[role] = samples
            target = audio_dir / f"{case['case_id']}.{role}.wav"
            audio.write_wav(target, samples)
            if audio.pcm_digest(audio.read_wav(target)) != audio.pcm_digest(samples):
                raise ValidationError(f"decode round trip changed PCM identity for {target.name}")
            file_records.append(
                {
                    "schema_id": "audio-bench/asset-file/0.1",
                    "relative_path": f"audio/{target.name}",
                    "file_sha256": audio.encoded_digest(target),
                    "file_bytes": str(target.stat().st_size),
                    "decoded_pcm_sha256": audio.pcm_digest(samples),
                    "sample_rate_hz": audio.SAMPLE_RATE,
                    "channels": audio.CHANNELS,
                    "sample_count": str(len(samples)),
                    "case_id": case["case_id"],
                    "role": role,
                    "speaker_id": speaker,
                    "session_id": session,
                    "partition": "test",
                }
            )
        if len(resampled["clean"]) != len(resampled["noisy"]):
            raise ValidationError(f"resampled pair length differs for {case['case_id']}")
        case_records.append(
            {
                "schema_id": "audio-bench/case/0.1",
                "case_id": case["case_id"],
                "dataset_id": "sha256:" + "0" * 64,
                "source_path": case["noisy"]["archive_member"],
                "noisy_file_digest": audio.pcm_digest(resampled["noisy"]),
                "clean_file_digest": audio.pcm_digest(resampled["clean"]),
                "sample_rate_hz": audio.SAMPLE_RATE,
                "channels": audio.CHANNELS,
                "sample_count": str(len(resampled["noisy"])),
                "speaker_id": speaker,
                "session_id": session,
                "task": TASK,
                "annotations_digest": None,
                "source_partition": "test",
                "allowed_use": ["evaluation"],
            }
        )

    files_payload = canonical.jsonl_bytes(sorted(file_records, key=lambda entry: entry["relative_path"]))
    (output / "files-0000.jsonl").write_bytes(files_payload)
    dataset = {
        "schema_id": "audio-bench/dataset/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "dataset_id": "sha256:" + "0" * 64,
        "label": (
            "VoiceBank+DEMAND official 824-utterance paired test cohort; 48 kHz source "
            "resampled to 16 kHz; local sealed comparison only"
        ),
        "source": {
            "kind": "https_archive",
            "url": division["url"],
            "revision": (
                "VoiceBank+DEMAND DataShare record 10283/2791; noisy input archive; paired clean "
                "archive and case manifest pinned in training_exposure evidence_refs"
            ),
            "archive_sha256": division["sha256"],
            "archive_bytes": str(division["bytes"]),
        },
        "file_shards": [
            {
                "shard_digest": "sha256:" + hashlib.sha256(files_payload).hexdigest(),
                "records": str(len(file_records)),
                "bytes": str(len(files_payload)),
            }
        ],
        "case_inventory_digest": "",
        "decode_recipe": {
            "implementation": "soundfile decode + scipy.signal.resample_poly(1,3,kaiser-5.0)",
            "version": f"soundfile {sf.__version__}; protocol {protocol.get('protocol_id')}",
            "container": "wav",
            "dtype": "float32",
            "channel_policy": "reject_non_mono",
        },
        "rights": {
            "acquisition": _rights_entry(status, "allowed"),
            "evaluation": _rights_entry(status, "allowed"),
            "redistribution": _rights_entry(
                status,
                "denied",
                evidence_ref=(
                    "local policy P1: derived 16 kHz audio stays in the sealed local bundle; "
                    "it is never committed, published, cached or played back; see "
                    "manifests/voicebank.status.json"
                ),
            ),
            "public_playback": _rights_entry(
                status,
                "denied",
                evidence_ref="manifests/voicebank.status.json rights.public_playback = not_authorized",
            ),
        },
        "training_exposure": {
            "status": "unknown",
            "evidence_refs": [
                f"clean archive {clean_archive['filename']} {clean_archive['sha256']} {clean_archive['bytes']} bytes",
                f"case manifest sha256 {provenance['case_manifest_sha256']}",
                "manifests/voicebank-demand/voicebank-demand-test-v1/provenance.json",
                "manifests/voicebank.status.json",
            ],
        },
    }
    dataset["case_inventory_digest"] = case_inventory_digest(case_records)
    dataset["dataset_id"] = dataset_content_id(dataset)
    for record in case_records:
        record["dataset_id"] = dataset["dataset_id"]
        validator.validate("case", record)
    (output / "cases-0000.jsonl").write_bytes(
        canonical.jsonl_bytes(sorted(case_records, key=lambda entry: entry["case_id"]))
    )
    verify_dataset_identity(dataset, case_records)
    validator.validate("dataset", dataset)
    (output / "dataset.json").write_bytes(canonical.dumps(dataset))

    case_set = make_case_set(case_records, dataset["dataset_id"], task=TASK)
    validator.validate("case-set", case_set)
    (output / "case-set.json").write_bytes(canonical.dumps(case_set))

    intervals = make_intervals(
        case_records,
        case_set["case_set_id"],
        task=TASK,
        protocol={"resampling": protocol.get("resampling"), "crop": "full-utterance"},
    )
    validator.validate("scored-intervals", intervals)
    (output / "scored-intervals.json").write_bytes(canonical.dumps(intervals))

    preprocessing = {
        "schema_id": "audio-bench/recipe/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "recipe_id": "sha256:" + "0" * 64,
        "kind": "preprocessing",
        "implementation": "audio-bench.voicebank.resample-poly.v1",
        "settings": {
            "sample_rate_hz": 16000,
            "source_rate_hz": 48000,
            "up": "1",
            "down": "3",
            "window": "kaiser-5.0",
            "padtype": "constant",
            "normalization": False,
            "channels": 1,
        },
    }
    preprocessing["recipe_id"] = canonical.content_id(preprocessing, "recipe_id")
    alignment = {
        "schema_id": "audio-bench/recipe/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "recipe_id": "sha256:" + "0" * 64,
        "kind": "alignment",
        "implementation": "audio-bench.voicebank.full-utterance.v1",
        "settings": {
            "interval_rule": "full-case",
            "edge_exclusion_start": "0",
            "edge_exclusion_end": "0",
            "post_score_refit": False,
        },
    }
    alignment["recipe_id"] = canonical.content_id(alignment, "recipe_id")
    for name, record in (("preprocessing-recipe.json", preprocessing), ("alignment-recipe.json", alignment)):
        validator.validate("recipe", record)
        (output / name).write_bytes(canonical.dumps(record))

    cohort = {
        "schema_id": "audio-bench/cohort/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "comparison_cohort_id": "sha256:" + "0" * 64,
        "evidence_kind": "quality",
        "task": TASK,
        "target_semantics": (
            "official VoiceBank+DEMAND test split; 824 paired utterances from two speakers; "
            "intrusive SI-SDR/STOI against paired clean references; no population or "
            "demographic-generalization claim"
        ),
        "dataset_manifest_id": dataset["dataset_id"],
        "case_set_id": case_set["case_set_id"],
        "preprocessing_recipe_id": preprocessing["recipe_id"],
        "alignment_protocol_id": alignment["recipe_id"],
        "scored_interval_set_id": intervals["scored_interval_set_id"],
        "metric_set": _metric_set(repository),
        "aggregation": {
            "estimand": "paired_mean_delta_within_speaker_bootstrap",
            "seed": "20261111",
            "repetitions": "1",
            "bootstrap_count": "10000",
            "quantile_rule": "linear_2.5_97.5",
        },
        "protocol_digest": canonical.digest_of(protocol),
        "runtime_condition": None,
    }
    cohort["comparison_cohort_id"] = canonical.content_id(cohort, "comparison_cohort_id")
    validator.validate("cohort", cohort)
    (output / "cohort.json").write_bytes(canonical.dumps(cohort))
    return {
        "output": str(output),
        "dataset_id": dataset["dataset_id"],
        "case_set_id": case_set["case_set_id"],
        "scored_interval_set_id": intervals["scored_interval_set_id"],
        "comparison_cohort_id": cohort["comparison_cohort_id"],
        "cases": len(case_records),
        "sample_rate_hz": audio.SAMPLE_RATE,
    }


def _clone_tree(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if platform.system() == "Darwin":
        subprocess.run(["cp", "-cR", str(source), str(destination)], check=True)
    else:
        shutil.copytree(source, destination)


def _bundle_inputs(dataset_dir: Path, staging: Path) -> None:
    for name in BUNDLE_INPUTS:
        shutil.copyfile(dataset_dir / name, staging / name)
    for source, target in RECIPE_COPIES:
        shutil.copyfile(dataset_dir / source, staging / target)
    _clone_tree(dataset_dir / "audio", staging / "audio")


def _harness_digest(dataset_dir: Path, package_dir: Path) -> str:
    files: dict[str, str] = {}
    for path in sorted(package_dir.glob("*.py")):
        files[f"src/audio_bench/{path.name}"] = _digest_file(path)
    for name in BUNDLE_INPUTS:
        files[f"dataset/{name}"] = _digest_file(dataset_dir / name)
    for source, _ in RECIPE_COPIES:
        files[f"dataset/{source}"] = _digest_file(dataset_dir / source)
    return canonical.digest_of(files)


_NATIVE_SOURCE_FILES = (
    "native/src/driver.cpp", "native/src/collect.cpp", "native/src/wire.cpp",
    "native/src/wire.hpp", "native/CMakeLists.txt",
    "native/candidates/CMakeLists.txt",
    "native/candidates/control/control_provider.c",
    "native/candidates/control/control_descriptor.h.in",
    "native/candidates/control/config.json",
    "native/candidates/wiener/wiener_wrapper.c",
)


def _native_source_digest(repository: Path) -> str:
    """Digest native sources present in the checkout or installed runtime data.

    Candidate plugin sources are bench-only and an installed wheel does not carry them; the
    sealed plugin binary digest still binds the executed candidate in ``source_build_digest``.
    """
    present = [Path(name) for name in _NATIVE_SOURCE_FILES if (repository / name).is_file()]
    return _implementation_digest(repository, present)


def _plugin_descriptor_candidates(
    provider_id: str, descriptor_path: Path | None, sdk_prefix: Path, repository: Path
) -> list[Path]:
    name = f"{provider_id}.descriptor.json"
    return [
        path
        for path in (
            descriptor_path,
            sdk_prefix / "share/audio-sdk/schemas/providers" / name,
            repository / "schema_data/sdk/providers" / name,
            Path(__file__).resolve().parent / "schema_data/sdk/providers" / name,
        )
        if path is not None and path.is_file()
    ]


def run_candidate(
    destination: Path,
    *,
    dataset_dir: Path,
    native_build: Path,
    sdk_prefix: Path,
    provider_id: str,
    label: str,
    plugin_path: Path | None = None,
    workload_shape_id: str = "builtin.sequential.v1",
    control_id: str | None = None,
    ablation_id: str | None = None,
    parent_configuration_id: str | None = None,
    paired_deltas: Sequence[Mapping[str, Any]] = (),
    baseline_bundle: Path | None = None,
    baseline_configuration_id: str | None = None,
    repository: Path | None = None,
) -> dict[str, Any]:
    """Seal one provider run over a prepared VoiceBank dataset directory."""
    repository = repository or _source_root()
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise ValidationError("VoiceBank bundle destination must be a new path", path=str(destination))
    if baseline_bundle is not None and baseline_configuration_id is not None:
        raise ValidationError("pass either a baseline bundle or an explicit baseline configuration id")
    if baseline_bundle is not None and paired_deltas:
        raise ValidationError("paired deltas are computed from the baseline bundle, not supplied twice")
    shape = workloads.resolve(workload_shape_id)
    if plugin_path is not None:
        plugin_path = plugin_path.resolve(strict=True)
    collector = native_build / "audio_bench_collect"
    driver = native_build / "audio_bench_driver"
    if not collector.is_file() or not driver.is_file():
        raise ValidationError("native driver/collector are not built; configure native/CMakeLists.txt first")

    python_packages = _verify_python_environment(repository)
    checked_sdk = _verify_sdk_snapshot(sdk_prefix, repository)
    validator = Validator()
    dataset = canonical.require_canonical((dataset_dir / "dataset.json").read_bytes())
    validator.validate("dataset", dataset)
    if dataset["rights"]["evaluation"]["decision"] != "allowed":
        raise ValidationError("VoiceBank dataset does not declare local evaluation allowed")
    cases = canonical.parse_jsonl((dataset_dir / "cases-0000.jsonl").read_bytes())
    for case in cases:
        validator.validate("case", case)
    case_set = canonical.require_canonical((dataset_dir / "case-set.json").read_bytes())
    validator.validate("case-set", case_set)
    intervals = canonical.require_canonical((dataset_dir / "scored-intervals.json").read_bytes())
    validator.validate("scored-intervals", intervals)
    cohort = canonical.require_canonical((dataset_dir / "cohort.json").read_bytes())
    validator.validate("cohort", cohort)
    if cohort["dataset_manifest_id"] != dataset["dataset_id"]:
        raise ValidationError("VoiceBank cohort references a different dataset")
    if cohort["case_set_id"] != case_set["case_set_id"]:
        raise ValidationError("VoiceBank cohort references a different case set")
    if cohort["scored_interval_set_id"] != intervals["scored_interval_set_id"]:
        raise ValidationError("VoiceBank cohort references a different scored interval set")
    case_ids = [row["case_id"] for row in case_set["cases"]]
    if case_ids != sorted(case_ids) or {row["case_id"] for row in cases} != set(case_ids):
        raise ValidationError("VoiceBank case manifest does not match the frozen case set")
    metric_ids = sorted(item["metric_id"] for item in cohort["metric_set"])

    baseline_observations: list[dict[str, Any]] = []
    resolved_baseline_id: str | None = baseline_configuration_id
    if baseline_bundle is not None:
        from .bundle import validate_bundle

        baseline_report = validate_bundle(baseline_bundle)
        if not baseline_report.valid:
            raise ValidationError(
                "paired baseline bundle is invalid: " + "; ".join(baseline_report.errors[:5])
            )
        baseline_attempts = ledger.find_attempts(baseline_bundle)
        if len(baseline_attempts) != 1:
            raise ValidationError("paired baseline bundle must contain exactly one sealed attempt")
        baseline_run = canonical.require_canonical((baseline_attempts[0] / "run.json").read_bytes())
        baseline_cohort = canonical.require_canonical((baseline_bundle / "cohort.json").read_bytes())
        if baseline_cohort["comparison_cohort_id"] != cohort["comparison_cohort_id"]:
            raise ValidationError("paired baseline bundle belongs to a different cohort")
        baseline_observations = canonical.parse_jsonl(
            (baseline_attempts[0] / "observations.jsonl").read_bytes()
        )
        resolved_baseline_id = baseline_run["configuration_id"]

    metadata_command = [str(driver), "--provider", provider_id]
    if plugin_path is not None:
        metadata_command += ["--plugin", str(plugin_path)]
    effective = subprocess.run(
        [*metadata_command, "--effective-config"], check=True, capture_output=True, text=True, timeout=30
    ).stdout
    if not effective.endswith("\n") or effective.endswith("\n\n") or "\r" in effective:
        raise ValidationError("driver returned malformed effective-config framing")
    effective_config = effective[:-1].encode("utf-8")
    config_record = canonical.require_canonical(effective_config)
    if provider_id not in {
        processor.get("id") for processor in config_record.get("processors", []) if isinstance(processor, dict)
    }:
        raise ValidationError("effective config provider identity mismatch")
    configuration_id = "sha256:" + hashlib.sha256(effective_config).hexdigest()
    if resolved_baseline_id is not None and configuration_id == resolved_baseline_id:
        raise ValidationError("candidate configuration must differ from the paired baseline")
    execution_context = workloads.build_context(
        workload_shape_id=workload_shape_id,
        sdk_package_digest=checked_sdk["sha256"],
        sdk_config_digest=configuration_id,
        control_id=control_id,
        ablation_id=ablation_id,
        parent_configuration_id=parent_configuration_id,
        validator=validator,
    )
    context_payload = canonical.dumps(execution_context)
    context_id = execution_context["execution_context_id"]

    driver_descriptor = subprocess.run(
        [*metadata_command, "--descriptor"], check=True, capture_output=True, text=True, timeout=30
    ).stdout
    if not driver_descriptor.endswith("\n") or driver_descriptor.endswith("\n\n") or "\r" in driver_descriptor:
        raise ValidationError("driver returned malformed provider-descriptor framing")
    descriptor_bytes = driver_descriptor[:-1].encode("utf-8")
    descriptor_record = canonical.require_canonical(descriptor_bytes, path="<driver-descriptor>")
    if descriptor_record.get("provider_id") != provider_id:
        raise ValidationError("driver descriptor identity does not match provider_id")
    provider_digest = "sha256:" + hashlib.sha256(descriptor_bytes).hexdigest()
    if config_record.get("descriptor_digest") != provider_digest:
        raise ValidationError("effective config descriptor_digest does not match the driver descriptor")

    environment_snapshot = {
        "system": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "python_packages": python_packages,
    }

    destination.parent.mkdir(parents=True, exist_ok=True)
    with _FailurePreservingWorkspace(destination.parent, ".audio-bench-voicebank-", destination) as tmp:
        staging = Path(tmp) / "bundle"
        staging.mkdir()
        _bundle_inputs(dataset_dir, staging)
        (staging / "effective-config.json").write_bytes(effective_config)
        ledger.sealed_write(staging / "provider-descriptor.json", descriptor_bytes)
        ledger.sealed_write(staging / "execution-context.json", context_payload)
        descriptor_path = staging / "provider-descriptor.json"
        candidates = _plugin_descriptor_candidates(provider_id, descriptor_path, sdk_prefix, repository)
        if not candidates:
            raise ValidationError(f"pinned provider descriptor is missing: {provider_id}")
        for candidate in candidates:
            candidate_bytes = candidate.read_bytes()
            candidate_record = canonical.require_canonical(candidate_bytes, path=str(candidate))
            if candidate_record.get("provider_id") != provider_id:
                raise ValidationError(f"provider descriptor identity does not match provider_id: {candidate}")
            if "sha256:" + hashlib.sha256(candidate_bytes).hexdigest() != provider_digest:
                raise ValidationError(
                    f"pinned provider descriptor does not match the driver descriptor: {candidate}"
                )

        (staging / "requests").mkdir()
        attempt_id, run_id, request_id = (str(uuid.uuid4()) for _ in range(3))
        registry = canonical.strict_loads((repository / "registry/catalog.json").read_bytes())
        package_dir = Path(__file__).resolve().parent
        expect_deltas = (
            baseline_bundle is not None
            or baseline_configuration_id is not None
            or bool(paired_deltas)
        )
        expected_paths = sorted([
            "attempt-start.json", "effective-config.json", "environment.json",
            "provider-descriptor.json", "execution-context.json", "workload-result.json",
            "observations.jsonl", "score-rows.jsonl", "outputs.jsonl",
            "summary.json", "collector-summary.json",
            "collector-output/collector-summary.json",
            *[f"rendered/{case_id}.wav" for case_id in case_ids],
            *[f"source-maps/{case_id}.jsonl" for case_id in case_ids],
            *[f"collector-output/{case_id}.raw.f32" for case_id in case_ids],
            *[f"collector-output/{case_id}.intervals.jsonl" for case_id in case_ids],
            *[f"collector-output/{case_id}.pacing.jsonl" for case_id in case_ids],
            *(["paired-deltas.jsonl"] if expect_deltas else []),
        ])
        required_types = ["observation", "score-row", "output", "summary", "inventory"]
        if expect_deltas:
            required_types.append("paired-delta")
        request = {
            "schema_id": "audio-bench/request/0.1",
            "request_id": request_id,
            "source_request_key": f"voicebank-paired-{attempt_id}",
            "sequence": "1",
            "sdk_package_digest": checked_sdk["sha256"],
            "harness_revision": "audio-bench-voicebank-paired-v1",
            "harness_digest": _harness_digest(dataset_dir, package_dir),
            "registry_snapshot_id": canonical.digest_of(registry),
            "matrix": [{
                "configuration_id": configuration_id,
                "provider_digest": provider_digest,
                "cohort_id": cohort["comparison_cohort_id"],
                "expected_case_ids": case_ids,
                "expected_metric_ids": metric_ids,
                "expected_artifact_paths": expected_paths,
            }],
            "required_artifact_types": required_types,
            "created_at": _utc_now(),
            "resource_profile_id": "local-voicebank-paired-comparison",
            "requested_target_id": "personal-workstation-not-qualified",
        }
        ledger.store_request(staging, request)
        ledger.sealed_write(staging / "runs" / run_id / attempt_id / "attempt-start.json", canonical.dumps({
            "schema_id": "audio-bench/local-attempt-start/0.1",
            "request_id": request_id,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "provider_id": provider_id,
            "configuration_id": configuration_id,
            "provider_digest": provider_digest,
            "execution_context_id": context_id,
            "workload_shape_id": workload_shape_id,
            "environment_digest": canonical.digest_of(environment_snapshot),
            "started_at": _utc_now(),
            "state": "execution_pending",
        }))

        native_output = staging / "collector-output"
        with tempfile.TemporaryDirectory(prefix="audio-bench-voicebank-input-") as input_tmp:
            input_dir = Path(input_tmp)
            config_path = input_dir / "effective-config.json"
            config_path.write_bytes(effective_config + b"\n")
            input_files = []
            for case_id in case_ids:
                samples = audio.read_wav(staging / "audio" / f"{case_id}.noisy.wav")
                input_path = input_dir / f"{case_id}.f32"
                input_path.write_bytes(samples.astype("<f4", copy=False).tobytes())
                input_files.append(input_path)
            started = _utc_now()
            command = [
                str(collector), "--driver", str(driver), "--provider", provider_id,
                "--output-dir", str(native_output), "--timeout-seconds", "1800",
            ]
            if plugin_path is not None:
                command += ["--plugin", str(plugin_path), "--config-file", str(config_path),
                            "--descriptor-file", str(descriptor_path)]
            for path in input_files:
                command += ["--input", str(path)]
            completed = subprocess.run(command, capture_output=True, text=True, timeout=1800)
            if completed.returncode != 0:
                raise ValidationError(
                    "native collector failed: "
                    + (completed.stderr.strip() or completed.stdout.strip())[-2000:]
                )
            collector_identity = canonical.strict_loads((native_output / "collector-summary.json").read_bytes())
            for field, expected in {
                "sdk_package_digest": checked_sdk["sha256"],
                "sdk_build_id": checked_sdk["build_id"],
                "sdk_config_digest": configuration_id,
                "provider_id": provider_id,
            }.items():
                if collector_identity.get(field) != expected:
                    raise ValidationError(f"native collector identity mismatch: {field}; rebuild against the pinned SDK")
            collector_identity.update({
                "execution_context_id": context_id,
                "workload_id": workload_shape_id,
                "stream_index": "0",
                "label": label,
            })
            validator.validate("collector-summary", collector_identity, path="collector-summary.json")
            if collector_identity["mode"] != "sequential":
                raise ValidationError("VoiceBank comparison requires the frozen sequential native protocol")

            conf = repository / "docs/task-evidence/artifacts/sdk-conformance"
            conformance_digest = canonical.digest_of({
                "speex": _digest_file(conf / "speex-report.json"),
                "highpass": _digest_file(conf / "highpass-report.json"),
            })
            sdk_archive = sdk_prefix.parent / "audio-sdk-0.1.0.tar.gz"
            sdk_digest = _digest_file(sdk_archive)
            if sdk_digest != request["sdk_package_digest"]:
                raise ValidationError("SDK archive changed since the pinned request")
            now = _utc_now()
            binary_components = {
                "driver_executable": _digest_file(driver),
                "collector_executable": _digest_file(collector),
                "candidate_plugin": _digest_file(plugin_path) if plugin_path is not None else None,
            }
            run = {
                "schema_id": "audio-bench/run/0.1",
                "request_id": request_id,
                "run_id": run_id,
                "attempt_id": attempt_id,
                "configuration_id": configuration_id,
                "comparison_cohort_id": cohort["comparison_cohort_id"],
                "expected_case_metric_set_id": canonical.digest_of([
                    [case_id, metric_id] for case_id in case_ids for metric_id in metric_ids
                ]),
                "sdk_package_digest": sdk_digest,
                "provider_digest": provider_digest,
                "conformance_digest": conformance_digest,
                "source_build_digest": canonical.digest_of({
                    **binary_components,
                    "native_sources": _native_source_digest(repository),
                }),
                "toolchain_lock_digest": _digest_file(repository / "toolchain-lock.json"),
                "environment_digest": canonical.digest_of(environment_snapshot),
                "machine_fingerprint": f"{platform.system()} {platform.machine()}; not qualified",
                "collector_version": "audio-bench-native-collector/0.1 protocol-v1",
                "started_at": started,
                "ended_at": now,
                "status": "passed",
                "reason": None,
                "core_digest": None,
            }
            attempt = ledger.start_attempt(staging, run)
            retained = attempt / "collector-output"
            shutil.move(native_output, retained)
            native_output = retained
            shutil.copyfile(staging / "effective-config.json", attempt / "effective-config.json")
            shutil.copyfile(staging / "provider-descriptor.json", attempt / "provider-descriptor.json")
            shutil.copyfile(staging / "execution-context.json", attempt / "execution-context.json")
            ledger.sealed_write(attempt / "environment.json", canonical.dumps(environment_snapshot))
            rendered = attempt / "rendered"
            maps_dir = attempt / "source-maps"
            rendered.mkdir()
            maps_dir.mkdir()
            case_by_id = {record["case_id"]: record for record in cases}
            interval_by_id = {entry["case_id"]: entry for entry in intervals["entries"]}
            outputs, observations = [], []
            for case_id in case_ids:
                count = int(case_by_id[case_id]["sample_count"])
                output = _reconstruct_output(
                    native_output / f"{case_id}.raw.f32",
                    native_output / f"{case_id}.intervals.jsonl",
                    count,
                )
                source_map = maps_dir / f"{case_id}.jsonl"
                shutil.copyfile(native_output / f"{case_id}.intervals.jsonl", source_map)
                wav_path = rendered / f"{case_id}.wav"
                audio.write_wav(wav_path, output)
                clean = audio.read_wav(staging / "audio" / f"{case_id}.clean.wav")
                noisy = audio.read_wav(staging / "audio" / f"{case_id}.noisy.wav")
                interval = (int(interval_by_id[case_id]["start_sample"]), int(interval_by_id[case_id]["end_sample"]))
                observations.extend(score_case(
                    case_input_from_arrays(case_id=case_id, clean=clean, noisy=noisy, output=output),
                    interval=interval,
                    metric_ids=metric_ids,
                    run_id=run_id,
                    attempt_id=attempt_id,
                    configuration_id=configuration_id,
                    comparison_cohort_id=cohort["comparison_cohort_id"],
                ))
                outputs.append({
                    "schema_id": "audio-bench/output/0.1",
                    "attempt_id": attempt_id,
                    "case_id": case_id,
                    "configuration_id": configuration_id,
                    "mode": "sequential",
                    "workload_id": None,
                    "native_container_sha": audio.encoded_digest(wav_path),
                    "decoded_pcm_sha": audio.pcm_digest(output),
                    "format": {"container": "wav", "subtype": "FLOAT", "sample_rate_hz": 16000, "channels": 1},
                    "sample_count": str(count),
                    "source_map_digest": _digest_file(source_map),
                    "source_input_digest": case_by_id[case_id]["noisy_file_digest"],
                    "sdk_config_digest": configuration_id,
                    "preview": None,
                })
            ledger.sealed_write(attempt / "collector-summary.json", canonical.dumps(collector_identity))
            if resolved_baseline_id is not None:
                paired_deltas = compute_paired_deltas(
                    candidate=observations,
                    baseline=baseline_observations,
                    case_set=case_set,
                    cohort=cohort,
                    candidate_configuration_id=configuration_id,
                    baseline_configuration_id=resolved_baseline_id,
                )
            workload_result = workloads.execute(
                execution_context,
                lambda _: {"execution_status": "passed", "reason": None},
                validator=validator,
            )
            workload_result.update({
                "execution_context_digest": workloads.context_digest(execution_context),
                "configuration_id": configuration_id,
                "provider_digest": provider_digest,
                "collector_summary_digest": ledger.sha256_bytes(canonical.dumps(collector_identity)),
                "pacing_digest": canonical.digest_of(sorted(
                    ledger.sha256_bytes(path.read_bytes())
                    for path in sorted(native_output.glob("*.pacing.jsonl"))
                )),
                "observation_count": str(len(observations)),
                "output_count": str(len(outputs)),
                "mode": "sequential",
                "pacing_profile_id": shape.pacing_profile_id,
            })
            ledger.sealed_write(attempt / "workload-result.json", canonical.dumps(workload_result))
            summary = {
                "schema_id": "audio-bench/summary/0.1",
                "label": label,
                "provider_id": provider_id,
                "sdk_build_id": collector_identity["sdk_build_id"],
                "execution_context_id": context_id,
                "workload_shape_id": workload_shape_id,
                "workload_result_digest": ledger.sha256_bytes((attempt / "workload-result.json").read_bytes()),
                "collector": collector_identity,
                "binary_components": binary_components,
                "finite_metric_counts": {
                    metric_id: sum(
                        1 for row in observations
                        if row["metric_id"] == metric_id and row["value"] is not None
                    )
                    for metric_id in metric_ids
                },
            }
            core = ledger.seal_attempt(
                attempt,
                request=request,
                matrix_entry=request["matrix"][0],
                observations=observations,
                outputs=outputs,
                summary=summary,
                paired_deltas=paired_deltas,
                dataset_id=case_set["dataset_id"],
                comparison_cohort_id=cohort["comparison_cohort_id"],
                scored_interval_set_id=cohort["scored_interval_set_id"],
                metric_set_digest=canonical.digest_of(cohort["metric_set"]),
                registry_snapshot_id=request["registry_snapshot_id"],
                validator=validator,
            )
            from .bundle import validate_bundle

            final_report = validate_bundle(staging)
            if not final_report.valid:
                raise ValidationError(
                    "sealed VoiceBank bundle failed validation: "
                    + "; ".join(final_report.errors[:5]),
                    path=str(staging),
                )
        os.rename(staging, destination)
    return {
        "bundle": str(destination),
        "provider_id": provider_id,
        "workload_shape_id": workload_shape_id,
        "execution_context_id": context_id,
        "configuration_id": configuration_id,
        "core_digest": core["core_digest"],
        "cases": len(case_ids),
        "metrics_per_case": len(metric_ids),
        "paired_deltas": len(paired_deltas),
        "label": label,
    }


def load_observations(bundle: Path) -> list[dict[str, Any]]:
    attempts = ledger.find_attempts(bundle)
    if len(attempts) != 1:
        raise ValidationError(f"expected exactly one sealed attempt in {bundle}, found {len(attempts)}")
    return canonical.parse_jsonl((attempts[0] / "observations.jsonl").read_bytes())


def compute_paired_deltas(
    *,
    candidate: Sequence[Mapping[str, Any]],
    baseline: Sequence[Mapping[str, Any]],
    case_set: Mapping[str, Any],
    cohort: Mapping[str, Any],
    candidate_configuration_id: str,
    baseline_configuration_id: str,
) -> list[dict[str, Any]]:
    speakers = {entry["case_id"]: entry["speaker_id"] for entry in case_set["cases"]}
    case_ids = [entry["case_id"] for entry in case_set["cases"]]
    return [
        aggregate.paired_summary(
            candidate,
            baseline,
            speakers=speakers,
            metric_id=metric_id,
            candidate_configuration_id=candidate_configuration_id,
            baseline_configuration_id=baseline_configuration_id,
            comparison_cohort_id=cohort["comparison_cohort_id"],
            expected_case_ids=case_ids,
        )
        for metric_id in sorted(item["metric_id"] for item in cohort["metric_set"])
    ]


def _require_same_comparison_identity(
    *,
    baseline_dataset: Mapping[str, Any],
    baseline_cohort: Mapping[str, Any],
    dataset: Mapping[str, Any],
    cohort: Mapping[str, Any],
    run: Mapping[str, Any],
    label: str,
) -> None:
    if dataset["dataset_id"] != baseline_dataset["dataset_id"]:
        raise ValidationError(f"candidate {label} was sealed on a different dataset")
    if cohort["comparison_cohort_id"] != baseline_cohort["comparison_cohort_id"]:
        raise ValidationError(f"candidate {label} belongs to a different comparison cohort")
    if run["comparison_cohort_id"] != baseline_cohort["comparison_cohort_id"]:
        raise ValidationError(f"candidate {label} run cohort differs from its bundle")
    if canonical.digest_of(cohort["metric_set"]) != canonical.digest_of(
        baseline_cohort["metric_set"]
    ):
        raise ValidationError(f"candidate {label} cohort metric revisions/settings differ")


def compare_bundles(
    *, baseline: Path, candidates: Sequence[tuple[str, Path]], output: Path
) -> dict[str, Any]:
    """Write a comparison summary/CSV from sealed bundles without adding new claims."""
    from .bundle import validate_bundle

    for bundle in (baseline, *[path for _, path in candidates]):
        report = validate_bundle(bundle)
        if not report.valid:
            raise ValidationError(
                f"cannot compare an invalid bundle {bundle}: " + "; ".join(report.errors[:5])
            )
    labels = [label for label, _ in candidates]
    if len(set(labels)) != len(labels):
        raise ValidationError("comparison candidate labels must be unique")
    for label in labels:
        if not LABEL_PATTERN.fullmatch(label):
            raise ValidationError(f"comparison label is not a bounded identifier: {label!r}")
    baseline_observations = load_observations(baseline)
    baseline_attempt = ledger.find_attempts(baseline)[0]
    baseline_run = canonical.require_canonical((baseline_attempt / "run.json").read_bytes())
    baseline_dataset = canonical.require_canonical((baseline / "dataset.json").read_bytes())
    baseline_cohort = canonical.require_canonical((baseline / "cohort.json").read_bytes())
    baseline_summary = canonical.require_canonical(
        (baseline_attempt / "summary.json").read_bytes()
    )
    if baseline_summary.get("provider_id") != CONTROL_PROVIDER_ID:
        raise ValidationError(
            "comparison baseline must be the sealed VoiceBank noisy control provider"
        )
    records = []
    for label, bundle in candidates:
        observations = load_observations(bundle)
        attempt = ledger.find_attempts(bundle)[0]
        run = canonical.require_canonical((attempt / "run.json").read_bytes())
        dataset = canonical.require_canonical((bundle / "dataset.json").read_bytes())
        cohort = canonical.require_canonical((bundle / "cohort.json").read_bytes())
        _require_same_comparison_identity(
            baseline_dataset=baseline_dataset,
            baseline_cohort=baseline_cohort,
            dataset=dataset,
            cohort=cohort,
            run=run,
            label=label,
        )
        deltas_path = attempt / "paired-deltas.jsonl"
        if not deltas_path.is_file():
            raise ValidationError(
                f"candidate {label} has no sealed paired deltas against the noisy control"
            )
        deltas = canonical.parse_jsonl(deltas_path.read_bytes())
        if len(deltas) != len(baseline_cohort["metric_set"]):
            raise ValidationError(f"candidate {label} does not seal one delta per cohort metric")
        if {row["metric_id"] for row in deltas} != {
            item["metric_id"] for item in baseline_cohort["metric_set"]
        }:
            raise ValidationError(f"candidate {label} deltas do not cover the cohort metric set")
        revisions = {
            item["metric_id"]: item["metric_revision"] for item in baseline_cohort["metric_set"]
        }
        if any(
            row["baseline_configuration_id"] != baseline_run["configuration_id"]
            for row in deltas
        ):
            raise ValidationError(f"candidate {label} deltas use a different baseline configuration")
        if any(
            row.get("metric_revision") not in (None, revisions[row["metric_id"]])
            for row in deltas
        ):
            raise ValidationError(f"candidate {label} deltas use a different metric revision")
        summary = canonical.require_canonical((attempt / "summary.json").read_bytes())
        attempt_context = canonical.require_canonical(
            (attempt / "execution-context.json").read_bytes()
        )
        media = [
            {
                "metric_id": item["metric_id"],
                "stats": aggregate.summarize_metric(
                    [row for row in observations if row["metric_id"] == item["metric_id"]]
                ),
                "paired_delta": item,
            }
            for item in sorted(deltas, key=lambda entry: entry["metric_id"])
        ]
        records.append({
            "label": label,
            "provider_id": summary.get("provider_id"),
            "configuration_id": run["configuration_id"],
            "execution_context_id": attempt_context["execution_context_id"],
            "core_digest": canonical.require_canonical((attempt / "core.json").read_bytes())["core_digest"],
            "metrics": media,
        })
    record = {
        "schema_id": "audio-bench/voicebank-comparison/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "dataset_id": baseline_cohort["dataset_manifest_id"],
        "comparison_cohort_id": baseline_cohort["comparison_cohort_id"],
        "baseline_configuration_id": baseline_run["configuration_id"],
        "case_count": str(len({row["case_id"] for row in baseline_observations})),
        "bootstrap": {
            "seed": str(baseline_cohort["aggregation"]["seed"]),
            "draws": baseline_cohort["aggregation"]["bootstrap_count"],
            "quantile_rule": baseline_cohort["aggregation"]["quantile_rule"],
            "estimand": baseline_cohort["aggregation"]["estimand"],
        },
        "candidates": records,
        "claim_boundary": (
            "local paired corpus comparison; conditional on two test speakers; "
            "not qualification, MOS, population inference or public-playback approval"
        ),
    }
    payload = canonical.dumps(record)
    output.mkdir(parents=True, exist_ok=True)
    if (output / "comparison.json").exists() and (output / "comparison.json").read_bytes() != payload:
        raise ValidationError("comparison output already exists with different bytes", path=str(output))
    (output / "comparison.json").write_bytes(payload)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "candidate", "metric_id", "mean", "median", "finite_count", "delta", "ci_low",
            "ci_high", "pairs", "excluded", "complete", "label",
        ]
    )
    for candidate in records:
        for item in candidate["metrics"]:
            stats, delta = item["stats"], item["paired_delta"]
            interval = delta.get("confidence_interval") or {}
            writer.writerow(
                [
                    candidate["label"], item["metric_id"], stats.get("mean"), stats.get("median"),
                    stats.get("finite_count"), delta.get("delta"), interval.get("low"),
                    interval.get("high"), delta.get("finite_pair_count", ""),
                    json.dumps(delta.get("excluded", {}), sort_keys=True, separators=(",", ":")),
                    delta.get("complete"), delta.get("label"),
                ]
            )
    (output / "comparison.csv").write_text(buffer.getvalue(), encoding="utf-8")
    markdown = [
        "# VoiceBank+DEMAND sealed paired comparison",
        "",
        f"- dataset: `{record['dataset_id']}`",
        f"- cohort: `{record['comparison_cohort_id']}`",
        f"- cases: {record['case_count']}",
        f"- baseline: {baseline_summary.get('label')} (`{baseline_summary.get('provider_id')}`), "
        "candidate minus baseline",
        f"- bootstrap: seed {record['bootstrap']['seed']}, {record['bootstrap']['draws']} draws, "
        f"{record['bootstrap']['quantile_rule']}",
        "",
        "| Candidate | Metric | Mean | Delta | 95% low | 95% high | Pairs | Complete |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for candidate in records:
        for item in candidate["metrics"]:
            stats, delta = item["stats"], item["paired_delta"]
            interval = delta.get("confidence_interval") or {}
            markdown.append(
                f"| {candidate['label']} | {item['metric_id']} | {stats.get('mean')} | "
                f"{delta.get('delta')} | {interval.get('low')} | {interval.get('high')} | "
                f"{delta.get('finite_pair_count')} | {delta.get('complete')} |"
            )
    markdown.extend(["", record["claim_boundary"], ""])
    (output / "comparison.md").write_text("\n".join(markdown), encoding="utf-8")
    return record


def export_per_case(
    *, baseline: Path, candidates: Sequence[tuple[str, Path]], output: Path
) -> dict[str, Any]:
    """Write audio-free public per-case rows for the sealed comparison.

    This is a projection, not a publishing approval: it copies no audio, keeps no host paths and
    reuses the exact allowlisted public record schemas. The separate publishing gate stays closed.
    All inputs are validated before a staging directory is written and atomically published.
    """
    from . import export
    from .bundle import validate_bundle

    def rows_for(label: str, bundle: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        report = validate_bundle(bundle)
        if not report.valid:
            raise ValidationError(
                f"cannot export an invalid bundle {label}: " + "; ".join(report.errors[:5])
            )
        attempts = ledger.find_attempts(bundle)
        if len(attempts) != 1:
            raise ValidationError(f"per-case export needs exactly one attempt in {label}")
        attempt = attempts[0]
        observations = canonical.parse_jsonl((attempt / "observations.jsonl").read_bytes())
        score_rows = canonical.parse_jsonl((attempt / "score-rows.jsonl").read_bytes())
        deltas_path = attempt / "paired-deltas.jsonl"
        deltas = (
            canonical.parse_jsonl(deltas_path.read_bytes()) if deltas_path.is_file() else []
        )
        return (
            [export.project_public_record(row) for row in observations],
            [export.project_public_record(row) for row in score_rows],
            [export.project_public_record(row) for row in deltas],
        )

    labels = ["noisy-control", *[label for label, _ in candidates]]
    if len(set(labels)) != len(labels):
        raise ValidationError("per-case export labels must be unique")
    for label in labels:
        if not LABEL_PATTERN.fullmatch(label):
            raise ValidationError(f"per-case export label is not a bounded identifier: {label!r}")
    if output.exists() or output.is_symlink():
        raise ValidationError(f"per-case export destination must be new: {output}")

    baseline_dataset = canonical.require_canonical((baseline / "dataset.json").read_bytes())
    baseline_cohort = canonical.require_canonical((baseline / "cohort.json").read_bytes())
    baseline_attempt = ledger.find_attempts(baseline)[0]
    baseline_run = canonical.require_canonical((baseline_attempt / "run.json").read_bytes())
    baseline_summary = canonical.require_canonical((baseline_attempt / "summary.json").read_bytes())
    if baseline_summary.get("provider_id") != CONTROL_PROVIDER_ID:
        raise ValidationError("per-case export baseline must be the sealed noisy control provider")

    known_label_providers = {
        "noisy-control": CONTROL_PROVIDER_ID,
        "speex": "speex.ns.v0",
        "wiener": "enh.wiener-reference.v0",
    }
    planned: list[tuple[str, str, str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]] = []
    baseline_observations, baseline_scores, baseline_deltas = rows_for("baseline", baseline)
    for label, bundle in (("noisy-control", baseline), *candidates):
        if label == "noisy-control" and bundle != baseline:
            raise ValidationError("the noisy-control label is reserved for the sealed baseline")
        if label == "noisy-control":
            observations, score_rows, deltas = baseline_observations, baseline_scores, baseline_deltas
            provider_id = baseline_summary.get("provider_id")
            configuration_id = baseline_run["configuration_id"]
        else:
            attempt = ledger.find_attempts(bundle)[0]
            run = canonical.require_canonical((attempt / "run.json").read_bytes())
            dataset = canonical.require_canonical((bundle / "dataset.json").read_bytes())
            cohort = canonical.require_canonical((bundle / "cohort.json").read_bytes())
            _require_same_comparison_identity(
                baseline_dataset=baseline_dataset,
                baseline_cohort=baseline_cohort,
                dataset=dataset,
                cohort=cohort,
                run=run,
                label=label,
            )
            provider_id = canonical.require_canonical(
                (attempt / "summary.json").read_bytes()
            ).get("provider_id")
            configuration_id = run["configuration_id"]
            observations, score_rows, deltas = rows_for(label, bundle)
        if label in known_label_providers and provider_id != known_label_providers[label]:
            raise ValidationError(
                f"per-case export label {label!r} does not match provider {provider_id!r}"
            )
        planned.append((label, provider_id, configuration_id, observations, score_rows, deltas))

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".voicebank-per-case-", dir=output.parent) as temporary:
        staging = Path(temporary) / "per-case"
        staging.mkdir()
        files: list[dict[str, Any]] = []
        records: list[dict[str, Any]] = []
        for label, provider_id, configuration_id, observations, score_rows, deltas in planned:
            entry: dict[str, Any] = {
                "label": label,
                "provider_id": provider_id,
                "configuration_id": configuration_id,
                "counts": {},
                "files": {},
            }
            for kind, rows in (
                ("observations", observations),
                ("score-rows", score_rows),
                ("paired-deltas", deltas),
            ):
                payload = canonical.jsonl_bytes(rows)
                name = f"{label}.{kind}.jsonl"
                (staging / name).write_bytes(payload)
                digest = "sha256:" + hashlib.sha256(payload).hexdigest()
                entry["counts"][kind] = str(len(rows))
                entry["files"][kind] = {"path": name, "sha256": digest, "bytes": str(len(payload))}
                files.append(entry["files"][kind])
            records.append(entry)
        index = {
            "schema_id": "audio-bench/voicebank-per-case-export/0.1",
            "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
            "dataset_id": baseline_dataset["dataset_id"],
            "comparison_cohort_id": baseline_cohort["comparison_cohort_id"],
            "audio_included": False,
            "public_playback": "not_authorized",
            "candidates": records,
            "files": files,
            "claim_boundary": (
                "audio-free per-case projection of sealed local evidence; not a publishing "
                "approval, qualification, population inference or public-playback grant"
            ),
        }
        (staging / "index.json").write_bytes(canonical.dumps(index))
        os.rename(staging, output)
    return {
        "output": str(output),
        "candidates": [entry["label"] for entry in records],
        "observations": sum(int(entry["counts"]["observations"]) for entry in records),
        "score_rows": sum(int(entry["counts"]["score-rows"]) for entry in records),
        "paired_deltas": sum(int(entry["counts"]["paired-deltas"]) for entry in records),
        "index_digest": "sha256:" + hashlib.sha256((output / "index.json").read_bytes()).hexdigest(),
    }


def _attempt_payloads(bundle: Path) -> dict[str, Any]:
    from .bundle import validate_bundle

    report = validate_bundle(bundle)
    if not report.valid:
        raise ValidationError(f"cannot compare an invalid bundle {bundle}: " + "; ".join(report.errors[:5]))
    attempts = ledger.find_attempts(bundle)
    if len(attempts) != 1:
        raise ValidationError(f"reproduction check needs exactly one attempt in {bundle}")
    attempt = attempts[0]
    run = canonical.require_canonical((attempt / "run.json").read_bytes())
    observations = canonical.parse_jsonl((attempt / "observations.jsonl").read_bytes())
    score_rows = canonical.parse_jsonl((attempt / "score-rows.jsonl").read_bytes())
    outputs = canonical.parse_jsonl((attempt / "outputs.jsonl").read_bytes())
    deltas_path = attempt / "paired-deltas.jsonl"
    deltas = canonical.parse_jsonl(deltas_path.read_bytes()) if deltas_path.is_file() else []
    summary = canonical.require_canonical((attempt / "summary.json").read_bytes())
    return {
        "configuration_id": run["configuration_id"],
        "provider_digest": run["provider_digest"],
        "sdk_package_digest": run["sdk_package_digest"],
        "source_build_digest": run["source_build_digest"],
        "effective_config": (attempt / "effective-config.json").read_bytes(),
        "execution_context": (attempt / "execution-context.json").read_bytes(),
        "observations": observations,
        "score_rows": score_rows,
        "outputs": outputs,
        "paired_deltas": deltas,
        "summary": {
            "complete": summary.get("complete"),
            "attempt_status": summary.get("attempt_status"),
            "finite_metric_counts": summary.get("finite_metric_counts"),
            "paired_delta_count": summary.get("paired_delta_count"),
            "binary_components": summary.get("binary_components"),
        },
    }


def _close(left: Any, right: Any, *, atol: float = 1e-9) -> bool:
    if isinstance(left, float) or isinstance(right, float):
        try:
            return abs(float(left) - float(right)) <= atol
        except (TypeError, ValueError):
            return False
    return left == right


def _metric_rows(rows: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (
            row["case_id"], row["metric_id"], row["execution_status"], row.get("reason"),
            row.get("value"),
        )
        for row in rows
    ]


def _metric_rows_match(left: Sequence[Mapping[str, Any]], right: Sequence[Mapping[str, Any]]) -> bool:
    if len(left) != len(right):
        return False
    for a, b in zip(_metric_rows(left), _metric_rows(right)):
        if a[:4] != b[:4]:
            return False
        if not _close(a[4], b[4]):
            return False
    return True


def _max_abs_float_delta(
    left_rows: Sequence[Mapping[str, Any]], right_rows: Sequence[Mapping[str, Any]]
) -> float | None:
    """Largest absolute float difference between matching metric rows (0.0 when aligned exactly)."""
    if len(left_rows) != len(right_rows):
        return None
    maximum = 0.0
    for a, b in zip(left_rows, right_rows):
        for key in ("value", "delta"):
            if a.get(key) is None or b.get(key) is None:
                continue
            maximum = max(maximum, abs(float(a[key]) - float(b[key])))
        for key in ("confidence_interval", "excluded"):
            first, second = a.get(key) or {}, b.get(key) or {}
            if not isinstance(first, Mapping) or not isinstance(second, Mapping):
                continue
            for name in first:
                if name not in second:
                    continue
                try:
                    maximum = max(maximum, abs(float(first[name]) - float(second[name])))
                except (TypeError, ValueError):
                    continue
    return maximum


def verify_reproduction(
    *, pairs: Sequence[tuple[str, Path, Path]], output: Path
) -> dict[str, Any]:
    """Prove that a rerun reproduces the deterministic payload of a reference run.

    Execution identities (run/attempt ids, timestamps), collector timing rows and core digests
    are excluded: they identify an execution, not its result. Metric floats are compared with a
    documented ``1e-9`` absolute tolerance because the two runs may use different BLAS thread
    schedules; audio digests, config/context bytes, cases, statuses and paired-delta structure
    must match exactly.
    """
    if not pairs:
        raise ValidationError("reproduction comparison needs at least one reference/rerun pair")
    results = []
    for label, reference, rerun in pairs:
        left = _attempt_payloads(reference)
        right = _attempt_payloads(rerun)
        left_dataset = canonical.require_canonical((reference / "dataset.json").read_bytes())
        right_dataset = canonical.require_canonical((rerun / "dataset.json").read_bytes())
        left_cohort = canonical.require_canonical((reference / "cohort.json").read_bytes())
        right_cohort = canonical.require_canonical((rerun / "cohort.json").read_bytes())
        checks: dict[str, bool] = {}

        checks["dataset_id"] = left_dataset["dataset_id"] == right_dataset["dataset_id"]
        checks["comparison_cohort_id"] = (
            left_cohort["comparison_cohort_id"] == right_cohort["comparison_cohort_id"]
        )
        checks["metric_set"] = (
            canonical.digest_of(left_cohort["metric_set"])
            == canonical.digest_of(right_cohort["metric_set"])
        )
        checks["configuration_id"] = left["configuration_id"] == right["configuration_id"]
        checks["provider_digest"] = left["provider_digest"] == right["provider_digest"]
        checks["sdk_package_digest"] = left["sdk_package_digest"] == right["sdk_package_digest"]
        checks["effective_config"] = left["effective_config"] == right["effective_config"]
        checks["execution_context"] = left["execution_context"] == right["execution_context"]
        checks["observations"] = _metric_rows_match(left["observations"], right["observations"])
        checks["score_rows"] = _metric_rows_match(left["score_rows"], right["score_rows"])

        def output_shape(rows: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
            return [
                (
                    row["case_id"], row["decoded_pcm_sha"], row["native_container_sha"],
                    row["sample_count"], tuple(sorted(row["format"].items())),
                    row["source_input_digest"], row["sdk_config_digest"], row["mode"],
                )
                for row in rows
            ]

        checks["outputs"] = output_shape(left["outputs"]) == output_shape(right["outputs"])

        def delta_shape(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
            return [
                {
                    "metric_id": row["metric_id"],
                    "candidate_configuration_id": row["candidate_configuration_id"],
                    "baseline_configuration_id": row["baseline_configuration_id"],
                    "comparison_cohort_id": row["comparison_cohort_id"],
                    "complete": row.get("complete"),
                    "finite_pair_count": row.get("finite_pair_count"),
                    "excluded": row.get("excluded"),
                    "label": row.get("label"),
                    "delta": row.get("delta"),
                    "confidence_interval": row.get("confidence_interval"),
                }
                for row in rows
            ]

        def deltas_match(
            a: Sequence[Mapping[str, Any]], b: Sequence[Mapping[str, Any]]
        ) -> bool:
            if len(a) != len(b):
                return False
            for first, second in zip(delta_shape(a), delta_shape(b)):
                for key in (
                    "metric_id", "candidate_configuration_id", "baseline_configuration_id",
                    "comparison_cohort_id", "complete", "finite_pair_count", "excluded", "label",
                ):
                    if first[key] != second[key]:
                        return False
                if not _close(first["delta"], second["delta"]):
                    return False
                left_ci = first["confidence_interval"] or {}
                right_ci = second["confidence_interval"] or {}
                if left_ci.keys() != right_ci.keys():
                    return False
                for key in left_ci:
                    if not _close(left_ci[key], right_ci[key]):
                        return False
            return True

        checks["paired_deltas"] = deltas_match(left["paired_deltas"], right["paired_deltas"])
        checks["summary"] = left["summary"] == right["summary"]
        deltas_observed = [
            _max_abs_float_delta(left["observations"], right["observations"]),
            _max_abs_float_delta(left["score_rows"], right["score_rows"]),
            _max_abs_float_delta(left["paired_deltas"], right["paired_deltas"]),
        ]
        max_float_delta = (
            None if any(value is None for value in deltas_observed)
            else max(deltas_observed)  # type: ignore[type-var]
        )
        results.append(
            {
                "label": label,
                "reference": str(reference),
                "rerun": str(rerun),
                "checks": checks,
                "matched": all(checks.values()),
                "observations": len(right["observations"]),
                "paired_deltas": len(right["paired_deltas"]),
                "max_abs_float_delta": max_float_delta,
                "sdk_package_digest": right["sdk_package_digest"],
                "source_build_digest": right["source_build_digest"],
                "reference_source_build_digest": left["source_build_digest"],
            }
        )
    package_dir = Path(__file__).resolve().parent
    package_files = {
        path.name: _digest_file(path) for path in sorted(package_dir.glob("*.py"))
    }
    executable = Path(sys.executable).resolve()
    record = {
        "schema_id": "audio-bench/voicebank-reproduction/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "environment": {
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "executable_name": executable.name,
            "executable_sha256": _digest_file(executable),
            "audio_bench_package_sha256": canonical.digest_of(package_files),
            "audio_bench_package_files": str(len(package_files)),
        },
        "float_tolerance_absolute": "1e-9",
        "max_abs_float_delta_observed": (
            None
            if any(item["max_abs_float_delta"] is None for item in results)
            else max(item["max_abs_float_delta"] for item in results)
        ),
        "all_matched": all(item["matched"] for item in results),
        "claim_boundary": (
            "payload-level reproduction of a local sealed comparison; run ids, attempt ids, "
            "timing rows and core digests differ by design and are not claims of bit-identical "
            "execution records"
        ),
        "candidates": results,
    }
    payload = canonical.dumps(record)
    output.mkdir(parents=True, exist_ok=True)
    existing = output / "reproduction.json"
    if existing.exists() and existing.read_bytes() != payload:
        raise ValidationError("reproduction record already exists with different bytes", path=str(output))
    existing.write_bytes(payload)
    return record
