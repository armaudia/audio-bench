#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Build a machine-readable coverage ledger for the audited audio-sdk tree.

The SDK tree is the authority for executability.  This generator only reads it;
it never builds, executes, downloads or promotes a candidate.  A report in the
SDK tree is evidence that a fixture was generated, not an audio-bench sealed run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = "audio-bench/coverage-ledger/0.1"
TE_PREFIX = "docs/task-evidence/"
NATIVE_EXTENSIONS = frozenset(
    {".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".hh", ".m", ".mm",
     ".cu", ".cuh", ".rs", ".go", ".java", ".swift"}
)
KEY_EVIDENCE_NAMES = frozenset(
    {"README.md", "README", "NATIVE.md", "contract.json", "report.json",
     "native_report.json", "SOURCES.sha256", "adapter.json", "provider.json",
     "descriptor.json", "config.json", "conformance-report.json",
     "runtime-measurements.json"}
)
PIPELINE_DIRS = frozenset(
    {"pipe-control", "pipe-capture", "pipe-duplex", "pipe-receive",
     "pipe-playout", "pipe-offline", "pipe-voice"}
)
EXPECTED_COUNTS = {
    "built_in_providers": 2,
    "pipeline_records": 7,
    "task_evidence_dirs": 463,
    "task_evidence_dirs_with_native_source": 35,
}
COORDINATOR_BASELINE = {
    "sdk_head": "cdd14373dbbd56072094f7b193345b667eff332a",
    "task_evidence_readme_files": 464,
    "task_evidence_dirs": 75,
    "task_evidence_dirs_with_native_source": 35,
}
SCALAR_KEYS = (
    "claim", "status", "decision", "promotion", "direction",
    "production_exposure", "value", "name", "label", "id",
)
PROFILE_KEYS = ("profile", "verification_profile", "acceptance_profile",
                "rate_profile", "enhancement_profile", "analysis_profile")
TASK_KEYS = ("task", "task_id")
COMPONENT_KEYS = ("component", "component_id", "title", "name")
ENTRY_KEYS = ("entrypoint", "entry_point")
INPUT_KEYS = ("input_kind", "supported_inputs", "inputs", "input", "input_format",
              "input_formats", "input_frame_shape")
OUTPUT_KEYS = ("output_kind", "output_kinds", "supported_outputs", "outputs",
               "output", "output_format", "output_formats", "output_frame_shape")
FORMAT_KEYS = ("format", "geometry", "public_v0_geometry", "supported_formats",
               "sample_format")
CONFIG_KEYS = ("configuration", "config", "descriptor_settings", "settings",
               "effective_config")
CLOCK_KEYS = ("clocks", "clock", "timing", "rate_profile", "alignment", "delay")
STATE_KEYS = ("state_and_drain", "state", "boundary", "invariants", "lifecycle",
              "drain", "reset", "edge_exclusions")
CONTROL_KEYS = ("controls", "adverse", "adverse_controls", "required_results",
                "gates", "release_gates")
GAP_KEYS = ("exact_blockers", "missing_evidence", "blockers", "remaining_gates",
            "gates", "release_gates", "asset_requirements",
            "missing_historical_artifacts")
REOPEN_KEYS = ("reopen_condition", "reopen_conditions", "reopen")
HASH_KEY_RE = re.compile(r"(sha256|digest|hash)$", re.I)
SHA_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$", re.I)
VENDOR_HINTS = (
    "krisp", "ai-coustics", "desert-ant", "hecttor", "loudness-ai",
    "nvidia-background", "rapidly-speech", "revoize", "picovoice",
    "pulsevad", "livekit", "hume-octave", "sanas", "bungee-pro",
    "dirac-legacy", "ircam-supervp", "samplesumo", "zplane", "zynaptiq",
    "espressif-howl", "matlab-ltfat", "commercial",
)
TOOL_HINTS = (
    "si-sdr", "stoi", "erle", "aecmos", "mushra", "ab-blind", "quality-",
    "srmr", "impairment", "bench-subprocess", "sanitizer", "libfuzzer",
    "nightly-release", "score", "scorer", "evaluation", "evaluate",
    "analy", "verify", "qualification", "probe", "check",
)
SURROGATE_HINTS = ("surrogate", "proposal", "synthetic", "fixture")


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False,
                       allow_nan=False) + "\n").encode("utf-8")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def payload_sha256(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None


def git_tracked(root: Path) -> tuple[str, list[str], str]:
    """Return (HEAD, sorted tracked paths, porcelain status)."""
    try:
        head = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True,
            stderr=subprocess.DEVNULL).strip()
        raw = subprocess.check_output(
            ["git", "-C", str(root), "ls-files", "-z"], stderr=subprocess.DEVNULL)
        status = subprocess.check_output(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            text=True, stderr=subprocess.DEVNULL).strip()
        paths = sorted(p.decode("utf-8") for p in raw.split(b"\0") if p)
        return head, paths, status
    except (OSError, subprocess.CalledProcessError):
        paths = sorted(
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and ".git" not in path.parts
        )
        return "unavailable", paths, "unavailable"


def walk_values(value: Any) -> Iterable[Any]:
    """Depth-first traversal of dict values and list items."""
    yield value
    if isinstance(value, dict):
        for item in value.values():
            yield from walk_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk_values(item)


def scalar_from(value: Any, preferred: tuple[str, ...] = SCALAR_KEYS) -> Any:
    if isinstance(value, dict):
        for key in preferred:
            if key in value and value[key] not in (None, "", [], {}):
                return scalar_from(value[key], preferred)
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [scalar_from(item, preferred) for item in value if item not in (None, "", {}, [])]
    return None


def first_key(objs: Iterable[Any], keys: Iterable[str],
              preferred: tuple[str, ...] = SCALAR_KEYS) -> Any:
    for key in keys:
        for obj in objs:
            if not isinstance(obj, dict) or key not in obj:
                continue
            value = obj[key]
            if isinstance(value, dict):
                value = scalar_from(value, preferred)
            if value not in (None, "", [], {}):
                return value
    return None


def all_key_values(objs: Iterable[Any], keys: Iterable[str]) -> list[Any]:
    found: list[Any] = []
    seen: set[int] = set()
    for key in keys:
        for obj in objs:
            for value in walk_values(obj):
                if not isinstance(value, dict) or key not in value:
                    continue
                item = value[key]
                if isinstance(item, dict):
                    item = scalar_from(item)
                if item in (None, "", [], {}):
                    continue
                marker = id(item) if isinstance(item, (dict, list)) else ("s", str(item))
                if marker in seen:
                    continue
                seen.add(marker)
                found.append(item)
    return found


def text(value: Any, limit: int = 2000) -> str | None:
    if value is None or value == "" or value == [] or value == {}:
        return None
    if isinstance(value, str):
        result = value.strip()
    elif isinstance(value, (list, tuple)):
        result = "; ".join(text(item, limit // max(1, len(value)))
                           or json.dumps(item, sort_keys=True, ensure_ascii=False)
                           for item in value)
    elif isinstance(value, dict):
        result = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    else:
        result = str(value)
    result = " ".join(result.split())
    return result[:limit] + (" ...[truncated]" if len(result) > limit else "")


def trim(value: Any, depth: int = 0, limit: int = 2000) -> Any:
    if depth > 6:
        return "[depth-limit]"
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + " ...[truncated]"
    if isinstance(value, list):
        return [trim(item, depth + 1, limit) for item in value[:50]] + (
            [f"...[{len(value) - 50} more]"] if len(value) > 50 else [])
    if isinstance(value, dict):
        return {str(key): trim(item, depth + 1, limit)
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))[:50]}
    return value


