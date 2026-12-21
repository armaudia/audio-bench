#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Convert validated synthetic smoke bundles into cumulative Pages result rows."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from audio_bench import aggregate, canonical  # noqa: E402
from audio_bench.bundle import validate_bundle  # noqa: E402
from audio_bench.errors import ValidationError  # noqa: E402
from audio_bench.submitter_results import load_submitter_result  # noqa: E402


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        return canonical.parse_jsonl(path.read_bytes(), path=str(path))
    except (OSError, ValidationError) as exc:
        raise ValueError(f"cannot read benchmark observations: {exc}") from exc


def _bundle_manifest_digest(bundle: Path) -> str:
    """Digest the explicit manifest or, for smoke bundles, their root manifest records."""
    manifest_path = bundle / "manifest.json"
    if manifest_path.is_file():
        return canonical.digest_of(json.loads(manifest_path.read_text(encoding="utf-8")))
    records = {}
    for path in sorted((*bundle.glob("*.json"), *bundle.glob("*.jsonl"))):
        records[path.name] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    if not records:
        raise ValueError(f"bundle has no root manifest records: {bundle}")
    return canonical.digest_of({"root_manifest_records": records})


def voicebank_baseline_configuration(
    deltas: Mapping[str, Mapping[str, Any]], run_configuration_id: str
) -> str:
    """Resolve one baseline across sealed deltas; the control has no deltas and is its own."""
    baseline_ids = {row["baseline_configuration_id"] for row in deltas.values()}
    if len(baseline_ids) > 1:
        raise ValueError("VoiceBank paired deltas name different baseline configurations")
    return next(iter(baseline_ids)) if baseline_ids else run_configuration_id


