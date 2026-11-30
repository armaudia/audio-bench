# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Tests for the generated audio-sdk coverage ledger."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKSPACE = ROOT.parents[2]
SCRIPT = ROOT / "scripts" / "build_coverage_ledger.py"
LEDGER_JSON = ROOT / "coverage" / "ledger.json"
LEDGER_MD = ROOT / "coverage" / "LEDGER.md"


def load_generator():
    spec = importlib.util.spec_from_file_location("build_coverage_ledger", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def generator():
    return load_generator()


@pytest.fixture(scope="module")
def ledger(generator):
    return generator.build_ledger(
        WORKSPACE / "worktrees/audio-sdk/audited-cdd1437",
        WORKSPACE / "plan/INVENTORY.json",
        WORKSPACE / "plan/swarm/TASKS.json",
        ROOT / "EVIDENCE_SPEC.md",
        ROOT / "deps/sdk-source.json",
    )


def test_checked_in_ledger_exists_and_matches_generator(generator, ledger):
    assert LEDGER_JSON.is_file()
    assert LEDGER_MD.is_file()
    assert LEDGER_JSON.read_bytes() == generator.json_bytes(ledger)
    assert LEDGER_MD.read_text(encoding="utf-8") == generator.render_markdown(ledger)


def test_generator_is_deterministic(generator):
    kwargs = {
        "sdk_root": WORKSPACE / "worktrees/audio-sdk/audited-cdd1437",
        "inventory_path": WORKSPACE / "plan/INVENTORY.json",
        "tasks_path": WORKSPACE / "plan/swarm/TASKS.json",
        "evidence_spec_path": ROOT / "EVIDENCE_SPEC.md",
        "bench_pin_path": ROOT / "deps/sdk-source.json",
    }
    first = generator.build_ledger(**kwargs)
    second = generator.build_ledger(**kwargs)
    assert generator.json_bytes(first) == generator.json_bytes(second)
    assert generator.render_markdown(first) == generator.render_markdown(second)


def test_cli_can_regenerate_into_scratch_directory(tmp_path):
    json_out = tmp_path / "coverage" / "ledger.json"
    md_out = tmp_path / "coverage" / "LEDGER.md"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--json-out", str(json_out), "--md-out", str(md_out)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json_out.read_bytes() == LEDGER_JSON.read_bytes()
    assert md_out.read_bytes() == LEDGER_MD.read_bytes()


def test_audited_counts_and_deltas(ledger):
    observed = ledger["counts"]["observed"]
    assert observed["sdk_head"] == "cdd14373dbbd56072094f7b193345b667eff332a"
    assert observed["sdk_dirty_tracked_files"] == 0
    assert observed["built_in_providers"] == 2
    assert observed["pipeline_records"] == 7
    assert observed["task_evidence_dirs"] == 463
    assert observed["task_evidence_dirs_with_native_source"] == 35
    assert observed["task_evidence_readme_files"] == 479
    assert observed["public_examples"] == 3
    assert observed["deltas"] == {
        "built_in_providers": 0,
        "pipeline_records": 0,
        "task_evidence_dirs": 0,
        "task_evidence_dirs_with_native_source": 0,
    }
    assert observed["coordinator_baseline_deltas"] == {
        "task_evidence_readme_files": 15,
        "task_evidence_dirs": 388,
        "task_evidence_dirs_with_native_source": 0,
    }


def test_every_tracked_sdk_file_is_mapped_once(ledger):
    accounting = ledger["tracked_file_accounting"]
    assert accounting["complete"] is True
    assert accounting["total_tracked_files"] == ledger["counts"]["observed"]["sdk_tracked_files"]
    assert accounting["mapped_tracked_files"] == accounting["total_tracked_files"]
    assert accounting["unmapped_tracked_files"] == []
    assert accounting["duplicate_owner_paths"] == []
    owners: dict[str, int] = {}
    for row in ledger["components"]:
        for path in row["tracked_files"]:
            owners[path] = owners.get(path, 0) + 1
    assert all(count == 1 for count in owners.values())


def test_all_component_classes_are_enumerated(ledger):
    kinds = ledger["counts"]["rows"]["by_row_kind"]
    states = ledger["counts"]["rows"]["by_admission_state"]
    assert kinds["shipped_provider"] == 2
    assert kinds["public_example"] == 3
    assert kinds["pipeline_recipe"] == 7
    assert kinds["runtime_adapter"] >= 60
    assert kinds["vendor_candidate"] >= 20
    assert states["executable native reference"] == 4
    assert states["executable Python reference"] > 300
    assert states["deferred candidate"] > 0
    assert states["host fixture"] >= 7
    assert states["evidence tool"] > 0

    component_ids = {row["component_id"] for row in ledger["components"]}
    sdk_te = WORKSPACE / "worktrees/audio-sdk/audited-cdd1437/docs/task-evidence"
    expected_dirs = {path.name for path in sdk_te.iterdir() if path.is_dir()}
    assert expected_dirs <= component_ids
    assert set(ledger["native_source_dirs"]) <= component_ids
    assert set(ledger["pipeline_dirs"]) <= component_ids


def test_plan_inventory_is_joined_or_explicitly_plan_only(ledger):
    plan = ledger["counts"]["plan_inventory"]
    assert plan["components"] == 437
    assert plan["joined_to_sdk_task_evidence"] == 410
    assert plan["plan_only_or_unjoined"] == 27
    plan_only = [row for row in ledger["components"] if row["row_kind"] == "plan_only"]
    assert len(plan_only) == 27
    for row in plan_only:
        assert row["admission_state"] == "deferred candidate"
        assert row["benchmark_run"]["status"] == "not_run"


def test_rows_never_claim_unexecuted_runs(ledger):
    assert ledger["no_sealed_bench_runs_claimed"] is True
    assert ledger["components"]
    for row in ledger["components"]:
        run = row["benchmark_run"]
        assert run["status"] == "not_run"
        assert run["completed_run_ids"] == []
        assert run["expected_case_metric_count"] is None
        assert run["delivered_case_metric_count"] is None
        assert run["independent_review_status"] == "none"
        assert row["candidate_assessment"]["bench_reproduced"] is False
        assert row["board_review"]["board_status_is_observation_only"] is True
        assert "fixture_report_is_benchmark_run" not in row or \
            row["actual_behavior"]["fixture_report_is_benchmark_run"] is False


def test_required_row_fields_and_gaps_are_present(ledger):
    required = {
        "component_id", "row_kind", "implementation_identity", "admission_state",
        "evidence_path", "entry_point", "runtime", "configuration", "supported_inputs",
        "supported_outputs", "clocks", "state_and_drain", "source_asset_hashes",
        "observed_behavior", "allowed_claim", "gaps", "gap_total", "reopen_condition",
        "benchmark_profile_ids", "control_ids", "benchmark_run", "board_review",
    }
    for row in ledger["components"]:
        assert required <= set(row), (row["component_id"], required - set(row))
        assert row["admission_state"] in {
            "shipped provider", "executable native reference",
            "executable Python reference", "synthetic surrogate", "host fixture",
            "evidence tool", "deferred candidate", "not_applicable",
        }
        assert row["reopen_condition_source"] in {
            "none", "sdk_evidence", "plan_acceptance_only", "ledger_policy",
        }
        assert row["gap_total"] >= 1, row["component_id"]
        assert row["gaps"], row["component_id"]
        assert row["reopen_condition"], row["component_id"]
        assert row["reopen_condition_source"] in {
            "sdk_evidence", "plan_acceptance_only", "ledger_policy",
        }
        for gap in row["gaps"]:
            assert gap["owner"], row["component_id"]
            assert gap["detail"], row["component_id"]
            assert gap["reopen_condition"], (row["component_id"], gap["kind"])
            assert gap["kind"] in {
                "artifact", "permission", "adapter", "data", "test", "evidence",
                "reopen_condition",
            }

    gap_kinds = {gap["kind"] for row in ledger["components"] for gap in row["gaps"]}
    assert {"artifact", "permission", "adapter", "data", "test"} <= gap_kinds


def test_shipped_provider_claims_are_bounded(ledger):
    providers = [row for row in ledger["components"]
                 if row["row_kind"] == "shipped_provider"]
    assert [row["component_id"] for row in providers] == [
        "sdk-provider-dsp.highpass80.v0", "sdk-provider-speex.ns.v0",
    ]
    for row in providers:
        assert row["admission_state"] == "shipped provider"
        assert row["qualification_status"] == "not qualified for workload claims"
        assert "no workload quality, timing or release qualification" in row["allowed_claim"]
        assert not any(gap["id"] == "sdk-pin-stale" for gap in row["gaps"])
        assert row["benchmark_run"]["status"] == "not_run"


def test_markdown_renders_key_sections_and_rows(ledger):
    markdown = LEDGER_MD.read_text(encoding="utf-8")
    for heading in (
        "# audio-sdk coverage ledger (generated)",
        "## Audit baseline and deltas",
        "### Shipped providers",
        "### Public examples",
        "### Pipeline records",
        "### Runtime adapters and provider candidates",
        "### Vendor candidates",
        "## All rows",
        "## Reopen conditions (exact, where recorded)",
    ):
        assert heading in markdown
    assert "sdk-provider-speex.ns.v0" in markdown
    assert "pipe-receive" in markdown
    assert "not_run" in markdown
    if ledger["inputs"]["bench_sdk_pin"]["stale"]:
        assert "Stale audio-bench SDK source pin requires provenance follow-up" in markdown
    else:
        assert "Audio-bench SDK source pin matches the audited SDK HEAD." in markdown
        assert "Stale audio-bench SDK source pin requires provenance follow-up" not in markdown