def readme_line(directory: Path, terms: Iterable[str], strict: bool = False) -> str | None:
    for name in ("README.md", "README", "NATIVE.md"):
        path = directory / name
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            stripped = line.strip()
            lowered = stripped.lower()
            if strict and not re.match(r"^(inputs?|outputs?|input output|supported)\s*[:\-]", lowered):
                continue
            if any(term in lowered for term in terms) and len(stripped) > 8:
                if strict and re.search(r"\b(about|use|see|nothing)\b", lowered):
                    continue
                return " ".join(stripped.split())[:500]
    return None


def declared_hashes(objs: Iterable[Any], limit: int = 60) -> list[str]:
    values: list[str] = []
    for obj in objs:
        for node in walk_values(obj):
            if not isinstance(node, dict):
                continue
            for key, value in node.items():
                if HASH_KEY_RE.search(str(key)) and isinstance(value, str) and SHA_RE.match(value):
                    digest = value if value.startswith("sha256:") else "sha256:" + value.lower()
                    if digest not in values:
                        values.append(digest)
                    if len(values) >= limit:
                        return values
    return values


def parse_sources_file(path: Path, limit: int = 80) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    rows: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"^([0-9a-fA-F]{64})\s+(\S+)\s*$", line.strip())
        if not match:
            continue
        rows.append({"sha256": "sha256:" + match.group(1).lower(),
                     "declared_path": match.group(2)})
        if len(rows) >= limit:
            break
    return rows


def normalize_profile(value: Any, inventory: dict[str, Any] | None,
                      directory: str) -> str:
    raw = text(value, 120)
    if raw:
        name_match = re.search(r"\b(dsp|enhancement|analysis|rate|room|restoration|"
                               r"spatial|voice|evidence|tool|pipeline|external)\b",
                               raw, re.I)
        if name_match:
            return name_match.group(1).lower()
    if inventory and inventory.get("verification_profile"):
        return str(inventory["verification_profile"]).lower()
    if directory.startswith("pipe-"):
        return "pipeline"
    return "unassigned"


def admission_state(directory: str, objs: list[Any], files: list[str],
                    inventory: dict[str, Any] | None) -> str:
    lower = directory.lower()
    mode = text(first_key(objs, ("mode",)), 80) or ""
    disposition = str((inventory or {}).get("disposition") or "")
    if directory in PIPELINE_DIRS or mode.lower() == "pipeline":
        return "host fixture"
    if disposition == "external-adapter" or mode.lower() == "external-adapter" or any(
            hint in lower for hint in VENDOR_HINTS):
        return "deferred candidate"
    native = [name for name in files if Path(name).suffix.lower() in NATIVE_EXTENSIONS]
    native_cli = [name for name in native if re.search(
        r"(cli|harness|main|smoke|native|_reference)\.(c|cc|cpp|cxx)$", name, re.I)]
    if native_cli and ("native_report.json" in files or "NATIVE.md" in files
                       or directory in {"speexdsp-mdf-reference", "bungee-basic",
                                        "sdk-high-pass-80-hz", "speex-resampler",
                                        "speex-agc-and-activity-output",
                                        "speex-mdf-residual-postfilter",
                                        "apple-and-browser-runtime-qualification"}):
        return "executable native reference"
    if any(hint in lower for hint in TOOL_HINTS) or disposition in {"sdk-tool", "pro-tool"}:
        return "evidence tool"
    if "fixture" in lower or "harness" in lower:
        return "host fixture"
    has_reference = any(name in files for name in
                        ("reference.py", "fixture.py", "run.py", "verify.py"))
    has_report = any(name in files for name in ("report.json", "native_report.json"))
    if has_reference and has_report:
        # These references execute on synthetic PCM only.  No shipped model,
        # vendor runtime or rights-cleared corpus is present in the audited tree.
        return "executable Python reference"
    if has_reference or has_report:
        return "synthetic surrogate"
    return "deferred candidate"


def allowed_claim(state: str, qualification: str | None) -> str:
    prefix = "not_qualified; " if qualification and "qualified" in qualification else ""
    claims = {
        "shipped provider": ("Shipped audio-sdk v0 provider and installed conformance "
                             "control only; no workload quality, timing or release qualification."),
        "executable native reference": ("Standalone synthetic native reference/CLI only; "
                                        "no SDK provider registration, real model or vendor claim."),
        "executable Python reference": ("Executable Python/synthetic fixture reference only; "
                                        "no model execution, real corpus, quality or release claim."),
        "synthetic surrogate": ("Synthetic surrogate/control only; no candidate qualification."),
        "host fixture": ("Host recipe fixture and admission checks only; chain remains deferred."),
        "evidence tool": ("Evidence/tooling prototype only; no candidate performance claim."),
        "deferred candidate": ("Readiness/DEFER record only; no implementation, quality, timing "
                               "or release claim."),
        "not_applicable": "Repository/schema/tool artifact; not a benchmark candidate.",
    }
    return prefix + claims.get(state, claims["deferred candidate"])


def gap_kind(detail: str) -> str:
    lowered = detail.lower()
    if any(term in lowered for term in ("license", "rights", "entitlement", "permission",
                                        "consent", "approval")):
        return "permission"
    if any(term in lowered for term in ("corpus", "cohort", "dataset", "data ", "labels",
                                        "annotations")):
        return "data"
    if any(term in lowered for term in ("adapter", "runtime", "provider", "descriptor",
                                        "registration", "binding")):
        return "adapter"
    if any(term in lowered for term in ("checkpoint", "wheel", "binary", "dylib", "model",
                                        "artifact", "asset", "checksum", "sha-256", "sha256")):
        return "artifact"
    if any(term in lowered for term in ("test", "parity", "review", "evidence", "run",
                                        "measurement", "score")):
        return "test"
    return "evidence"


def blocker_detail(value: Any) -> tuple[str | None, str, str | None]:
    if isinstance(value, str):
        return None, text(value, 1200), None
    if not isinstance(value, dict):
        return None, text(value, 1200), None
    identifier = text(first_key([value], ("id", "gate_id", "artifact_id")), 120)
    detail = text(first_key([value], (
        "requirement", "statement", "blocker", "reason", "condition", "name",
        "description", "state", "missing", "blocked_reason", "note", "details",
        "short", "summary",
    )), 1200) or json.dumps(trim(value, limit=400), sort_keys=True, ensure_ascii=False)
    reopen = text(first_key([value], REOPEN_KEYS + ("required_action",)), 1200)
    return identifier, detail or "unspecified blocker", reopen


def collect_gaps(objs: list[Any], task: dict[str, Any] | None,
                 fallback_owner: str) -> tuple[list[dict[str, Any]], int]:
    owner = (task or {}).get("owner") or fallback_owner
    gaps: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    total = 0
    for key in GAP_KEYS:
        for value in all_key_values(objs, (key,)):
            if isinstance(value, dict):
                status = text(first_key([value], ("status",)), 40)
                if status and status.lower() in {"passed", "met", "qualified", "waived",
                                                 "satisfied", "closed", "done"}:
                    continue
                entries: list[Any] = [value]
            elif isinstance(value, list):
                entries = value
            else:
                entries = [value]
            for entry in entries:
                identifier, detail, reopen = blocker_detail(entry)
                kind = gap_kind(detail)
                marker = (kind, detail)
                if marker in seen:
                    continue
                seen.add(marker)
                total += 1
                if len(gaps) < 40:
                    gaps.append({
                        "kind": kind,
                        "id": identifier,
                        "detail": detail,
                        "owner": owner,
                        "reopen_condition": reopen,
                    })
    return gaps, total


