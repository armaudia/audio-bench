# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Offline bundle validation.

A bundle is a directory of canonical control records:

    dataset.json, cases-*.jsonl, case-set.json, scored-intervals.json, cohort.json,
    recipe-*.json, requests/<request_id>.json,
    runs/<run_id>/<attempt_id>/{run,core,inventory,summary}.json + {observations,outputs}.jsonl,
    reviews/<review_id>.json, exports/<export_id>.json, audio/*.wav

Validation never executes candidate code, never fetches a remote schema and never repairs a
record: an altered payload fails. Every error is collected so an operator sees the whole block.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import aggregate, audio, canonical, ledger, metrics, schemas, scoring
from .errors import ValidationError
from .legacy import LEGACY_DESCRIPTOR_MISMATCHES as _LEGACY_DESCRIPTOR_MISMATCHES
from .schemas import Validator

ALLOWED_TOP_LEVEL_FILES = {
    "dataset.json",
    "case-set.json",
    "scored-intervals.json",
    "cohort.json",
    "export-candidate.json",
    "effective-config.json",
    "provider-descriptor.json",
    "execution-context.json",
    "failure-evidence.json",
    "manifest.json",
}
ALLOWED_PREFIXES = ("cases-", "files-", "recipe-")
ALLOWED_DIRECTORIES = {"audio", "requests", "runs", "reviews", "exports"}


@dataclass
class BundleReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def valid(self) -> bool:
        return not self.errors

    def add(self, message: str) -> None:
        self.errors.append(message)

    def as_dict(self) -> dict[str, Any]:
        return {"valid": self.valid, "errors": self.errors, "warnings": self.warnings, "counts": self.counts}


def _rel(path: Path, root: Path) -> str:
    return str(path.relative_to(root))


def _is_legacy_descriptor_mismatch(
    root: Path, *, config_record: Mapping[str, Any], descriptor_digest: str
) -> bool:
    processors = config_record.get("processors")
    if not isinstance(processors, list) or len(processors) != 1 or not isinstance(processors[0], dict):
        return False
    provider_id = processors[0].get("id")
    known = _LEGACY_DESCRIPTOR_MISMATCHES.get(provider_id)
    if not known:
        return False
    if (
        config_record.get("descriptor_digest") != known["driver_descriptor_digest"]
        or descriptor_digest != known["sealed_provider_digest"]
    ):
        return False
    attempts = ledger.find_attempts(root)
    if not attempts:
        return False
    for attempt_dir in attempts:
        try:
            run = canonical.require_canonical((attempt_dir / "run.json").read_bytes(), path="run.json")
        except ValidationError:
            return False
        if run.get("provider_digest") != known["sealed_provider_digest"]:
            return False
        descriptor_path = attempt_dir / "provider-descriptor.json"
        if not descriptor_path.is_file():
            return False
        if "sha256:" + hashlib.sha256(descriptor_path.read_bytes()).hexdigest() != known["sealed_provider_digest"]:
            return False
    return True


def _check_layout(root: Path, report: BundleReport) -> None:
    for entry in root.iterdir():
        name = entry.name
        if entry.is_dir():
            if name not in ALLOWED_DIRECTORIES:
                report.add(f"undeclared directory in bundle: {name}")
            continue
        if name in ALLOWED_TOP_LEVEL_FILES or any(name.startswith(prefix) for prefix in ALLOWED_PREFIXES):
            continue
        report.add(f"undeclared file in bundle: {name}")


def validate_bundle(root: Path, *, validator: Validator | None = None) -> BundleReport:
    validator = validator or Validator()
    report = BundleReport()
    root = root.resolve()
    if not root.is_dir():
        report.add(f"bundle directory does not exist: {root}")
        return report
    _check_layout(root, report)

    records: dict[str, dict[str, Any]] = {}
    cases: list[dict[str, Any]] = []
    file_records: list[dict[str, Any]] = []

    def load(relative: str, kind: str) -> dict[str, Any] | None:
        path = root / relative
        if not path.is_file():
            report.add(f"missing required record: {relative}")
            return None
        try:
            record = canonical.require_canonical(path.read_bytes(), path=relative)
            validator.validate(kind, record, path=relative)
        except ValidationError as exc:
            report.add(str(exc))
            return None
        records[kind] = record
        return record

    dataset = load("dataset.json", "dataset")
    case_set = load("case-set.json", "case-set")
    intervals = load("scored-intervals.json", "scored-intervals")
    cohort = load("cohort.json", "cohort")
    context_path = root / "execution-context.json"
    if context_path.is_file():
        try:
            context = canonical.require_canonical(context_path.read_bytes(), path="execution-context.json")
            validator.validate("execution-context", context, path="execution-context.json")
            records["execution-context"] = context
        except ValidationError as exc:
            report.add(str(exc))

    shard_files = sorted(root.glob("cases-*.jsonl"))
    if not shard_files:
        report.add("missing case shard (cases-*.jsonl)")
    for shard in shard_files:
        try:
            for record in canonical.parse_jsonl(shard.read_bytes(), path=_rel(shard, root)):
                validator.validate("case", record, path=_rel(shard, root))
                cases.append(record)
        except ValidationError as exc:
            report.add(str(exc))
    file_shards = sorted(root.glob("files-*.jsonl"))
    if not file_shards:
        report.add("missing encoded file inventory shard (files-*.jsonl)")
    actual_file_shards = []
    for shard in file_shards:
        try:
            payload = shard.read_bytes()
            parsed = canonical.parse_jsonl(payload, path=_rel(shard, root))
            for record in parsed:
                validator.validate("asset-file", record, path=_rel(shard, root))
                file_records.append(record)
            actual_file_shards.append(
                {
                    "shard_digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                    "records": str(len(parsed)),
                    "bytes": str(len(payload)),
                }
            )
        except ValidationError as exc:
            report.add(str(exc))
    ids = [record.get("case_id") for record in cases]
    if len(set(ids)) != len(ids):
        report.add("duplicate case_id across case shards")

    if dataset is not None and cases:
        try:
            schemas.verify_dataset_identity(dataset, cases, path="dataset.json")
        except ValidationError as exc:
            report.add(str(exc))
        declared = sorted(dataset["file_shards"], key=lambda entry: entry["shard_digest"])
        actual = sorted(actual_file_shards, key=lambda entry: entry["shard_digest"])
        if declared != actual:
            report.add("encoded file inventory shards do not match dataset.json")
        case_ids = {record["case_id"] for record in cases}
        file_paths = [record["relative_path"] for record in file_records]
        if len(file_paths) != len(set(file_paths)):
            report.add("duplicate relative_path in encoded file inventory")
        file_case_roles = [(record["case_id"], record["role"]) for record in file_records]
        if len(file_case_roles) != len(set(file_case_roles)):
            report.add("duplicate case_id/role in encoded file inventory")
        cases_by_id = {record["case_id"]: record for record in cases}
        for entry in file_records:
            case = cases_by_id.get(entry["case_id"])
            if case is None:
                report.add(f"asset file inventory references unknown case {entry['case_id']}")
                continue
            if (
                entry["speaker_id"] != case["speaker_id"]
                or entry["session_id"] != case["session_id"]
                or entry["partition"] != case["source_partition"]
                or entry["sample_count"] != case["sample_count"]
            ):
                report.add(f"asset file metadata disagrees with case {entry['case_id']}")
        for case in cases:
            expected_roles = {"noisy"} | ({"clean"} if case["clean_file_digest"] is not None else set())
            actual_roles = {item["role"] for item in file_records if item["case_id"] == case["case_id"]}
            if expected_roles != actual_roles:
                report.add(f"case {case['case_id']} file roles mismatch: expected {sorted(expected_roles)}, got {sorted(actual_roles)}")
            for role, digest_field in (("clean", "clean_file_digest"), ("noisy", "noisy_file_digest")):
                if case[digest_field] is None and role == "clean":
                    continue
                file_entry = next(
                    (
                        item for item in file_records
                        if item["case_id"] == case["case_id"] and item["role"] == role
                    ),
                    None,
                )
                if file_entry is None:
                    report.add(f"case {case['case_id']} lacks {role} file inventory")
                elif file_entry["decoded_pcm_sha256"] != case[digest_field]:
                    report.add(f"case {case['case_id']} {role} PCM digest differs from file inventory")
        for entry in file_records:
            path = root / entry["relative_path"]
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(root)
                info = path.lstat()
                if not path.is_file() or path.is_symlink() or info.st_nlink != 1:
                    raise ValidationError("asset is not an unlinked regular file", path=str(path))
                if str(path.stat().st_size) != entry["file_bytes"]:
                    raise ValidationError("encoded file byte count mismatch", path=str(path))
                if audio.encoded_digest(path) != entry["file_sha256"]:
                    raise ValidationError("encoded file SHA-256 mismatch", path=str(path))
                samples = audio.read_wav(path)
                if str(len(samples)) != entry["sample_count"]:
                    raise ValidationError("decoded sample count mismatch", path=str(path))
                if audio.pcm_digest(samples) != entry["decoded_pcm_sha256"]:
                    raise ValidationError("decoded PCM SHA-256 mismatch", path=str(path))
            except (OSError, ValueError, ValidationError) as exc:
                report.add(f"asset file validation failed for {entry['relative_path']}: {exc}")
        if case_set is not None:
            if case_set["dataset_id"] != dataset["dataset_id"]:
                report.add("case-set references a different dataset")
            if {entry["case_id"] for entry in case_set["cases"]} != case_ids:
                report.add("case-set case IDs do not match the case shards")
            if case_set["task"] != next(iter({record["task"] for record in cases}), case_set["task"]):
                report.add("case-set task differs from the case records")
        for record in cases:
            if record["dataset_id"] != dataset["dataset_id"]:
                report.add(f"case {record['case_id']} references a different dataset")

    if intervals is not None and case_set is not None:
        if intervals["case_set_id"] != case_set["case_set_id"]:
            report.add("scored intervals reference a different case set")
        expected_ids = {entry["case_id"] for entry in case_set["cases"]}
        delivered_ids = {entry["case_id"] for entry in intervals["entries"]}
        if expected_ids != delivered_ids:
            report.add(
                f"scored interval coverage mismatch: missing {sorted(expected_ids - delivered_ids)}, "
                f"extra {sorted(delivered_ids - expected_ids)}"
            )
        for entry in intervals["entries"]:
            match = next((case for case in case_set["cases"] if case["case_id"] == entry["case_id"]), None)
            if match is not None and int(entry["end_sample"]) > int(match["sample_count"]):
                report.add(f"scored interval for {entry['case_id']} exceeds the case length")

    if cohort is not None:
        if dataset is not None and cohort["dataset_manifest_id"] != dataset["dataset_id"]:
            report.add("cohort references a different dataset manifest")
        if case_set is not None and cohort["case_set_id"] != case_set["case_set_id"]:
            report.add("cohort references a different case set")
        if intervals is not None and cohort["scored_interval_set_id"] != intervals["scored_interval_set_id"]:
            report.add("cohort references a different scored interval set")
        for metric in cohort["metric_set"]:
            if metric["metric_id"] not in metrics.METRICS:
                report.add(f"cohort metric {metric['metric_id']} is not implemented here")
        recipe_files = {
            canonical.require_canonical(path.read_bytes(), path=_rel(path, root))["recipe_id"]
            for path in sorted(root.glob("recipe-*.json"))
        }
        for name, value in (
            ("preprocessing_recipe_id", cohort["preprocessing_recipe_id"]),
            ("alignment_protocol_id", cohort["alignment_protocol_id"]),
        ):
            if recipe_files and value not in recipe_files:
                report.add(f"cohort {name} does not match a bundled recipe record")

    requests: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "requests").glob("*.json")) if (root / "requests").is_dir() else []:
        try:
            record = canonical.require_canonical(path.read_bytes(), path=_rel(path, root))
            validator.validate("request", record, path=_rel(path, root))
            requests[record["request_id"]] = record
        except ValidationError as exc:
            report.add(str(exc))

    config_path = root / "effective-config.json"
    if config_path.exists():
        try:
            config_bytes = config_path.read_bytes()
            canonical.require_canonical(config_bytes, path=_rel(config_path, root))
            config_digest = "sha256:" + hashlib.sha256(config_bytes).hexdigest()
            for request in requests.values():
                if not any(row["configuration_id"] == config_digest for row in request["matrix"]):
                    report.add(f"{_rel(config_path, root)} digest is not referenced by a request matrix")
        except ValidationError as exc:
            report.add(str(exc))
    descriptor_path = root / "provider-descriptor.json"
    descriptor_digest = None
    if descriptor_path.exists():
        try:
            descriptor_bytes = descriptor_path.read_bytes()
            descriptor = canonical.require_canonical(descriptor_bytes, path=_rel(descriptor_path, root))
            descriptor_digest = "sha256:" + hashlib.sha256(descriptor_bytes).hexdigest()
            for request in requests.values():
                if not any(row["provider_digest"] == descriptor_digest for row in request["matrix"]):
                    report.add(f"{_rel(descriptor_path, root)} digest is not referenced by a request matrix")
            if descriptor.get("schema_id") != "audio-sdk/descriptor/0.1":
                report.add(f"{_rel(descriptor_path, root)} is not an SDK provider descriptor")
        except ValidationError as exc:
            report.add(str(exc))
    if config_path.exists() and descriptor_digest is not None:
        try:
            config_record = canonical.require_canonical(config_path.read_bytes(), path=_rel(config_path, root))
            config_descriptor = config_record.get("descriptor_digest")
            if config_descriptor != descriptor_digest:
                legacy = _is_legacy_descriptor_mismatch(
                    root, config_record=config_record, descriptor_digest=descriptor_digest
                )
                message = (
                    f"{_rel(config_path, root)} descriptor_digest differs from bundled provider descriptor"
                )
                if legacy:
                    report.warnings.append(message + " (preserved legacy bundle identity)")
                else:
                    report.add(message)
        except ValidationError as exc:
            report.add(str(exc))

    attempts = 0
    for attempt_dir in ledger.find_attempts(root):
        attempts += 1
        relative = _rel(attempt_dir, root)
        try:
            run = canonical.require_canonical((attempt_dir / "run.json").read_bytes())
            request = requests.get(run["request_id"])
            if request is None:
                report.add(f"{relative}: request {run['request_id']} is not bundled")
                continue
            ledger.verify_attempt(attempt_dir, request=request, validator=validator)
            entry = ledger.matrix_entry_for(request, run)
            observations = canonical.parse_jsonl((attempt_dir / "observations.jsonl").read_bytes())
            expected = {
                (case_id, metric_id)
                for case_id in entry["expected_case_ids"]
                for metric_id in entry["expected_metric_ids"]
            }
            matrix = aggregate.check_matrix(expected, observations)
            score_rows_path = attempt_dir / "score-rows.jsonl"
            if score_rows_path.is_file():
                context_path = attempt_dir / "execution-context.json"
                if not context_path.is_file():
                    report.add(f"{relative}: score rows exist without a frozen execution context")
                else:
                    try:
                        context = canonical.require_canonical(
                            context_path.read_bytes(), path=f"{relative}/execution-context.json"
                        )
                        validator.validate("execution-context", context, path=f"{relative}/execution-context.json")
                        score_rows = canonical.parse_jsonl(
                            score_rows_path.read_bytes(), path=f"{relative}/score-rows.jsonl"
                        )
                        for row in score_rows:
                            validator.validate("score-row", row, path=f"{relative}/score-rows.jsonl")
                        expected_rows = scoring.score_rows_from_observations(
                            observations, context=context, validator=validator
                        )
                        if score_rows != expected_rows:
                            report.add(f"{relative}: score rows do not match observations and context")
                        matrix = aggregate.check_matrix(
                            expected, score_rows, context_id=context["execution_context_id"]
                        )
                    except ValidationError as exc:
                        report.add(str(exc))
            else:
                matrix = aggregate.check_matrix(expected, observations)
            paired_deltas_path = attempt_dir / "paired-deltas.jsonl"
            if paired_deltas_path.is_file():
                try:
                    deltas = canonical.parse_jsonl(
                        paired_deltas_path.read_bytes(), path=f"{relative}/paired-deltas.jsonl"
                    )
                    for delta in deltas:
                        validator.validate("paired-delta", delta, path=f"{relative}/paired-deltas.jsonl")
                        if delta["candidate_configuration_id"] != run["configuration_id"]:
                            report.add(f"{relative}: paired delta candidate configuration differs from run")
                        if delta["comparison_cohort_id"] != run["comparison_cohort_id"]:
                            report.add(f"{relative}: paired delta cohort differs from run")
                except ValidationError as exc:
                    report.add(str(exc))
            if not matrix["complete"]:
                report.add(
                    f"{relative}: incomplete expected matrix (missing {matrix['missing']}, "
                    f"extra {matrix['extra']}, duplicates {matrix['duplicates']})"
                )
            if run["status"] != matrix["status"]:
                report.add(
                    f"{relative}: run status {run['status']} disagrees with observation status {matrix['status']}"
                )
            core = canonical.require_canonical((attempt_dir / "core.json").read_bytes())
            if cohort is not None and run["comparison_cohort_id"] != cohort["comparison_cohort_id"]:
                report.add(f"{relative}: run cohort does not match cohort.json")
            if cohort is not None and core["comparison_cohort_id"] != cohort["comparison_cohort_id"]:
                report.add(f"{relative}: core cohort does not match cohort.json")

            root_context = records.get("execution-context")
            if root_context is not None:
                context_id = root_context["execution_context_id"]

                def read_attempt_record(name: str, kind: str | None = None) -> tuple[dict[str, Any] | None, bytes]:
                    path = attempt_dir / name
                    label = f"{relative}/{name}"
                    if not path.is_file():
                        report.add(f"{label}: missing required execution-context record")
                        return None, b""
                    try:
                        payload = path.read_bytes()
                        record = canonical.require_canonical(payload, path=label)
                        if kind is not None:
                            validator.validate(kind, record, path=label)
                        return record, payload
                    except ValidationError as exc:
                        report.add(str(exc))
                        return None, b""

                attempt_context, _ = read_attempt_record("execution-context.json", "execution-context")
                attempt_start, _ = read_attempt_record("attempt-start.json")
                workload_result, _ = read_attempt_record("workload-result.json", "workload-result")
                collector_summary, collector_bytes = read_attempt_record(
                    "collector-summary.json", "collector-summary"
                )
                summary_record, _ = read_attempt_record("summary.json")
                if attempt_context is not None:
                    if attempt_context["execution_context_id"] != context_id:
                        report.add(f"{relative}: attempt execution context differs from bundle context")
                    compatibility = root_context["compatibility_identity"]
                    if compatibility["sdk_package_digest"] != run["sdk_package_digest"]:
                        report.add(f"{relative}: context SDK package digest differs from run")
                    if compatibility["sdk_config_digest"] != run["configuration_id"]:
                        report.add(f"{relative}: context SDK config digest differs from run")
                for name, record in (
                    ("attempt-start.json", attempt_start),
                    ("summary.json", summary_record),
                ):
                    if record is not None and record.get("execution_context_id") != context_id:
                        report.add(f"{relative}/{name} does not reference the bundle execution context")
                if collector_summary is not None:
                    if collector_summary.get("execution_context_id") != context_id:
                        report.add(f"{relative}: collector summary does not reference the bundle execution context")
                    if collector_summary.get("workload_id") != root_context["workload_shape_id"]:
                        report.add(f"{relative}: collector summary workload disagrees with the execution context")
                pacing_digests: list[str] = []
                for path in sorted((attempt_dir / "collector-output").glob("*.pacing.jsonl")):
                    label = _rel(path, root)
                    try:
                        payload = path.read_bytes()
                        for record in canonical.parse_jsonl(payload, path=label):
                            validator.validate("pacing-record", record, path=label)
                        pacing_digests.append("sha256:" + hashlib.sha256(payload).hexdigest())
                    except ValidationError as exc:
                        report.add(str(exc))
                if workload_result is not None:
                    if workload_result["execution_context_id"] != context_id:
                        report.add(f"{relative}: workload result does not reference the bundle execution context")
                    if attempt_context is not None:
                        expected_digest = canonical.digest_of(attempt_context)
                        if workload_result["execution_context_digest"] != expected_digest:
                            report.add(f"{relative}: workload result context digest differs from the attempt context")
                    if collector_bytes:
                        expected = "sha256:" + hashlib.sha256(collector_bytes).hexdigest()
                        if workload_result.get("collector_summary_digest") != expected:
                            report.add(f"{relative}: workload result collector digest differs from the sealed summary")
                    expected_pacing = canonical.digest_of(sorted(pacing_digests))
                    if workload_result.get("pacing_digest") != expected_pacing:
                        report.add(f"{relative}: workload result pacing digest differs from the sealed pacing rows")
            if case_set is not None:
                missing_cases = set(entry["expected_case_ids"]) - {case["case_id"] for case in case_set["cases"]}
                if missing_cases:
                    report.add(f"{relative}: expected cases absent from the case set: {sorted(missing_cases)}")
            for row in observations:
                if row["attempt_id"] != run["attempt_id"]:
                    report.add(f"{relative}: observation belongs to a different attempt")
                    break
        except ValidationError as exc:
            report.add(str(exc))

    core_digests = {
        canonical.require_canonical((path / "core.json").read_bytes())["core_digest"]
        for path in ledger.find_attempts(root)
        if (path / "core.json").is_file()
    }
    for path in sorted((root / "reviews").glob("*.json")) if (root / "reviews").is_dir() else []:
        try:
            review = canonical.require_canonical(path.read_bytes(), path=_rel(path, root))
            validator.validate("review", review, path=_rel(path, root))
            if review["result_core_digest"] not in core_digests:
                report.add(f"{_rel(path, root)}: review references an unknown core")
        except ValidationError as exc:
            report.add(str(exc))

    report.counts.update(
        {
            "cases": len(cases),
            "requests": len(requests),
            "attempts": attempts,
            "reviews": len(list((root / "reviews").glob("*.json"))) if (root / "reviews").is_dir() else 0,
        }
    )
    if not core_digests and attempts:
        report.warnings.append("no sealed cores present")
    return report
