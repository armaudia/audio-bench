# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Run the pinned local SDK against the checked-in synthetic suite and seal a bundle."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from . import audio, canonical, ledger, workloads
from .errors import ValidationError
from .scoring import case_input_from_arrays, score_case
from .schemas import Validator


class _FailurePreservingWorkspace:
    """Temporary staging that publishes failure evidence instead of deleting it."""

    def __init__(self, parent: Path, staging_name: str, destination: Path):
        self.parent = parent
        self.staging_name = staging_name
        self.destination = destination
        self.temporary: Path | None = None

    def __enter__(self) -> str:
        self.temporary = Path(tempfile.mkdtemp(prefix=self.staging_name, dir=self.parent))
        return str(self.temporary)

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if self.temporary is None:
            return False
        staging = self.temporary / "bundle"
        if exc is not None and staging.is_dir() and not self.destination.exists():
            message = str(exc).replace("\n", " ")[:512]
            failure = {
                "schema_id": "audio-bench/local-failure-evidence/0.1",
                "reason_code": "backend_failure",
                "diagnostic": message or "execution failed",
                "created_at": _utc_now(),
                "partial_artifacts": [],
            }
            for path in sorted(staging.rglob("*")):
                if path.is_file() and not path.is_symlink() and len(failure["partial_artifacts"]) < 10000:
                    failure["partial_artifacts"].append({
                        "path": path.relative_to(staging).as_posix(),
                        "bytes": str(path.stat().st_size),
                        "sha256": _digest_file(path),
                    })
            ledger.sealed_write(staging / "failure-evidence.json", canonical.dumps(failure))
            os.rename(staging, self.destination)
        shutil.rmtree(self.temporary, ignore_errors=True)
        return False


def _digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _implementation_digest(repository: Path, paths: list[Path]) -> str:
    """Hash a path-labelled implementation inventory so omitted inputs cannot alias."""
    files = {}
    package_root = Path(__file__).resolve().parent
    for path in sorted(paths, key=lambda item: item.as_posix()):
        parts = path.parts
        if len(parts) >= 2 and parts[:2] == ("src", "audio_bench"):
            absolute = package_root.joinpath(*parts[2:])
        else:
            absolute = repository / path
            if not absolute.is_file() and parts and parts[0] == "schemas":
                absolute = package_root / "schema_data" / Path(*parts[1:])
        if not absolute.is_file():
            raise ValidationError(f"implementation identity input is missing: {path}")
        files[path.as_posix()] = _digest_file(absolute)
    return canonical.digest_of(files)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _copy_manifest(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        if entry.name == "smoke-selection.json":
            continue
        target = destination / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target)
        elif entry.is_file():
            shutil.copyfile(entry, target)
        else:
            raise ValidationError(f"unexpected synthetic manifest entry: {entry}")


def _verify_sdk_snapshot(prefix: Path, runtime_data: Path) -> dict[str, Any]:
    lock = canonical.strict_loads((runtime_data / "deps/lock.json").read_bytes())
    dependency = next(item for item in lock["dependencies"] if item["id"] == "audio-sdk-installed-package")
    manifest = runtime_data / "deps/sdk-snapshot/audio-sdk-0.1.0.files.sha256"
    if _digest_file(manifest) != dependency["file_manifest_sha256"]:
        raise ValidationError("bundled SDK manifest digest mismatch")
    archive = prefix.parent / "audio-sdk-0.1.0.tar.gz"
    if _digest_file(archive) != dependency["sha256"]:
        raise ValidationError("SDK archive differs from the pinned smoke dependency")
    expected: dict[str, str] = {}
    for line in manifest.read_text(encoding="ascii").splitlines():
        digest, relative = line.split(None, 1)
        relative = relative.strip()
        if not re.fullmatch(r"audio-sdk-0\.1\.0/[A-Za-z0-9._/-]+", relative) or ".." in Path(relative).parts:
            raise ValidationError(f"unsafe path in pinned SDK manifest: {relative!r}")
        expected[relative.removeprefix("audio-sdk-0.1.0/")] = "sha256:" + digest
    observed = {
        path.relative_to(prefix).as_posix(): _digest_file(path)
        for path in prefix.rglob("*") if path.is_file()
    }
    if observed != expected:
        raise ValidationError("SDK prefix files differ from the pinned manifest")
    return dependency