def reopen_condition(objs: list[Any], task: dict[str, Any] | None) -> str | None:
    value = first_key(objs, REOPEN_KEYS, preferred=("condition", "requirement", "reopen"))
    result = text(value, 4000)
    if result:
        return result
    if task and task.get("acceptance"):
        return "plan acceptance only (not an SDK admission condition): " + text(
            task["acceptance"], 3000)
    return None


def reopen_source(objs: list[Any], task: dict[str, Any] | None) -> str:
    value = first_key(objs, REOPEN_KEYS, preferred=("condition", "requirement", "reopen"))
    if text(value, 4000):
        return "sdk_evidence"
    if task and task.get("acceptance"):
        return "plan_acceptance_only"
    return "none"


def board_review(tasks: dict[str, dict[str, Any]], task_id: str | None) -> dict[str, Any]:
    row = tasks.get(task_id or "")
    if not row:
        return {
            "status": "unknown",
            "task_id": task_id or None,
            "board_status_is_observation_only": True,
            "note": "No matching plan task; no independent review is claimed.",
        }
    review = row.get("review") or {}
    return {
        "status": text(review.get("decision"), 80) or "unknown",
        "task_id": row.get("id"),
        "reviewer": review.get("reviewer") or row.get("owner"),
        "board_status_is_observation_only": True,
        "note": "Board approval does not establish SDK admission or a benchmark run.",
    }


def not_run() -> dict[str, Any]:
    return {
        "status": "not_run",
        "completed_run_ids": [],
        "expected_case_metric_count": None,
        "delivered_case_metric_count": None,
        "independent_review_status": "none",
        "note": ("SDK fixture reports are not audio-bench sealed runs. No run ID, case count "
                 "or independent review is claimed here."),
    }


def row_base(component_id: str, row_kind: str, state: str, evidence_path: str) -> dict[str, Any]:
    return {
        "component_id": component_id,
        "row_kind": row_kind,
        "implementation_identity": None,
        "admission_state": state,
        "evidence_path": evidence_path,
        "entry_point": None,
        "runtime": None,
        "configuration": None,
        "supported_inputs": None,
        "supported_outputs": None,
        "clocks": None,
        "state_and_drain": None,
        "source_asset_hashes": [],
        "observed_behavior": None,
        "benchmark_profile_ids": [],
        "control_ids": [],
        "allowed_claim": allowed_claim(state, None),
        "gaps": [],
        "gap_total": 0,
        "reopen_condition": None,
        "reopen_condition_source": "none",
        "candidate_assessment": {
            "sdk_fixture_reproducible": False,
            "bench_reproduced": False,
            "integration_failure_demonstrated": False,
            "deferral_assigned_profile": "unassigned",
            "defer_before": None,
        },
        "benchmark_run": not_run(),
        "board_review": {
            "status": "unknown",
            "board_status_is_observation_only": True,
            "note": "No independent review is claimed for this row.",
        },
        "plan_inventory_links": [],
        "tracked_files": [],
    }


def artifact_hashes(root: Path, files: list[str], objs: list[Any],
                    all_hashes: bool = False) -> tuple[list[dict[str, Any]], str, list[dict[str, str]]]:
    entries: list[dict[str, Any]] = []
    for relative in files:
        path = root / relative
        if not path.is_file():
            continue
        basename = path.name
        if not all_hashes and basename not in KEY_EVIDENCE_NAMES and \
                Path(relative).suffix.lower() not in NATIVE_EXTENSIONS and \
                basename not in {"run.py", "reference.py", "verify.py", "fixture.py",
                                 "run_native.py", "test_reference.py", "test_fixture.py",
                                 "test_native.py", "harness.c", "main.c"}:
            continue
        entries.append({"path": relative, "sha256": file_sha256(path),
                        "bytes": path.stat().st_size})
    digest = hashlib.sha256()
    for relative in files:
        path = root / relative
        if path.is_file():
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    sources = parse_sources_file(root / next(
        (name for name in files if name.endswith("SOURCES.sha256")), "")) \
        if any(name.endswith("SOURCES.sha256") for name in files) else []
    declared = [{"sha256": value, "source": "declared in JSON evidence"}
                for value in declared_hashes(objs)]
    return entries, "sha256:" + digest.hexdigest(), sources + declared


def control_ids(objs: list[Any]) -> tuple[list[str], int]:
    ids: list[str] = []
    total = 0
    for key in CONTROL_KEYS:
        for value in all_key_values(objs, (key,)):
            entries = value if isinstance(value, list) else [value]
            for entry in entries:
                identifier = None
                if isinstance(entry, dict):
                    identifier = first_key([entry], ("id", "gate_id", "case", "name"))
                elif isinstance(entry, str):
                    identifier = entry
                if not identifier:
                    continue
                total += 1
                label = text(identifier, 120)
                if label and label not in ids and len(ids) < 60:
                    ids.append(label)
    return sorted(ids), total