def result_from_voicebank_bundle(bundle: Path) -> dict[str, Any]:
    """Public aggregate row for a validated VoiceBank paired-comparison bundle.

    No audio is copied. This is a fixed-cohort aggregate presentation, not qualification.
    """
    report = validate_bundle(bundle)
    if not report.valid:
        raise ValueError(f"invalid benchmark bundle {bundle}: {'; '.join(report.errors)}")
    attempts = sorted((bundle / "runs").glob("*/*"))
    if len(attempts) != 1:
        raise ValueError(f"expected exactly one attempt in VoiceBank bundle {bundle}")
    attempt = attempts[0]
    run = json.loads((attempt / "run.json").read_text(encoding="utf-8"))
    summary = json.loads((attempt / "summary.json").read_text(encoding="utf-8"))
    observations = _load_jsonl(attempt / "observations.jsonl")
    dataset = json.loads((bundle / "dataset.json").read_text(encoding="utf-8"))
    cohort = json.loads((bundle / "cohort.json").read_text(encoding="utf-8"))
    request = json.loads(sorted((bundle / "requests").glob("*.json"))[0].read_text(encoding="utf-8"))
    provider_id = summary.get("provider_id")
    if provider_id not in ("speex.ns.v0", "enh.wiener-reference.v0", "bench.control.voicebank-passthrough.v0"):
        raise ValueError("unsupported VoiceBank provider")
    deltas_path = attempt / "paired-deltas.jsonl"
    deltas = {
        row["metric_id"]: row for row in (
            _load_jsonl(deltas_path) if deltas_path.is_file() else []
        )
    }
    metrics = []
    for metric_id in sorted({row["metric_id"] for row in observations}):
        rows = [row for row in observations if row["metric_id"] == metric_id]
        stats = aggregate.summarize_metric(rows)
        if stats["finite_count"] == 0 or stats["median"] is None:
            continue
        unit = rows[0]["unit"]
        metric = {
            "metric_id": metric_id,
            "label": metric_id,
            "unit": unit,
            "median": stats["median"],
            "mean": stats["mean"],
            "finite_count": stats["finite_count"],
            "display_value": f"{stats['median']:.4g} {unit}".strip(),
            "raw_display_value": f"{stats['median']:.4g} {unit}".strip(),
            "normalized_display_value": None,
        }
        delta = deltas.get(metric_id)
        if delta:
            interval = delta.get("confidence_interval") or {}
            metric.update({
                "paired_delta": delta.get("delta"),
                "paired_ci_low": interval.get("low"),
                "paired_ci_high": interval.get("high"),
                "paired_finite_count": delta.get("finite_pair_count"),
                "paired_complete": delta.get("complete"),
            })
        metrics.append(metric)
    display = {
        "speex.ns.v0": "SpeexDSP noise suppression",
        "enh.wiener-reference.v0": "Classical Wiener reference",
        "bench.control.voicebank-passthrough.v0": "Noisy control (bit-exact passthrough)",
    }[provider_id]
    if not deltas and provider_id != "bench.control.voicebank-passthrough.v0":
        raise ValueError("non-control VoiceBank bundles require sealed paired deltas")
    baseline_configuration_id = voicebank_baseline_configuration(
        deltas, run["configuration_id"]
    )
    return {
        "submission_id": f"voicebank-{provider_id}",
        "result_id": run["run_id"] + ":" + run["attempt_id"],
        "display_name": display,
        "task": "Noise cancellation",
        "category_id": "speech-enhancement",
        "runner_mode": "audio-bench",
        "result_status": "VoiceBank fixed-cohort comparison · not qualification",
        "provider_id": provider_id,
        "suite_id": "voicebank-demand-paired-v1",
        "dataset_id": dataset["dataset_id"],
        "dataset_label": dataset["label"],
        "case_count": len({row["case_id"] for row in observations}),
        "model_digest": None,
        "source": {
            "repository": "armaudia/audio-sdk",
            "revision": json.loads((ROOT / "deps/sdk-source.json").read_text(encoding="utf-8"))["revision"],
            "url": "https://github.com/armaudia/audio-sdk",
        },
        "metrics": metrics,
        "baseline": {
            "configuration_id": baseline_configuration_id,
            "paired_deltas": len(deltas),
            "claim_boundary": cohort.get("target_semantics"),
        },
        "protocol_url": "https://github.com/armaudia/audio-bench/blob/main/suites/voicebank-demand-paired-v1/protocol.json",
        "dataset_source_url": "https://datashare.ed.ac.uk/handle/10283/2791",
        "evidence": {
            "run_id": run["run_id"],
            "attempt_id": run["attempt_id"],
            "configuration_id": run["configuration_id"],
            "sdk_package_digest": run["sdk_package_digest"],
            "harness_digest": request["harness_digest"],
            "bundle_manifest_digest": _bundle_manifest_digest(bundle),
            "machine_fingerprint": run["machine_fingerprint"],
        },
    }