def _verify_python_environment(runtime_data: Path) -> dict[str, str]:
    lock = canonical.strict_loads((runtime_data / "toolchain-lock.json").read_bytes())
    expected = lock.get("python_dependencies", {})
    actual = {}
    for name in ("numpy", "scipy", "soundfile", "jsonschema", "filelock", "psutil", "pystoi", "rfc8785"):
        actual[name] = importlib.metadata.version(name)
        if expected.get(name) != actual[name]:
            raise ValidationError(
                f"runtime dependency {name} differs from the frozen metric environment; "
                "install the pinned requirements and run scripts/prepare_sdk.py"
            )
    return actual


def _reconstruct_output(raw_path: Path, map_path: Path, count: int) -> np.ndarray:
    raw = np.fromfile(raw_path, dtype="<f4")
    result = np.zeros(count, dtype=np.float32)
    covered = np.zeros(count, dtype=np.bool_)
    intervals = [json.loads(line) for line in map_path.read_text(encoding="utf-8").splitlines()]
    if not intervals:
        raise ValidationError("collector source map is empty")
    # Paced cases may reserve leading warm-up samples in the IPC sequence. The
    # collector records that as a source-map origin; output reconstruction is
    # relative to the first retained source sample, not to absolute sample zero.
    origin = min(int(item["source_start"]) for item in intervals)
    for interval in intervals:
        begin = int(interval["source_start"]) - origin
        end = int(interval["source_end"]) - origin
        output_offset = int(interval["output_offset_samples"]) + int(interval["valid_offset"])
        valid_count = int(interval["valid_count"])
        if begin < 0 or end > count or end - begin != valid_count or output_offset + valid_count > len(raw):
            raise ValidationError("collector source map has an out-of-bounds interval")
        if covered[begin:end].any():
            raise ValidationError("collector source map has duplicate/overlapping valid samples")
        result[begin:end] = raw[output_offset : output_offset + valid_count]
        covered[begin:end] = True
    if not covered.all():
        raise ValidationError(f"collector source map has {int((~covered).sum())} missing samples")
    if not np.isfinite(result).all():
        raise ValidationError("collector output contains non-finite samples")
    return result