def evidence_directory_row(root: Path, directory: str, relative_files: list[str],
                           inventory: dict[str, Any] | None,
                           tasks: dict[str, dict[str, Any]],
                           fallback_owner: str) -> dict[str, Any]:
    here = root / TE_PREFIX / directory
    objs: list[Any] = []
    for name in ("contract.json", "report.json", "adapter.json", "provider.json",
                 "native_report.json"):
        value = load_json(here / name)
        if isinstance(value, (dict, list)):
            objs.append(value)

    task_id = text(first_key(objs, TASK_KEYS, preferred=("id",)), 120) or (
        "SDK-" + directory.upper().replace("-", "-"))
    task = tasks.get(task_id)
    here_prefix = Path(TE_PREFIX) / directory
    local_names = [Path(f).name for f in relative_files
                   if Path(f).parent == here_prefix]
    state = admission_state(directory, objs, local_names, inventory)
    identity = text(first_key(objs, COMPONENT_KEYS + ("implementation_id", "provider_id",
                                                      "adapter_id"), preferred=("name", "id")), 300)
    identity = identity or directory
    if inventory:
        identity = f"{identity} [inventory:{inventory.get('id')}]"
    profile = normalize_profile(first_key(objs, PROFILE_KEYS), inventory, directory)
    qualification = text(first_key(objs, ("qualification_status",)), 100)
    decision = text(first_key(objs, ("decision",)), 100)
    gaps, gap_total = collect_gaps(objs, task, fallback_owner)
    reopen = reopen_condition(objs, task)
    reopen_from = reopen_source(objs, task)

    entry = text(first_key(objs, ENTRY_KEYS), 600)
    if not entry:
        reproduction = first_key(objs, ("reproduction",))
        if isinstance(reproduction, dict):
            entry = text(reproduction.get("verify") or reproduction.get("report")
                         or reproduction.get("tests"), 600)
    if not entry:
        for candidate in ("run_native.py", "run.py", "reference.py", "fixture.py",
                          "verify.py", "main.c", "harness.c", "smoke.c", "cli.c"):
            if (here / candidate).is_file():
                entry = f"python3 docs/task-evidence/{directory}/{candidate}" if \
                    candidate.endswith(".py") else \
                    f"native build/run: docs/task-evidence/{directory}/{candidate}"
                break
    if not entry:
        native_entry = sorted(name for name in local_names
                              if Path(name).suffix.lower() in NATIVE_EXTENSIONS)
        if native_entry:
            entry = "native build/run: docs/task-evidence/" + directory + "/" + native_entry[0]
    if not entry:
        entry = "none (readiness record; no executable entry point in audited tree)"

    basenames = [Path(f).name for f in relative_files]
    if (here / "bungee_native.cpp").is_file():
        runtime = "native C++ standalone tool + Python stdlib driver"
    elif any(name in basenames for name in ("*.c", "*.cpp")) or any(
            Path(name).suffix.lower() in NATIVE_EXTENSIONS for name in basenames):
        runtime = "task-local C/C++ provider fixture (not registered by default)"
    elif (here / "fixture.py").is_file():
        runtime = "Python stdlib fixture; installed SDK binding where declared"
    elif (here / "reference.py").is_file():
        runtime = "Python stdlib reference on synthetic PCM; no vendor runtime"
    elif state == "deferred candidate":
        runtime = "vendor/target runtime absent from audited tree"
    else:
        runtime = "not declared"

    claims, observed = control_ids(objs)
    hashes, tree_digest, source_pins = artifact_hashes(root, relative_files, objs)
    profile_ids = [profile] if profile != "unassigned" else []
    row = row_base(directory, "task_evidence", state, TE_PREFIX + directory + "/")
    row.update({
        "implementation_identity": identity,
        "admission_state": state,
        "task_id": task_id,
        "sdk_status": text(first_key(objs, ("status",)), 200),
        "sdk_decision": decision,
        "qualification_status": qualification,
        "actual_behavior": {
            "observed": text(first_key(objs, ("actual_behavior", "behavior", "note",
                                              "disposition")), 1200) or readme_line(
                here, ("status", "behavior", "implements")),
            "scope": trim(first_key(objs, ("scope", "exact_scope")), limit=1200),
            "non_claims": trim(first_key(objs, ("non_claims", "negative_claims")), limit=1200),
            "model_executed": text(first_key(objs, ("model_executed",)), 60),
            "real_runtime_used": text(first_key(objs, ("real_runtime_used",)), 60),
            "fixture_report_generated": "report.json" in basenames or "native_report.json" in basenames,
            "fixture_report_is_benchmark_run": False,
        },
        "entry_point": entry,
        "runtime": runtime,
        "configuration": trim(first_key(objs, CONFIG_KEYS), limit=1600),
        "supported_inputs": trim(first_key(objs, INPUT_KEYS), limit=1200) or readme_line(
            here, ("input", "accepts", "frame"), strict=True),
        "supported_outputs": trim(first_key(objs, OUTPUT_KEYS), limit=1200) or readme_line(
            here, ("output", "emits", "frame"), strict=True),
        "clocks": trim(first_key(objs, CLOCK_KEYS), limit=1200),
        "state_and_drain": trim(first_key(objs, STATE_KEYS), limit=1200),
        "source_asset_hashes": hashes,
        "evidence_tree_sha256": tree_digest,
        "declared_source_pins": source_pins,
        "benchmark_profile_ids": profile_ids,
        "control_ids": claims,
        "control_id_total": observed,
        "allowed_claim": allowed_claim(state, qualification or decision),
        "gaps": gaps,
        "gap_total": gap_total,
        "reopen_condition": reopen,
        "reopen_condition_source": reopen_from,
        "candidate_assessment": {
            "sdk_fixture_reproducible": bool(first_key(objs, ("reproduction",))
                                              and "run.py" in basenames),
            "bench_reproduced": False,
            "integration_failure_demonstrated": bool(gap_total and "DEFER" in (decision or "").upper()),
            "deferral_assigned_profile": profile,
            "defer_before": text(first_key(objs, ("defer_before",)), 160),
            "surrogate_only": not bool(text(first_key(objs, ("real_runtime_used",)), 20)),
        },
        "board_review": board_review(tasks, task_id),
        "plan_inventory_links": ([{
            "component_id": inventory["id"],
            "disposition": inventory.get("disposition"),
            "evidence_status": inventory.get("evidence_status"),
            "plan_task": inventory.get("task"),
        }] if inventory else []),
        "tracked_files": relative_files,
    })
    owner = (task or {}).get("owner") or fallback_owner
    if not row["gaps"]:
        detail_parts = [row["sdk_status"], row["sdk_decision"],
                        row["qualification_status"]]
        detail = "; ".join(part for part in detail_parts if part) or (
            "No admission status, decision or qualification is recorded in the audited evidence.")
        row["gaps"].append({
            "kind": gap_kind(detail),
            "id": None,
            "detail": text(detail, 1200),
            "owner": owner,
            "reopen_condition": reopen,
        })
        row["gap_total"] += 1
    if (reopen_from != "sdk_evidence"
            and not any(gap["kind"] == "reopen_condition" for gap in row["gaps"])):
        detail = (
            "Exact SDK reopen condition is not recorded; only plan acceptance text is available."
            if reopen_from == "plan_acceptance_only" else
            "Exact SDK reopen condition is not recorded in the audited SDK evidence."
        )
        row["gaps"].append({
            "kind": "reopen_condition",
            "id": None,
            "detail": detail,
            "owner": owner,
            "reopen_condition": None,
        })
        row["gap_total"] += 1
    if "DEFER" in (decision or "").upper() and profile == "unassigned":
        row["gaps"].append({
            "kind": "evidence",
            "id": None,
            "detail": "No verification profile is assigned in the audited SDK evidence.",
            "owner": owner,
            "reopen_condition": "Assign and verify a profile before any adapter exposure.",
        })
        row["gap_total"] += 1
    if directory in PIPELINE_DIRS:
        row["row_kind"] = "pipeline_recipe"
        row["recipe_chain"] = readme_line(here, ("input →", "input ->", "recipe"))
    elif "adapter.json" in local_names or "provider.json" in local_names:
        row["row_kind"] = "runtime_adapter"
    if (inventory or {}).get("disposition") == "external-adapter" or any(
            hint in directory.lower() for hint in VENDOR_HINTS):
        row["row_kind"] = "vendor_candidate"
    return row