def result_from_bundle(bundle: Path, category_id: str | None = None) -> dict[str, Any]:
    """Create a public summary row from an intact, valid bundle; never copy its audio."""
    report = validate_bundle(bundle)
    if not report.valid:
        raise ValueError(f"invalid benchmark bundle {bundle}: {'; '.join(report.errors)}")
    attempts = sorted((bundle / "runs").glob("*/*"))
    if len(attempts) != 1:
        raise ValueError(f"expected exactly one attempt in smoke bundle {bundle}")
    attempt = attempts[0]
    dataset = json.loads((bundle / "dataset.json").read_text(encoding="utf-8"))
    if "VoiceBank" in dataset.get("label", ""):
        return result_from_voicebank_bundle(bundle)
    run = json.loads((attempt / "run.json").read_text(encoding="utf-8"))
    summary = json.loads((attempt / "summary.json").read_text(encoding="utf-8"))
    observations = _load_jsonl(attempt / "observations.jsonl")
    provider_id = summary.get("provider_id")
    category_id = category_id or ("real-time-processing" if provider_id == "dsp.highpass80.v0" else "speech-enhancement")
    if summary.get("label") != "synthetic functional integration; not qualified":
        raise ValueError("bundle is not the supported synthetic functional smoke")
    metrics = []
    metric_ids = sorted({row["metric_id"] for row in observations})
    for metric_id in metric_ids:
        rows = [row for row in observations if row["metric_id"] == metric_id]
        stats = aggregate.summarize_metric(rows)
        if stats["finite_count"] == 0 or stats["median"] is None:
            continue
        unit = rows[0]["unit"]
        median = stats["median"]
        metrics.append({
            "metric_id": metric_id,
            "label": metric_id,
            "unit": unit,
            "median": median,
            "mean": stats["mean"],
            "finite_count": stats["finite_count"],
            "display_value": f"{median:.4g} {unit}".strip(),
            "raw_display_value": f"{median:.4g} {unit}".strip(),
            "normalized_display_value": None,
        })
    collector = summary.get("collector", {})
    case_frames = sum((int(case["source_samples"]) + 159) // 160
                      for case in collector.get("cases", []))
    cpu_ns = int(collector.get("direct_child_cpu_ns", "0"))
    if case_frames > 0 and cpu_ns > 0:
        latency = cpu_ns / case_frames / 1_000_000
        metrics.append({
            "metric_id": "latency_ms",
            "label": "CPU time per 10 ms frame",
            "unit": "ms",
            "median": latency,
            "finite_count": case_frames,
            "display_value": f"{latency:.4g} ms",
            "raw_display_value": f"{latency:.4g} ms",
            "normalized_display_value": None,
        })
    if category_id == "real-time-processing":
        metrics = [item for item in metrics if item["metric_id"] == "latency_ms"]
    accepted_samples = sum(int(case.get("accepted_samples", case["source_samples"]))
                           for case in collector.get("cases", []))
    wall_ns = int(collector.get("wall_ns", "0"))
    rss_bytes = int(collector.get("direct_child_max_rss_bytes", "0"))
    if accepted_samples > 0 and wall_ns > 0 and cpu_ns > 0:
        audio_seconds = accepted_samples / 16000
        operational = [
            ("cpu_occupancy_cores", "CPU use", cpu_ns / wall_ns, "cores"),
            ("cpu_seconds_per_audio_second", "CPU seconds per audio second", cpu_ns / 1e9 / audio_seconds, "s/s"),
            ("throughput_audio_seconds_per_wall_second", "Audio seconds processed per wall second", audio_seconds / (wall_ns / 1e9), "x real time"),
        ]
        metrics.extend({"metric_id": metric_id, "label": label, "unit": unit,
                        "median": value, "mean": value, "finite_count": 1,
                        "display_value": f"{value:.4g} {unit}", "raw_display_value": f"{value:.4g} {unit}",
                        "normalized_display_value": None}
                       for metric_id, label, value, unit in operational)
    if rss_bytes > 0:
        metrics.append({"metric_id": "peak_worker_rss_bytes", "label": "Worker peak memory",
                        "unit": "bytes", "median": rss_bytes, "mean": rss_bytes, "finite_count": 1,
                        "display_value": f"{rss_bytes / (1024 * 1024):.3g} MiB",
                        "raw_display_value": f"{rss_bytes} bytes", "normalized_display_value": None})
    request_files = sorted((bundle / "requests").glob("*.json"))
    request = json.loads(request_files[0].read_text(encoding="utf-8"))
    suite_id = request.get("suite_id", "synthetic-smoke-v1")
    return {
        "submission_id": f"reference-{provider_id}",
        "result_id": run["run_id"] + ":" + run["attempt_id"],
        "display_name": "Built-in " + {"speex.ns.v0": "Speex noise suppression",
                                           "dsp.highpass80.v0": "High-pass filter"}.get(provider_id, provider_id),
        "task": "Filtering" if category_id == "real-time-processing" else "Noise cancellation",
        "category_id": category_id,
        "runner_mode": "audio-bench",
        "result_status": "Synthetic functional check · not qualification",
        "provider_id": provider_id,
        "suite_id": suite_id,
        "dataset_id": dataset["dataset_id"],
        "model_digest": None,
        "source": {
            "repository": "armaudia/audio-sdk",
            "revision": json.loads((ROOT / "deps/sdk-source.json").read_text(encoding="utf-8"))["revision"],
            "url": "https://github.com/armaudia/audio-sdk",
        },
        "metrics": metrics,
        "evidence": {
            "run_id": run["run_id"],
            "attempt_id": run["attempt_id"],
            "configuration_id": run["configuration_id"],
            "sdk_package_digest": run["sdk_package_digest"],
            "harness_digest": request["harness_digest"],
            "bundle_manifest_digest": _bundle_manifest_digest(bundle),
            "machine_fingerprint": run["machine_fingerprint"],
        },
    }


