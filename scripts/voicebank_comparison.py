#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Reproduce the sealed VoiceBank+DEMAND paired comparison.

This is the P1 orchestrator. It never downloads or stores corpus bytes: the verified local cache
is read in place, derived 16 kHz audio stays in the chosen work directory, and every bundle is
sealed by ``audio_bench``. The legacy ``scripts/evaluate_voicebank.py`` is not used.

Typical run::

    python scripts/voicebank_comparison.py --work-dir build/p1 \
        --native-build build/ci/native \
        --sdk-prefix build/ci/sdk/audio-sdk-0.1.0 \
        --control-plugin build/ci/native/candidates/audio_bench_control_provider.so \
        --wiener-plugin build/ci/native/candidates/audio_bench_wiener_provider.so

Add ``--rerun-work-dir`` (produced by an installed/extracted package) to emit
``reproduction.json`` comparing both runs payload by payload.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from audio_bench import canonical, voicebank  # noqa: E402
from audio_bench.report import build_report  # noqa: E402
from audio_bench.errors import BenchError  # noqa: E402

CONTROL_ID = "voicebank-noisy-passthrough"
ABLATION_ID = "voicebank-noisy-passthrough-reference"
CONTROL_LABEL = "noisy control (bit-exact passthrough)"
SPEEX_LABEL = "SpeexDSP noise suppression (speex.ns.v0)"
WIENER_LABEL = "classical Wiener reference (pinned SDK evidence DSP)"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument(
        "--dataset",
        type=Path,
        help="reuse an already prepared dataset directory instead of preparing inside --work-dir",
    )
    parser.add_argument(
        "--cache-root", type=Path, default=Path.home() / ".cache/audio-bench/datasets"
    )
    parser.add_argument("--native-build", required=True, type=Path)
    parser.add_argument("--sdk-prefix", required=True, type=Path)
    parser.add_argument("--control-plugin", required=True, type=Path)
    parser.add_argument("--wiener-plugin", required=True, type=Path)
    parser.add_argument("--rerun-work-dir", type=Path)
    parser.add_argument("--skip-prepare", action="store_true")
    return parser


def _display(path: Path) -> str:
    """Keep local run records portable relative to the repository, then the cwd."""
    resolved = path.resolve()
    for base in (ROOT.resolve(), Path.cwd().resolve()):
        try:
            return resolved.relative_to(base).as_posix()
        except ValueError:
            continue
    return str(path)


def _run(name: str, **kwargs) -> dict:
    print(f"[voicebank] sealing {name}", file=sys.stderr)
    result = voicebank.run_candidate(**kwargs)
    print(f"[voicebank] {name}: {result['core_digest']}", file=sys.stderr)
    return result


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    work = args.work_dir.resolve()
    prepared = args.dataset.resolve() if args.dataset is not None else work / "prepared"
    bundles = work / "bundles"
    comparison = work / "comparison"
    work.mkdir(parents=True, exist_ok=True)

    if args.dataset is not None or args.skip_prepare:
        if not (prepared / "dataset.json").is_file():
            raise SystemExit(f"a prepared dataset is required at {prepared}")
    else:
        print("[voicebank] preparing frozen 16 kHz cohort", file=sys.stderr)
        voicebank.prepare_dataset(cache_root=args.cache_root, output=prepared)

    common = {
        "dataset_dir": prepared,
        "native_build": args.native_build,
        "sdk_prefix": args.sdk_prefix,
    }
    control = _run(
        "noisy-control",
        destination=bundles / "noisy-control",
        provider_id="bench.control.voicebank-passthrough.v0",
        label=CONTROL_LABEL,
        plugin_path=args.control_plugin,
        workload_shape_id="control.passthrough.v1",
        control_id=CONTROL_ID,
        ablation_id=ABLATION_ID,
        **common,
    )
    speex = _run(
        "speex",
        destination=bundles / "speex",
        provider_id="speex.ns.v0",
        label=SPEEX_LABEL,
        baseline_bundle=bundles / "noisy-control",
        **common,
    )
    wiener = _run(
        "wiener",
        destination=bundles / "wiener",
        provider_id="enh.wiener-reference.v0",
        label=WIENER_LABEL,
        plugin_path=args.wiener_plugin,
        baseline_bundle=bundles / "noisy-control",
        **common,
    )
    record = voicebank.compare_bundles(
        baseline=bundles / "noisy-control",
        candidates=[("speex", bundles / "speex"), ("wiener", bundles / "wiener")],
        output=comparison,
    )
    reports = {
        "noisy-control": build_report(bundles / "noisy-control", work / "reports/noisy-control"),
        "speex": build_report(bundles / "speex", work / "reports/speex"),
        "wiener": build_report(bundles / "wiener", work / "reports/wiener"),
    }
    if any(item["media_bytes"] != 0 for item in reports.values()):
        raise SystemExit("VoiceBank report unexpectedly copied audio; playback is not authorized")
    per_case = voicebank.export_per_case(
        baseline=bundles / "noisy-control",
        candidates=[("speex", bundles / "speex"), ("wiener", bundles / "wiener")],
        output=work / "per-case",
    )
    for candidate_record in (control, speex, wiener):
        candidate_record["bundle"] = _display(Path(candidate_record["bundle"]))
    per_case["output"] = _display(Path(per_case["output"]))
    summary = {
        "schema_id": "audio-bench/voicebank-run/0.1",
        "identity_algorithm": canonical.JCS_IDENTITY_ALGORITHM,
        "work_dir": _display(work),
        "control": control,
        "speex": speex,
        "wiener": wiener,
        "comparison": {
            "comparison_cohort_id": record["comparison_cohort_id"],
            "dataset_id": record["dataset_id"],
            "case_count": record["case_count"],
            "bootstrap": record["bootstrap"],
        },
        "reports": {label: {"rows": item["rows"], "media_bytes": item["media_bytes"]}
                    for label, item in reports.items()},
        "per_case": per_case,
    }
    (work / "run.json").write_bytes(canonical.dumps(summary))
    result: dict = {"work_dir": str(work), "comparison": record["comparison_cohort_id"]}
    if args.rerun_work_dir is not None:
        rerun = args.rerun_work_dir.resolve()
        result["reproduction"] = voicebank.verify_reproduction(
            pairs=[
                ("noisy-control", bundles / "noisy-control", rerun / "bundles/noisy-control"),
                ("speex", bundles / "speex", rerun / "bundles/speex"),
                ("wiener", bundles / "wiener", rerun / "bundles/wiener"),
            ],
            output=work / "reproduction",
        )["all_matched"]
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BenchError, OSError, ValueError) as exc:
        print(f"voicebank-comparison: {exc}", file=sys.stderr)
        raise SystemExit(1)