def provider_row(root: Path, provider_id: str, descriptor_rel: str,
                 config_rel: str, provider_dir: str, task_id: str,
                 tasks: dict[str, dict[str, Any]], sdk_pin: dict[str, Any]) -> dict[str, Any]:
    descriptor = load_json(root / descriptor_rel) or {}
    config = load_json(root / config_rel) or {}
    files = sorted(path.relative_to(root).as_posix() for path in
                   (root / provider_dir).rglob("*") if path.is_file())
    files += [descriptor_rel, config_rel,
              "schemas/providers/" + provider_id + ".json",
              "docs/task-evidence/" + ("speexdsp-ns-reference" if provider_id.startswith("speex")
                                       else "sdk-high-pass-80-hz") + "/README.md"]
    # Task-evidence README files stay owned by their task-evidence row.
    files = sorted(set(files) - {path for path in files if path.startswith(TE_PREFIX)})
    objs = [descriptor, config]
    hashes, tree_digest, _ = artifact_hashes(root, files, objs, all_hashes=True)
    row = row_base("sdk-provider-" + provider_id, "shipped_provider", "shipped provider",
                   descriptor_rel)
    gaps = [{
        "kind": "evidence",
        "id": "no-sealed-bench-run",
        "detail": "No audio-bench sealed run/attempt exists for this provider in this worktree.",
        "owner": "agent-bench",
        "reopen_condition": "Freeze request/cohort/config, execute a sealed attempt and attach an independent review.",
    }]
    if sdk_pin.get("stale"):
        gaps.append({
            "kind": "evidence",
            "id": "sdk-pin-stale",
            "detail": (f"audio-bench deps/sdk-source.json pins "
                       f"{sdk_pin.get('bench_pin_revision')} while "
                       f"the audited SDK tree is {sdk_pin.get('audited_head')}."),
            "owner": "agent-bench",
            "reopen_condition": sdk_pin.get("reopen_condition"),
        })
    row.update({
        "implementation_identity": (
            f"{descriptor.get('implementation_id')}@{descriptor.get('implementation_version')} "
            f"({provider_id})"
        ),
        "task_id": task_id,
        "sdk_status": "shipped in installed v0",
        "sdk_decision": "shipped",
        "qualification_status": "not qualified for workload claims",
        "entry_point": (f"audio_sdk_conformance --provider {provider_id}; "
                        "C session API modes 2 and 3"),
        "runtime": "installed C SDK; one provider per session; callback_safe="
                   + str(descriptor.get("callback_safe")),
        "configuration": trim(config.get("settings"), limit=1600),
        "supported_inputs": trim(descriptor.get("supported_formats"), limit=800),
        "supported_outputs": trim(descriptor.get("supported_formats"), limit=800),
        "clocks": {
            "native_hop_samples": descriptor.get("native_hop_samples"),
            "buffering_delay_samples": descriptor.get("buffering_delay_samples"),
            "execution_modes": descriptor.get("execution_modes"),
        },
        "state_and_drain": {
            "max_drain_calls": descriptor.get("max_drain_calls"),
            "edge_exclusions": descriptor.get("edge_exclusions"),
            "contract": "one session, one provider, explicit reset/drain/close",
        },
        "source_asset_hashes": hashes,
        "evidence_tree_sha256": tree_digest,
        "declared_source_pins": [
            {"sha256": descriptor.get("source_digest"), "source": "descriptor source_digest"},
            {"sha256": descriptor.get("configuration_schema_digest"),
             "source": "descriptor configuration_schema_digest"},
        ],
        "benchmark_profile_ids": ["audio-sdk/contract/0.1"],
        "control_ids": [f"installed conformance control: {provider_id}"],
        "actual_behavior": {
            "observed": readme_line(
                root / ("docs/task-evidence/" + ("speexdsp-ns-reference"
                        if provider_id.startswith("speex") else "sdk-high-pass-80-hz")),
                ("implemented behavior", "shipped", "verification")),
            "fixture_report_generated": True,
            "fixture_report_is_benchmark_run": False,
            "source_revision": descriptor.get("source_revision"),
            "implementation_version": descriptor.get("implementation_version"),
        },
        "allowed_claim": allowed_claim("shipped provider", None),
        "gaps": gaps,
        "gap_total": len(gaps),
        "reopen_condition": "No promotion condition is required for the shipped v0 path; workload claims require a sealed run and review.",
        "reopen_condition_source": "ledger_policy",
        "board_review": board_review(tasks, task_id),
        "plan_inventory_links": [],
        "tracked_files": files,
        "upstream": trim(descriptor.get("upstream"), limit=400),
    })
    return row


def simple_row(component_id: str, row_kind: str, state: str, evidence_path: str,
               root: Path, files: list[str], identity: str, entry_point: str,
               runtime: str, owner: str = "agent-sdk") -> dict[str, Any]:
    hashes, tree_digest, _ = artifact_hashes(root, files, [], all_hashes=True)
    row = row_base(component_id, row_kind, state, evidence_path)
    row.update({
        "implementation_identity": identity,
        "sdk_status": "tracked repository artifact",
        "entry_point": entry_point,
        "runtime": runtime,
        "observed_behavior": "Tracked source/schema/tool; no candidate claim attached.",
        "source_asset_hashes": hashes,
        "evidence_tree_sha256": tree_digest,
        "allowed_claim": allowed_claim(state, None),
        "candidate_assessment": {
            "sdk_fixture_reproducible": False,
            "bench_reproduced": False,
            "integration_failure_demonstrated": False,
            "deferral_assigned_profile": "unassigned",
        },
        "tracked_files": files,
    })
    if row_kind == "public_example":
        row["gaps"] = [{
            "kind": "evidence",
            "id": "no-sealed-bench-run",
            "detail": "Public API example; no sealed benchmark run or workload qualification.",
            "owner": owner,
            "reopen_condition": "Freeze a cohort and run the example through the sealed harness before claiming performance.",
        }]
        row["gap_total"] = 1
    return row