def result_from_submitter_file(path: Path) -> dict[str, Any]:
    """Convert an explicitly unverified submitter record to the Pages presentation shape."""
    record = load_submitter_result(path)
    category_id = record.get("category_id", "real-time-processing" if record["task"] == "filtering" else "speech-enhancement")
    metrics = []
    for metric in record["metrics"]:
        normalized = metric.get("normalized_median")
        metrics.append({
            "metric_id": metric["metric_id"],
            "label": metric["label"],
            "unit": metric["unit"],
            "median": metric["median"],
            "mean": metric.get("mean"),
            "median_interval_95": metric.get("median_interval_95"),
            "finite_count": metric["finite_count"],
            "display_value": f"{metric['median']:.4g} {metric['unit']}".strip(),
            "raw_display_value": f"{metric['median']:.4g} {metric['unit']}".strip(),
            "normalized_display_value": f"{normalized:.4g} ms" if normalized is not None else None,
            **{key: metric[key] for key in (
                "paired_delta", "paired_ci_low", "paired_ci_high", "paired_finite_count", "paired_complete"
            ) if key in metric},
        })
    row = {
        "submission_id": record["submission_id"],
        "result_id": record["result_id"],
        "display_name": record["display_name"],
        "task": "Filtering" if category_id == "real-time-processing" else "Noise cancellation",
        "category_id": category_id,
        "runner_mode": "submitter-owned",
        "result_status": record["result_status"],
        "provider_id": record["provider_id"],
        "suite_id": record["suite_id"],
        "dataset_id": record["dataset_id"],
        "dataset_label": record.get("dataset_label", record["dataset_id"]),
        "case_count": record.get("case_count"),
        "model_digest": record["model_digest"],
        "source": {
            "visibility": "private",
            "revision": record["source"]["revision"],
            "repository_identity_sha256": record["source"]["repository_identity_sha256"],
        },
        "metrics": metrics,
        "baseline": record["baseline"],
        "evidence": record["evidence"],
    }
    if str(record.get("dataset_label", "")).startswith("VoiceBank+DEMAND"):
        row["protocol_url"] = "https://github.com/armaudia/audio-bench/blob/main/suites/voicebank-demand-paired-v1/protocol.json"
        row["dataset_source_url"] = "https://datashare.ed.ac.uk/handle/10283/2791"
    return row


def build_index(bundles: list[Path], existing: Path | None = None) -> dict[str, Any]:
    rows: dict[str, dict[str, Any]] = {}
    if existing and existing.exists():
        current = json.loads(existing.read_text(encoding="utf-8"))
        if set(current) != {"schema_id", "updated_at", "results"} or current["schema_id"] != "audio-bench/site-results/0.1":
            raise ValueError("existing site results index has an unsupported format")
        for row in current["results"]:
            if not isinstance(row, dict) or not isinstance(row.get("result_id"), str):
                raise ValueError("existing site result has no result_id")
            rows[row["result_id"]] = row
    for bundle in bundles:
        row = result_from_bundle(bundle)
        rows[row["result_id"]] = row
    return _index(rows)


def load_result_removals(paths: list[Path] | None = None) -> set[str]:
    """Load persistent removal requests that suppress exact published result IDs."""
    targets: set[str] = set()
    for item in paths or []:
        files = sorted(item.glob("*.json")) if item.is_dir() else [item]
        for path in files:
            if path.name.startswith("_"):
                continue

            def reject_constant(token: str) -> None:
                raise ValueError(f"invalid JSON numeric constant {token}")

            try:
                request = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f"cannot read result removal request {path}: {exc}") from exc
            if not isinstance(request, dict) or set(request) != {"schema_id", "result_id", "reason"}:
                raise ValueError(f"result removal request has unsupported fields: {path}")
            if request["schema_id"] != "audio-bench/result-removal/0.1":
                raise ValueError(f"result removal request has unsupported schema_id: {path}")
            result_id = request["result_id"]
            reason = request["reason"]
            if not isinstance(result_id, str) or not result_id or result_id != result_id.strip() or len(result_id) > 512:
                raise ValueError(f"result removal request has an invalid result_id: {path}")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                raise ValueError(f"result removal request has an invalid reason: {path}")
            if result_id in targets:
                raise ValueError(f"duplicate result removal request for {result_id!r}")
            targets.add(result_id)
    return targets


