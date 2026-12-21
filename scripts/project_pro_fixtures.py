#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Project reviewed, locally executed Pro fixtures into public numeric rows."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path

from validate_site import validate_index

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "qualification/pro-fixture-metrics.json"
SUITE = "pro-synthetic-fixtures-v1"


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def read_metric(report: dict, path: list[str | int]) -> float | int:
    value = report
    for key in path:
        value = value[key]
    if isinstance(value, str):
        value = float(value)
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError(f"no finite measurement at {path}")
    return value


def project(reports: Path, source_revisions: dict[str, str], source_identity: str) -> dict:
    specs = json.loads(CATALOG.read_bytes())
    harness_digest = digest(Path(__file__).read_bytes())
    rows = []
    for spec in specs:
        raw = (reports / spec["report"]).read_bytes()
        report = json.loads(raw)
        expected_checks = spec.get("check")
        if expected_checks:
            for field, expected in expected_checks.items():
                if report.get(field) != expected:
                    raise ValueError(f"{spec['id']} did not pass its fixture checks")
        report_digest = digest(raw)
        config_digest = digest(json_bytes(spec))
        revision = source_revisions[spec.get("source", "main")]
        metrics = []
        for key, label, unit, path in spec["metrics"]:
            value = read_metric(report, path)
            display = f"{value:.6g} {unit}".strip()
            metrics.append({
                "metric_id": key, "label": label, "unit": unit, "median": value,
                "finite_count": 1, "display_value": display, "raw_display_value": display,
            })
        rows.append({
            "submission_id": spec["id"], "provider_id": spec["id"],
            "result_id": f"pro-fixture:{spec['id']}:{revision[:12]}:{report_digest[-12:]}:{config_digest[-12:]}",
            "display_name": spec["name"], "category_id": "pro-reference", "task": "Audio Pro fixture",
            "suite_id": SUITE, "dataset_id": spec["dataset"], "dataset_label": spec["label"],
            "result_status": "Submitter-run · " + spec["scope"], "runner_mode": "submitter-owned",
            "source": {"visibility": "private", "revision": revision,
                       "repository_identity_sha256": source_identity},
            "metrics": metrics,
            "evidence": {"configuration_id": config_digest, "harness_digest": harness_digest,
                         "source_report_digest": report_digest},
        })
    index = {
        "schema_id": "audio-bench/site-results/0.1",
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "results": rows,
    }
    validate_index(index)
    return index


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True, help="private directory of approved fixture reports")
    parser.add_argument("--revision", required=True, help="exact Pro revision used for the model-free build")
    parser.add_argument("--tiny16-revision", required=True, help="exact Pro revision used for the Tiny16 capture run")
    parser.add_argument("--source-identity", required=True, help="SHA-256 private repository identity")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    index = project(args.reports, {"main": args.revision, "tiny16": args.tiny16_revision}, args.source_identity)
    args.output.write_text(json.dumps(index, indent=2, allow_nan=False) + "\n")
    print(f"projected {len(index['results'])} Audio Pro fixture rows")


if __name__ == "__main__":
    main()