def build_ledger(sdk_root: Path, inventory_path: Path, tasks_path: Path,
                 evidence_spec_path: Path, bench_pin_path: Path) -> dict[str, Any]:
    # The checked-in ledger must be identical from any checkout or worktree. Record only
    # workspace-relative input paths; external paths stay absolute because they are not portable.
    workspace = inventory_path.resolve().parent.parent
    repository = bench_pin_path.resolve().parent.parent

    def portable(path: Path) -> str:
        try:
            return path.resolve().relative_to(workspace).as_posix()
        except ValueError:
            return str(path)

    def repo_relative(path: Path) -> str:
        try:
            return path.resolve().relative_to(repository).as_posix()
        except ValueError:
            return str(path)

    head, tracked, dirty = git_tracked(sdk_root)
    inventory = load_json(inventory_path) or {}
    task_doc = load_json(tasks_path) or {}
    tasks = {row.get("id", ""): row for row in task_doc.get("tasks", [])
             if isinstance(row, dict)}
    inventory_components = inventory.get("components", [])
    inv_by_id = {row.get("id"): row for row in inventory_components if isinstance(row, dict)}
    inv_by_task = {row.get("task"): row for row in inventory_components if isinstance(row, dict)}

    te_files: dict[str, list[str]] = {}
    for path in tracked:
        parts = Path(path).parts
        if len(parts) >= 4 and parts[0] == "docs" and parts[1] == "task-evidence":
            te_files.setdefault(parts[2], []).append(path)
    on_disk = sorted(path.name for path in (sdk_root / "docs/task-evidence").iterdir()
                     if path.is_dir()) if (sdk_root / "docs/task-evidence").is_dir() else []
    directories = sorted(set(te_files) | set(on_disk))
    for directory in directories:
        te_files.setdefault(directory, sorted(te_files.get(directory, [])))

    native_dirs = sorted(directory for directory, files in te_files.items()
                         if any(Path(path).suffix.lower() in NATIVE_EXTENSIONS for path in files))
    readme_files = sorted(path for files in te_files.values() for path in files
                          if Path(path).name.upper().startswith("README"))
    readme_dirs = sorted({Path(path).parts[2] for path in readme_files})
    pipeline_dirs = sorted(directory for directory in directories
                           if directory in PIPELINE_DIRS)
    descriptors = sorted(path for path in tracked if path.startswith("schemas/providers/")
                         and path.endswith(".descriptor.json"))

    observed = {
        "sdk_head": head,
        "sdk_tracked_files": len(tracked),
        "sdk_dirty_tracked_files": len([line for line in dirty.splitlines() if line]),
        "built_in_providers": len(descriptors),
        "pipeline_records": len(pipeline_dirs),
        "task_evidence_dirs": len(directories),
        "task_evidence_dirs_on_disk": len(on_disk),
        "task_evidence_readme_files": len(readme_files),
        "task_evidence_dirs_with_readme": len(readme_dirs),
        "task_evidence_dirs_without_readme": [d for d in directories if d not in readme_dirs],
        "task_evidence_dirs_with_native_source": len(native_dirs),
        "public_examples": 3,
        "schemas": len([p for p in tracked if p.startswith("schemas/")]),
        "tools": len([p for p in tracked if p.startswith("scripts/")]),
    }
    observed["deltas"] = {
        key: observed[key] - expected for key, expected in EXPECTED_COUNTS.items()
    }
    observed["coordinator_baseline_deltas"] = {
        "task_evidence_readme_files": (observed["task_evidence_readme_files"]
                                       - COORDINATOR_BASELINE["task_evidence_readme_files"]),
        "task_evidence_dirs": (observed["task_evidence_dirs"]
                               - COORDINATOR_BASELINE["task_evidence_dirs"]),
        "task_evidence_dirs_with_native_source": (
            observed["task_evidence_dirs_with_native_source"]
            - COORDINATOR_BASELINE["task_evidence_dirs_with_native_source"]),
    }

    pin = load_json(bench_pin_path) or {}
    sdk_pin = {
        "bench_pin_path": repo_relative(bench_pin_path),
        "bench_pin_revision": pin.get("revision"),
        "bench_pin_contract": pin.get("contract"),
        "audited_head": head,
        "stale": pin.get("revision") != head,
        "reopen_condition": ("After independent provenance review, update deps/sdk-source.json "
                             "to the audited revision, rebuild via scripts/prepare_sdk.py and "
                             "re-run the sealed checks."),
    }

    rows: list[dict[str, Any]] = []
    assigned: set[str] = set()
    matched_inventory: set[str] = set()
    for directory in directories:
        task_id = None
        for name in ("contract.json", "report.json", "adapter.json", "provider.json"):
            obj = load_json(sdk_root / TE_PREFIX / directory / name)
            if isinstance(obj, dict):
                candidate = obj.get("task") or obj.get("task_id")
                candidate = text(scalar_from(candidate, ("id", "task_id", "task")), 120)
                if candidate:
                    task_id = candidate
                    break
        inventory_row = inv_by_id.get(directory) or inv_by_task.get(task_id or "")
        if inventory_row:
            matched_inventory.add(inventory_row["id"])
        rows.append(evidence_directory_row(
            sdk_root, directory, sorted(te_files[directory]), inventory_row, tasks,
            (tasks.get(task_id or "") or {}).get("owner") or "agent-sdk"))
        assigned.update(te_files[directory])

    providers = [
        ("speex.ns.v0", "schemas/providers/speex.ns.v0.descriptor.json",
         "core/providers/speex/config/config.json", "core/providers/speex/",
         "SDK-SPEEXDSP-NS-REFERENCE"),
        ("dsp.highpass80.v0", "schemas/providers/dsp.highpass80.v0.descriptor.json",
         "core/providers/highpass/config/config.json", "core/providers/highpass/",
         "SDK-SDK-HIGH-PASS-80-HZ"),
    ]
    for args in providers:
        row = provider_row(sdk_root, *args, tasks, sdk_pin)
        rows.append(row)
        assigned.update(row["tracked_files"])

    examples = {
        "examples/c/switch_provider.c": ("sdk-example-c-switch-provider",
                                         "C provider switching example",
                                         "build with CMake target as_example_c"),
        "examples/python/switch_provider.py": ("sdk-example-python-switch-provider",
                                               "Python provider switching example",
                                               "python3 examples/python/switch_provider.py"),
        "examples/python/wav.py": ("sdk-example-python-wav",
                                   "Python WAV switching example",
                                   "python3 examples/python/wav.py"),
    }
    for path, (component_id, identity, entry) in examples.items():
        row = simple_row(component_id, "public_example", "host fixture", path,
                         sdk_root, [path], identity, entry, "public C/Python session API")
        rows.append(row)
        assigned.add(path)
    example_readme = "examples/README.md"
    if example_readme in tracked:
        row = simple_row("sdk-examples-readme", "repository_artifact", "not_applicable",
                         example_readme, sdk_root, [example_readme], "Examples documentation",
                         "not applicable", "documentation")
        rows.append(row)
        assigned.add(example_readme)

    for path in tracked:
        if path.startswith("schemas/") and all(path not in row["tracked_files"] for row in rows):
            row = simple_row("sdk-schema-" + Path(path).stem, "repository_artifact",
                             "not_applicable", path, sdk_root, [path],
                             "SDK evidence schema/descriptor", "not applicable", "JSON schema")
            rows.append(row)
            assigned.add(path)
        elif path.startswith("scripts/") and all(path not in row["tracked_files"] for row in rows):
            row = simple_row("sdk-tool-" + Path(path).stem, "repository_artifact",
                             "evidence tool", path, sdk_root, [path],
                             "SDK repository tool", "python3 " + path if path.endswith(".py")
                             else "shell script", "host Python/shell")
            rows.append(row)
            assigned.add(path)

    groups = {
        "sdk-runtime-v0": ("api/", "core/", "bindings/", "conformance/", "tests/",
                           "cmake/", "deps/", "CMakeLists.txt"),
        "sdk-docs": ("docs/",),
        "sdk-vendored-sources": ("third_party/", "LICENSES/", "licensing/", "notices/",
                                 "CLA/"),
        "sdk-repository": ("README.md", "CONTRACTS.md", "RELEASING.md", "TEST_PLAN.md",
                           "CONTRIBUTING.md", "SECURITY.md", "LICENSE", "LICENSE.md",
                           "NOTICE", "REUSE.toml", "SOURCE_LOCATION.md",
                           "requirements-build.txt", ".github/", ".gitattributes",
                           ".gitignore", "toolchain-lock.json", "locks/", "manifests/"),
    }
    for component, prefixes in groups.items():
        files = sorted(path for path in tracked if path.startswith(prefixes)
                       and path not in assigned)
        if not files:
            continue
        row = simple_row(component, "repository_artifact", "not_applicable",
                         files[0], sdk_root, files, component.replace("-", " "),
                         "not applicable", "source/documentation")
        rows.append(row)
        assigned.update(files)

    # Inventory rows without an SDK task-evidence directory remain plan-only candidates.
    for inventory_row in inventory_components:
        component_id = inventory_row.get("id")
        if not component_id or component_id in matched_inventory or component_id in directories:
            continue
        task = tasks.get(inventory_row.get("task") or "")
        owner = (task or {}).get("owner") or "agent-sdk"
        reopen = reopen_condition([], task)
        row = row_base(component_id, "plan_only", "deferred candidate",
                       inventory_row.get("evidence", [{}])[0].get("path", "plan/INVENTORY.json")
                       if inventory_row.get("evidence") else "plan/INVENTORY.json")
        row.update({
            "implementation_identity": text(inventory_row.get("name"), 200) or component_id,
            "sdk_status": "no audited SDK task-evidence directory",
            "sdk_decision": "DEFER (plan-only)",
            "qualification_status": "not_qualified",
            "runtime": inventory_row.get("disposition") or "not in audited SDK tree",
            "observed_behavior": inventory_row.get("plan_note"),
            "benchmark_profile_ids": ([inventory_row["verification_profile"]]
                                      if inventory_row.get("verification_profile") else []),
            "allowed_claim": allowed_claim("deferred candidate", "not_qualified"),
            "gaps": [{
                "kind": "artifact",
                "id": "no-sdk-evidence-dir",
                "detail": "No docs/task-evidence directory in the audited SDK tree for this inventory row.",
                "owner": owner,
                "reopen_condition": reopen,
            }],
            "gap_total": 1,
            "reopen_condition": reopen,
            "reopen_condition_source": reopen_source([], task),
            "candidate_assessment": {
                "sdk_fixture_reproducible": False,
                "bench_reproduced": False,
                "integration_failure_demonstrated": False,
                "deferral_assigned_profile": inventory_row.get("verification_profile")
                or "unassigned",
            },
            "board_review": board_review(tasks, inventory_row.get("task")),
            "plan_inventory_links": [{
                "component_id": component_id,
                "disposition": inventory_row.get("disposition"),
                "evidence_status": inventory_row.get("evidence_status"),
                "plan_task": inventory_row.get("task"),
            }],
            "tracked_files": [],
        })
        rows.append(row)

    for row in rows:
        gaps = row["gaps"]
        owner = next((gap.get("owner") for gap in gaps if gap.get("owner")), "agent-sdk")
        if not gaps:
            gaps.append({
                "kind": "evidence",
                "id": "no-explicit-gap",
                "detail": "No explicit admission gap is recorded for this repository artifact.",
                "owner": owner,
                "reopen_condition": None,
            })
            row["gap_total"] += 1
        if not row["reopen_condition"]:
            row["reopen_condition"] = (
                "Record an exact SDK reopen condition, verify it, and obtain independent "
                "review before promoting this row beyond its bounded claim."
            )
            row["reopen_condition_source"] = "ledger_policy"
            if not any(gap["kind"] == "reopen_condition" for gap in gaps):
                gaps.append({
                    "kind": "reopen_condition",
                    "id": None,
                    "detail": "No exact reopen condition is recorded in the audited evidence.",
                    "owner": owner,
                    "reopen_condition": None,
                })
                row["gap_total"] += 1
        for gap in gaps:
            gap["owner"] = gap.get("owner") or owner
            if not gap.get("reopen_condition"):
                gap["reopen_condition"] = row["reopen_condition"]

    rows.sort(key=lambda row: (row["component_id"], row["row_kind"], row["evidence_path"]))
    unassigned_files = sorted(set(tracked) - assigned)
    owners_by_path: dict[str, list[str]] = {}
    for row in rows:
        for path in row["tracked_files"]:
            owners_by_path.setdefault(path, []).append(row["component_id"])
    duplicate_owner = sorted(path for path, owners in owners_by_path.items()
                             if len(owners) != 1)
    accounting = {
        "total_tracked_files": len(tracked),
        "mapped_tracked_files": len(assigned),
        "unmapped_tracked_files": unassigned_files,
        "duplicate_owner_paths": duplicate_owner,
        "complete": not unassigned_files and not duplicate_owner,
        "method": "Every tracked file is mapped to exactly one ledger row by SDK tree path.",
    }
    by_state: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for row in rows:
        by_state[row["admission_state"]] = by_state.get(row["admission_state"], 0) + 1
        by_kind[row["row_kind"]] = by_kind.get(row["row_kind"], 0) + 1

    input_hashes = {
        "audited_sdk": {
            "path": portable(sdk_root),
            "head": head,
            "dirty_tracked_files": len([line for line in dirty.splitlines() if line]),
        },
        "plan_inventory": {"path": portable(inventory_path), "sha256": file_sha256(inventory_path),
                           "components": len(inventory_components)},
        "swarm_tasks": {"path": portable(tasks_path), "sha256": file_sha256(tasks_path),
                        "tasks": len(tasks),
                        "status_counts": {status: sum(1 for row in tasks.values()
                                                      if row.get("status") == status)
                                          for status in sorted({row.get("status")
                                                                for row in tasks.values()})}},
        "evidence_spec": {"path": repo_relative(evidence_spec_path),
                          "sha256": file_sha256(evidence_spec_path)},
        "bench_sdk_pin": sdk_pin,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "generator": "scripts/build_coverage_ledger.py",
        "purpose": ("Machine-readable audio-sdk coverage ledger. SDK tree governs "
                    "executability; board status and SDK fixture reports are observations only."),
        "inputs": input_hashes,
        "counts": {
            "expected": EXPECTED_COUNTS,
            "observed": observed,
            "rows": {"total": len(rows), "by_admission_state": by_state,
                     "by_row_kind": by_kind},
            "plan_inventory": {
                "components": len(inventory_components),
                "joined_to_sdk_task_evidence": len(matched_inventory),
                "plan_only_or_unjoined": len(inventory_components) - len(matched_inventory),
            },
        },
        "tracked_file_accounting": accounting,
        "native_source_dirs": native_dirs,
        "pipeline_dirs": pipeline_dirs,
        "no_sealed_bench_runs_claimed": True,
        "components": rows,
    }