def merge_index_files(existing: Path, additions: Path | list[Path] | None, submitter_paths: list[Path] | None = None, removal_paths: list[Path] | None = None) -> dict[str, Any]:
    rows: dict[str, dict[str, Any]] = {}
    indexes = additions if isinstance(additions, list) else [additions]
    for path in (existing, *indexes):
        if path is None:
            continue
        if not path.exists():
            continue
        current = json.loads(path.read_text(encoding="utf-8"))
        if set(current) != {"schema_id", "updated_at", "results"} or current["schema_id"] != "audio-bench/site-results/0.1":
            raise ValueError(f"result index has an unsupported format: {path}")
        if not isinstance(current["results"], list):
            raise ValueError(f"result index results must be a list: {path}")
        for row in current["results"]:
            if not isinstance(row, dict) or not isinstance(row.get("result_id"), str):
                raise ValueError(f"result row lacks a result_id: {path}")
            previous = rows.get(row["result_id"])
            if previous is not None and previous != row:
                raise ValueError(f"conflicting records use result_id {row['result_id']!r}")
            rows[row["result_id"]] = row
    for item in submitter_paths or []:
        files = sorted(item.glob("*.json")) if item.is_dir() else [item]
        for path in files:
            if path.name.startswith("_"):
                continue
            row = result_from_submitter_file(path)
            previous = rows.get(row["result_id"])
            if previous is not None and previous.get("submission_id") != row["submission_id"]:
                raise ValueError(f"conflicting records use result_id {row['result_id']!r}")
            # The validated submitter record is canonical; re-convert it when the display schema evolves.
            rows[row["result_id"]] = row
    for result_id in load_result_removals(removal_paths):
        rows.pop(result_id, None)
    return _index(rows)


def _index(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    for row in rows.values():
        if "category_id" not in row:
            realtime = row.get("task", "").lower() == "filtering" or row.get("provider_id") == "dsp.highpass80.v0"
            row["category_id"] = "real-time-processing" if realtime else "speech-enhancement"
            row["task"] = "Filtering" if realtime else "Noise cancellation"
    ordered = sorted(rows.values(), key=lambda row: (row["submission_id"], row["result_id"]))
    return {
        "schema_id": "audio-bench/site-results/0.1",
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "results": ordered,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--existing", type=Path, help="merge with a prior cumulative Pages index")
    parser.add_argument("--from-index", type=Path, action="append", help="merge rows from a generated result index")
    parser.add_argument("--submitter-results", type=Path, nargs="*", default=[], help="validated submitter result files or directories")
    parser.add_argument("--remove-results", type=Path, nargs="*", default=[], help="persistent exact-result removal request files or directories")
    parser.add_argument("--output", type=Path, default=ROOT / "site/data/results.json")
    parser.add_argument("bundles", type=Path, nargs="*")
    args = parser.parse_args()
    try:
        if args.from_index:
            if args.bundles or not args.existing:
                parser.error("--from-index requires --existing and does not accept bundle arguments")
            index = merge_index_files(args.existing, args.from_index, args.submitter_results, args.remove_results)
        elif args.existing:
            if args.bundles:
                parser.error("--existing without --from-index does not accept bundle arguments")
            index = merge_index_files(args.existing, None, args.submitter_results, args.remove_results)
        else:
            if not args.bundles:
                parser.error("provide bundles or an existing index")
            index = build_index(args.bundles, args.existing)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(index, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"cannot build Pages result index: {exc}") from exc
    print(f"wrote {len(index['results'])} cumulative result rows to {args.output}")


if __name__ == "__main__":
    main()