def run_sdk_smoke(
    destination: Path,
    *,
    native_build: Path,
    sdk_prefix: Path,
    provider_id: str = "dsp.highpass80.v0",
    repository: Path | None = None,
    plugin_path: Path | None = None,
    descriptor_path: Path | None = None,
    workload_shape_id: str = "builtin.sequential.v1",
    control_id: str | None = None,
    ablation_id: str | None = None,
    parent_configuration_id: str | None = None,
) -> dict[str, Any]:
    """Execute only an explicitly selected pinned built-in provider on synthetic fixtures.

    The destination is created atomically and must not already exist. This is local functional
    evidence, not an official runner, qualification, or publication.
    """
    source_root = Path(__file__).resolve().parents[2]
    repository = repository or (
        source_root if (source_root / "manifests/synthetic/synthetic-16k-v1").is_dir()
        else Path(__file__).resolve().parent / "runtime_data"
    )
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise ValidationError("smoke output destination must be a new path", path=str(destination))
    if (plugin_path is None) != (descriptor_path is None):
        raise ValidationError("candidate plugins require both a library and descriptor")
    if plugin_path is None and provider_id not in {"speex.ns.v0", "dsp.highpass80.v0"}:
        raise ValidationError("non-built-in providers require an explicit candidate plugin")
    shape = workloads.resolve(workload_shape_id)
    if shape.protocol_id != workloads.NATIVE_PROTOCOL:
        raise ValidationError("smoke supports only the frozen native workload contract")
    if plugin_path is not None:
        plugin_path = plugin_path.resolve(strict=True)
        descriptor_path = descriptor_path.resolve(strict=True)
    collector = native_build / "audio_bench_collect"
    driver = native_build / "audio_bench_driver"
    if not collector.is_file() or not driver.is_file():
        raise ValidationError("native driver/collector are not built; configure native/CMakeLists.txt first")

    manifest = repository / "manifests/synthetic/synthetic-16k-v1"
    suite = repository / "suites/synthetic-smoke-v1"
    python_packages = _verify_python_environment(repository)
    checked_sdk = _verify_sdk_snapshot(sdk_prefix, repository)
    dataset = canonical.require_canonical((manifest / "dataset.json").read_bytes())
    if dataset["rights"]["evaluation"]["decision"] != "allowed":
        raise ValidationError("synthetic fixture does not declare local evaluation allowed")
    metadata_command = [str(driver), "--provider", provider_id]
    if plugin_path is not None:
        metadata_command += ["--plugin", str(plugin_path)]
    effective = subprocess.run(
        [*metadata_command, "--effective-config"],
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    if not effective.endswith("\n") or effective.endswith("\n\n") or "\r" in effective:
        raise ValidationError("collector returned malformed effective-config framing")
    effective_config = effective[:-1].encode("utf-8")
    config_record = canonical.require_canonical(effective_config)
    configured_providers = {
        processor.get("id") for processor in config_record.get("processors", [])
        if isinstance(processor, dict)
    }
    if provider_id not in configured_providers:
        raise ValidationError("effective config provider identity mismatch")
    configuration_id = "sha256:" + hashlib.sha256(effective_config).hexdigest()
    validator = Validator()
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
        [*metadata_command, "--descriptor"],
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    if not driver_descriptor.endswith("\n") or driver_descriptor.endswith("\n\n") or "\r" in driver_descriptor:
        raise ValidationError("collector returned malformed provider-descriptor framing")
    driver_descriptor_bytes = driver_descriptor[:-1].encode("utf-8")
    driver_descriptor_record = canonical.require_canonical(driver_descriptor_bytes, path="<driver-descriptor>")
    if driver_descriptor_record.get("provider_id") != provider_id:
        raise ValidationError("driver descriptor identity does not match provider_id")

    descriptor_name = f"{provider_id}.descriptor.json"
    descriptor_candidates = [
        path for path in (
            descriptor_path,
            sdk_prefix / "share/audio-sdk/schemas/providers" / descriptor_name,
            repository / "schema_data/sdk/providers" / descriptor_name,
            Path(__file__).resolve().parent / "schema_data/sdk/providers" / descriptor_name,
        )
        if path is not None and path.is_file()
    ]
    if not descriptor_candidates:
        raise ValidationError(f"pinned provider descriptor is missing: {provider_id}")

    config_descriptor_digest = config_record.get("descriptor_digest")
    driver_digest = "sha256:" + hashlib.sha256(driver_descriptor_bytes).hexdigest()
    if config_descriptor_digest != driver_digest:
        raise ValidationError(
            "effective config descriptor_digest does not match the driver's registered descriptor"
        )
    for candidate in descriptor_candidates:
        candidate_bytes = candidate.read_bytes()
        candidate_record = canonical.require_canonical(candidate_bytes, path=str(candidate))
        if candidate_record.get("provider_id") != provider_id:
            raise ValidationError(f"provider descriptor identity does not match provider_id: {candidate}")
        if "sha256:" + hashlib.sha256(candidate_bytes).hexdigest() != driver_digest:
            raise ValidationError(
                f"pinned provider descriptor does not match the driver's registered descriptor: {candidate}"
            )

    provider_descriptor_bytes = driver_descriptor_bytes
    descriptor_record = driver_descriptor_record
    provider_digest = driver_digest
    environment_snapshot = {
        "system": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "python_packages": python_packages,
    }
    cases = canonical.parse_jsonl((manifest / "cases-0000.jsonl").read_bytes())
    case_set = canonical.require_canonical((manifest / "case-set.json").read_bytes())
    intervals = canonical.require_canonical((manifest / "scored-intervals.json").read_bytes())
    cohort = canonical.require_canonical((suite / "cohort.json").read_bytes())
    case_ids = [row["case_id"] for row in case_set["cases"]]
    if case_ids != sorted(case_ids) or {row["case_id"] for row in cases} != set(case_ids):
        raise ValidationError("synthetic case manifest does not match the frozen case set")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with _FailurePreservingWorkspace(destination.parent, ".audio-bench-smoke-", destination) as tmp:
        staging = Path(tmp) / "bundle"
        staging.mkdir()
        _copy_manifest(manifest, staging)
        (staging / "effective-config.json").write_bytes(effective_config)
        ledger.sealed_write(staging / "provider-descriptor.json", provider_descriptor_bytes)
        ledger.sealed_write(staging / "execution-context.json", context_payload)
        for source_name, bundle_name in (
            ("cohort.json", "cohort.json"),
            ("preprocessing-recipe.json", "recipe-preprocessing.json"),
            ("alignment-recipe.json", "recipe-alignment.json"),
        ):
            shutil.copyfile(suite / source_name, staging / bundle_name)
        (staging / "requests").mkdir()
        attempt_id, run_id, request_id = (str(uuid.uuid4()) for _ in range(3))
        metrics = sorted(item["metric_id"] for item in cohort["metric_set"])
        registry = canonical.strict_loads((repository / "registry/catalog.json").read_bytes())
        request = {
            "schema_id": "audio-bench/request/0.1",
            "request_id": request_id,
            "source_request_key": f"local-synthetic-smoke-{attempt_id}",
            "sequence": "1",
            "sdk_package_digest": checked_sdk["sha256"],
            "harness_revision": "audio-bench-local-smoke-v1",
            "harness_digest": _implementation_digest(repository, [
                *[Path("src/audio_bench") / path.name for path in Path(__file__).resolve().parent.glob("*.py")],
                *[Path("src/audio_bench/report_assets") / path.name
                  for path in (Path(__file__).resolve().parent / "report_assets").iterdir() if path.is_file()],
                *[Path("locks") / path.name for path in (repository / "locks").glob("*.lock")],
                *[Path("suites/synthetic-smoke-v1") / path.name
                  for path in (repository / "suites/synthetic-smoke-v1").iterdir() if path.is_file()],
                Path("schemas/index.json"), Path("deps/lock.json"), Path("toolchain-lock.json"),
                Path("pyproject.toml"), Path("registry/catalog.json"),
                Path("native/src/provider_plugin.hpp"),
            ]),
            "registry_snapshot_id": canonical.digest_of(registry),
            "matrix": [{
                "configuration_id": configuration_id,
                "provider_digest": provider_digest,
                "cohort_id": cohort["comparison_cohort_id"],
                "expected_case_ids": case_ids,
                "expected_metric_ids": metrics,
                "expected_artifact_paths": sorted([
                    "attempt-start.json", "effective-config.json", "environment.json",
                    "provider-descriptor.json", "execution-context.json", "workload-result.json",
                    "observations.jsonl", "score-rows.jsonl", "outputs.jsonl",
                    "summary.json", "paired-deltas.jsonl", "collector-summary.json",
                    "collector-output/collector-summary.json",
                    *[f"rendered/{case_id}.wav" for case_id in case_ids],
                    *[f"source-maps/{case_id}.jsonl" for case_id in case_ids],
                    *[f"collector-output/{case_id}.raw.f32" for case_id in case_ids],
                    *[f"collector-output/{case_id}.intervals.jsonl" for case_id in case_ids],
                    *[f"collector-output/{case_id}.pacing.jsonl" for case_id in case_ids],
                ]),
            }],
            "required_artifact_types": [
                "observation", "score-row", "output", "summary", "paired-delta", "inventory",
            ],
            "created_at": _utc_now(),
            "resource_profile_id": "local-functional-smoke",
            "requested_target_id": "personal-workstation-not-qualified",
        }
        ledger.store_request(staging, request)
        attempt_start = staging / "runs" / run_id / attempt_id / "attempt-start.json"
        ledger.sealed_write(attempt_start, canonical.dumps({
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
        with tempfile.TemporaryDirectory(prefix="audio-bench-smoke-input-") as input_tmp:
            input_dir = Path(input_tmp)
            config_path = input_dir / "effective-config.json"
            config_path.write_bytes(effective_config + b"\n")
            input_files = []
            for case_id in case_ids:
                source = staging / "audio" / f"{case_id}.noisy.wav"
                samples = audio.read_wav(source)
                input_path = input_dir / f"{case_id}.f32"
                input_path.write_bytes(samples.astype("<f4", copy=False).tobytes())
                input_files.append(input_path)
            started = _utc_now()
            command = [
                str(collector), "--driver", str(driver), "--provider", provider_id,
                "--output-dir", str(native_output),
            ]
            if shape.pacing_profile_id is not None:
                command += ["--paced", "--warmup-ms", "10"]
            if plugin_path is not None:
                command += ["--plugin", str(plugin_path), "--config-file", str(config_path),
                            "--descriptor-file", str(staging / "provider-descriptor.json")]
            for path in input_files:
                command += ["--input", str(path)]
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=300)
            collector_identity = canonical.strict_loads((native_output / "collector-summary.json").read_bytes())
            expected_identity = {
                "sdk_package_digest": checked_sdk["sha256"],
                "sdk_build_id": checked_sdk["build_id"],
                "sdk_config_digest": configuration_id,
                "provider_id": provider_id,
            }
            for field, expected in expected_identity.items():
                if collector_identity.get(field) != expected:
                    raise ValidationError(f"native collector identity mismatch: {field}; rebuild against the pinned SDK")
            # Native frames stay frozen; the bench seals workload identity around the report.
            collector_identity.update({
                "execution_context_id": context_id,
                "workload_id": workload_shape_id,
                "stream_index": "0",
                "label": "synthetic local collector evidence; not qualification",
            })
            validator.validate("collector-summary", collector_identity, path="collector-summary.json")
            expected_mode = "paced" if shape.pacing_profile_id is not None else "sequential"
            if collector_identity["mode"] != expected_mode:
                raise ValidationError(f"collector mode disagrees with workload shape: {workload_shape_id}")
            for pace_file in sorted(native_output.glob("*.pacing.jsonl")):
                for record in canonical.parse_jsonl(pace_file.read_bytes(), path=str(pace_file)):
                    validator.validate("pacing-record", record, path=str(pace_file))

            conformance = repository / "docs/task-evidence/artifacts/sdk-conformance"
            conformance_digest = canonical.digest_of({
                "speex": _digest_file(conformance / "speex-report.json"),
                "highpass": _digest_file(conformance / "highpass-report.json"),
            })
            toolchain = repository / "toolchain-lock.json"
            sdk_archive = sdk_prefix.parent / "audio-sdk-0.1.0.tar.gz"
            sdk_digest = _digest_file(sdk_archive)
            if sdk_digest != request["sdk_package_digest"]:
                raise ValidationError("SDK archive changed since the pinned smoke request")
            now = _utc_now()
            run = {
                "schema_id": "audio-bench/run/0.1",
                "request_id": request_id,
                "run_id": run_id,
                "attempt_id": attempt_id,
                "configuration_id": configuration_id,
                "comparison_cohort_id": cohort["comparison_cohort_id"],
                "expected_case_metric_set_id": canonical.digest_of([
                    [case_id, metric_id] for case_id in case_ids for metric_id in metrics
                ]),
                "sdk_package_digest": sdk_digest,
                "provider_digest": provider_digest,
                "conformance_digest": conformance_digest,
                "source_build_digest": canonical.digest_of({
                    "driver_executable": _digest_file(driver),
                    "collector_executable": _digest_file(collector),
                    "candidate_plugin": _digest_file(plugin_path) if plugin_path is not None else None,
                    "native_sources": _implementation_digest(repository, [
                        Path("native/src/driver.cpp"), Path("native/src/collect.cpp"),
                        Path("native/src/wire.cpp"), Path("native/src/wire.hpp"),
                        Path("native/CMakeLists.txt"),
                    ]),
                }),
                "toolchain_lock_digest": _digest_file(toolchain),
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
            retained_native_output = attempt / "collector-output"
            shutil.move(native_output, retained_native_output)
            native_output = retained_native_output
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
                raw_path = native_output / f"{case_id}.raw.f32"
                native_map = native_output / f"{case_id}.intervals.jsonl"
                output = _reconstruct_output(raw_path, native_map, count)
                source_map = maps_dir / f"{case_id}.jsonl"
                shutil.copyfile(native_map, source_map)
                wav_path = rendered / f"{case_id}.wav"
                audio.write_wav(wav_path, output)
                clean = audio.read_wav(staging / "audio" / f"{case_id}.clean.wav")
                noisy = audio.read_wav(staging / "audio" / f"{case_id}.noisy.wav")
                case = case_by_id[case_id]
                start_sample = int(interval_by_id[case_id]["start_sample"])
                end_sample = int(interval_by_id[case_id]["end_sample"])
                scored = score_case(
                    case_input_from_arrays(case_id=case_id, clean=clean, noisy=noisy, output=output),
                    interval=(start_sample, end_sample),
                    metric_ids=metrics,
                    run_id=run_id,
                    attempt_id=attempt_id,
                    configuration_id=configuration_id,
                    comparison_cohort_id=cohort["comparison_cohort_id"],
                )
                observations.extend(scored)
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
                    "source_input_digest": case["noisy_file_digest"],
                    "sdk_config_digest": configuration_id,
                    "preview": None,
                })
            # The collector summary binds measured timing/resources. Its config digest is obtained
            # from the installed SDK and recorded by the native collector (validated below).
            collector_summary = collector_identity
            config_digest = collector_summary.get("sdk_config_digest")
            if not isinstance(config_digest, str) or not canonical.is_digest(config_digest):
                raise ValidationError("native collector summary lacks an SDK effective-config digest")
            if config_digest != configuration_id:
                raise ValidationError("collector config digest differs from frozen effective configuration")
            ledger.sealed_write(attempt / "collector-summary.json", canonical.dumps(collector_summary))
            pacing_digests = sorted(
                ledger.sha256_bytes(path.read_bytes())
                for path in sorted(native_output.glob("*.pacing.jsonl"))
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
                "collector_summary_digest": ledger.sha256_bytes(canonical.dumps(collector_summary)),
                "pacing_digest": canonical.digest_of(pacing_digests),
                "observation_count": str(len(observations)),
                "output_count": str(len(outputs)),
                "mode": expected_mode,
                "pacing_profile_id": shape.pacing_profile_id,
            })
            ledger.sealed_write(attempt / "workload-result.json", canonical.dumps(workload_result))
            summary = {
                "schema_id": "audio-bench/summary/0.1",
                "label": "synthetic functional integration; not qualified",
                "provider_id": provider_id,
                "sdk_build_id": collector_summary["sdk_build_id"],
                "execution_context_id": context_id,
                "workload_shape_id": workload_shape_id,
                "workload_result_digest": ledger.sha256_bytes(
                    (attempt / "workload-result.json").read_bytes()
                ),
                "collector": collector_summary,
                "finite_metric_counts": {
                    metric_id: sum(1 for row in observations if row["metric_id"] == metric_id and row["value"] is not None)
                    for metric_id in metrics
                },
            }
            ledger.seal_attempt(
                attempt,
                request=request,
                matrix_entry=request["matrix"][0],
                observations=observations,
                outputs=outputs,
                summary=summary,
                dataset_id=case_set["dataset_id"],
                comparison_cohort_id=cohort["comparison_cohort_id"],
                scored_interval_set_id=cohort["scored_interval_set_id"],
                metric_set_digest=canonical.digest_of(cohort["metric_set"]),
                registry_snapshot_id=request["registry_snapshot_id"],
                validator=validator,
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.rename(staging, destination)
    return {
        "bundle": str(destination),
        "provider_id": provider_id,
        "workload_shape_id": workload_shape_id,
        "execution_context_id": context_id,
        "cases": len(case_ids),
        "metrics_per_case": len(metrics),
        "status": "passed",
        "qualification": "not_assessed",
        "label": "synthetic local functional evidence; not qualification",
    }