def markdown_cell(value: Any, limit: int = 160) -> str:
    result = text(value, limit) or "—"
    return result.replace("|", "\\|").replace("\n", " ")


def render_markdown(ledger: dict[str, Any]) -> str:
    counts = ledger["counts"]
    observed = counts["observed"]
    lines: list[str] = [
        "# audio-sdk coverage ledger (generated)",
        "",
        "Generated by `scripts/build_coverage_ledger.py` from the pinned audited SDK tree. "
        "Machine-readable source: `coverage/ledger.json`. Do not edit this file by hand.",
        "",
        "The audio-sdk tree governs executability. `plan/swarm/TASKS.json` status `done` "
        "and SDK fixture reports are observations, not admission or benchmark runs. "
        "Every row has `benchmark_run.status = not_run`, no case counts and no independent "
        "review unless a sealed audio-bench core is attached in a later revision.",
        "",
        "## Audit baseline and deltas",
        "",
        "| Measure | Expected | Observed | Delta |",
        "| --- | ---: | ---: | ---: |",
    ]
    for key, expected in counts["expected"].items():
        lines.append(f"| {key.replace('_', ' ')} | {expected} | {observed[key]} | "
                     f"{observed['deltas'][key]:+d} |")
    lines += [
        "",
        f"- SDK HEAD: `{observed['sdk_head']}`; tracked files: {observed['sdk_tracked_files']}; "
        f"dirty tracked files: {observed['sdk_dirty_tracked_files']}.",
        f"- Task-evidence README files: {observed['task_evidence_readme_files']}; dirs without "
        f"README: {', '.join(observed['task_evidence_dirs_without_readme']) or 'none'}.",
        f"- Public examples: {observed['public_examples']}; schemas: {observed['schemas']}; "
        f"SDK tools: {observed['tools']}.",
        "- Coordinator-baseline deltas (README files, dirs, native-source dirs): "
        + ", ".join(f"{key} {value:+d}"
                    for key, value in observed["coordinator_baseline_deltas"].items())
        + ". The baseline's 75-directory figure uses a different definition; the audited "
        "tree contains 463 tracked task-evidence component directories.",
        f"- audio-bench SDK pin: `{ledger['inputs']['bench_sdk_pin']['bench_pin_revision']}`; "
        f"stale versus audited HEAD: {ledger['inputs']['bench_sdk_pin']['stale']}.",
        f"- Plan inventory: {counts['plan_inventory']['components']} components, "
        f"{counts['plan_inventory']['joined_to_sdk_task_evidence']} joined to SDK evidence, "
        f"{counts['plan_inventory']['plan_only_or_unjoined']} plan-only/unjoined.",
        f"- Tracked-file accounting: {ledger['tracked_file_accounting']['mapped_tracked_files']}"
        f"/{ledger['tracked_file_accounting']['total_tracked_files']} mapped; complete: "
        f"{ledger['tracked_file_accounting']['complete']}.",
        "",
        "## Row totals",
        "",
        "| Admission state | Rows |",
        "| --- | ---: |",
    ]
    for state, total in sorted(counts["rows"]["by_admission_state"].items()):
        lines.append(f"| {state} | {total} |")
    lines += ["", "| Row kind | Rows |", "| --- | ---: |"]
    for kind, total in sorted(counts["rows"]["by_row_kind"].items()):
        lines.append(f"| {kind} | {total} |")

    lines += [
        "",
        "## Enumerated classes",
        "",
        "### Shipped providers",
        "",
    ]
    for row in ledger["components"]:
        if row["row_kind"] == "shipped_provider":
            lines.append(f"- `{row['component_id']}` — {markdown_cell(row['implementation_identity'])} "
                         f"({row['evidence_path']})")
    lines += ["", "### Public examples", ""]
    for row in ledger["components"]:
        if row["row_kind"] == "public_example":
            lines.append(f"- `{row['component_id']}` — {markdown_cell(row['entry_point'])}")
    lines += ["", "### Pipeline records", ""]
    for row in ledger["components"]:
        if row["row_kind"] == "pipeline_recipe":
            lines.append(f"- `{row['component_id']}` — {row['admission_state']}; "
                         f"{markdown_cell(row.get('recipe_chain'), 120)}")
    lines += ["", "### Runtime adapters and provider candidates", ""]
    adapters = [row for row in ledger["components"]
                if row["row_kind"] == "runtime_adapter"]
    for row in adapters:
        lines.append(f"- `{row['component_id']}` — {row['admission_state']}; "
                     f"{markdown_cell(row['runtime'], 120)}")
    if not adapters:
        lines.append("- None recorded.")
    lines += ["", "### Vendor candidates", ""]
    vendors = [row for row in ledger["components"]
               if row["row_kind"] == "vendor_candidate"]
    for row in vendors:
        lines.append(f"- `{row['component_id']}` — {markdown_cell(row['allowed_claim'], 150)}")
    if not vendors:
        lines.append("- None recorded.")
    for heading, state in (
        ("Standalone native references", "executable native reference"),
        ("Executable Python references", "executable Python reference"),
        ("Synthetic surrogates", "synthetic surrogate"),
        ("Host fixtures", "host fixture"),
        ("Evidence tools", "evidence tool"),
        ("Deferred candidates", "deferred candidate"),
    ):
        rows = [row for row in ledger["components"]
                if row["admission_state"] == state and row["row_kind"] != "plan_only"]
        lines += ["", f"### {heading} ({len(rows)})", ""]
        lines += [f"- `{row['component_id']}` — profile {markdown_cell(row['candidate_assessment'].get('deferral_assigned_profile'), 40)}"
                  f"; {markdown_cell(row['allowed_claim'], 130)}" for row in rows[:80]]
        if len(rows) > 80:
            lines.append(f"- ... {len(rows) - 80} more in `coverage/ledger.json`.")

    lines += [
        "",
        "## Key gaps and blockers",
        "",
        "Aggregated gap kinds across all rows (a row may have several):",
        "",
        "| Kind | Count |",
        "| --- | ---: |",
    ]
    gap_counts: dict[str, int] = {}
    for row in ledger["components"]:
        for gap in row["gaps"]:
            gap_counts[gap["kind"]] = gap_counts.get(gap["kind"], 0) + 1
    for kind, total in sorted(gap_counts.items()):
        lines.append(f"| {kind} | {total} |")
    lines += [
        "",
        "- No benchmark run, expected/delivered case count or independent review is claimed.",
    ]
    if ledger["inputs"]["bench_sdk_pin"]["stale"]:
        lines.append(
            "- Stale audio-bench SDK source pin requires provenance follow-up before any "
            "new sealed run uses this audited tree."
        )
    else:
        lines.append("- Audio-bench SDK source pin matches the audited SDK HEAD.")
    lines += [
        f"- {sum(1 for row in ledger['components'] if not row['reopen_condition'])} rows have "
        "no exact reopen condition in their audited evidence; each records that missing "
        "condition as its own gap with an owner.",
        "",
        "## All rows",
        "",
        "| component_id | kind | state | profile | evidence | run | gaps | allowed claim |",
        "| --- | --- | --- | --- | --- | --- | ---: | --- |",
    ]
    for row in ledger["components"]:
        lines.append(
            f"| `{markdown_cell(row['component_id'], 90)}` | {row['row_kind']} | "
            f"{row['admission_state']} | "
            f"{markdown_cell(row['candidate_assessment'].get('deferral_assigned_profile'), 30)} | "
            f"{markdown_cell(row['evidence_path'], 90)} | "
            f"{row['benchmark_run']['status']} | {row['gap_total']} | "
            f"{markdown_cell(row['allowed_claim'], 130)} |")
    lines += [
        "",
        "## Reopen conditions (exact, where recorded)",
        "",
    ]
    with_reopen = [row for row in ledger["components"] if row["reopen_condition"]]
    for row in with_reopen:
        lines.append(f"- `{row['component_id']}`: {markdown_cell(row['reopen_condition'], 4000)}")
    if not with_reopen:
        lines.append("- None recorded.")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    workspace = root.parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", type=Path,
                        default=workspace / "worktrees/audio-sdk/audited-cdd1437")
    parser.add_argument("--inventory", type=Path, default=workspace / "plan/INVENTORY.json")
    parser.add_argument("--tasks", type=Path, default=workspace / "plan/swarm/TASKS.json")
    parser.add_argument("--evidence-spec", type=Path, default=root / "EVIDENCE_SPEC.md")
    parser.add_argument("--bench-sdk-pin", type=Path, default=root / "deps/sdk-source.json")
    parser.add_argument("--json-out", type=Path, default=root / "coverage/ledger.json")
    parser.add_argument("--md-out", type=Path, default=root / "coverage/LEDGER.md")
    parser.add_argument("--check", action="store_true",
                        help="Do not write; fail if checked-in outputs are stale.")
    args = parser.parse_args()

    required = [args.sdk_root, args.inventory, args.tasks, args.evidence_spec,
                args.bench_sdk_pin]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        print("missing inputs: " + ", ".join(missing), file=sys.stderr)
        return 2
    ledger = build_ledger(args.sdk_root, args.inventory, args.tasks,
                          args.evidence_spec, args.bench_sdk_pin)
    payloads = {args.json_out: json_bytes(ledger),
                args.md_out: render_markdown(ledger).encode("utf-8")}
    if args.check:
        problems = []
        for path, payload in payloads.items():
            if not path.is_file():
                problems.append(f"missing {path}")
            elif path.read_bytes() != payload:
                problems.append(f"stale {path}")
        if problems:
            print("coverage ledger check failed: " + "; ".join(problems), file=sys.stderr)
            return 1
        print(f"coverage ledger check passed: {len(ledger['components'])} rows; "
              f"{ledger['tracked_file_accounting']['complete']}")
        return 0
    for path, payload in payloads.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.read_bytes() == payload:
            continue
        path.write_bytes(payload)
        print(f"wrote {path}")
    print(f"coverage ledger: {len(ledger['components'])} rows; "
          f"tracked files complete: {ledger['tracked_file_accounting']['complete']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
