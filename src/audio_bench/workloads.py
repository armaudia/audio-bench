# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Versioned workload shapes and the single execution-context contract.

This module never starts a process. It freezes a bounded ``execution-context/0.1``
record before execution and routes a supported shape through one ``execute``
call. Native IPC v1 wire frames are untouched; adapter details stay out of band.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import canonical
from .errors import BlockedError, ValidationError
from .schemas import Validator

ADAPTER_PROTOCOL = "audioml-adapter/1"
NATIVE_PROTOCOL = "native-ipc/1"


@dataclass(frozen=True)
class WorkloadShape:
    shape_id: str
    protocol_id: str
    duty_cycle: str
    stream_count: int
    delivery_budget_ns: str
    pacing_profile_id: str | None
    required_artifacts: tuple[str, ...]
    supported: bool = True
    blocked_reason: str | None = None


SHAPES: dict[str, WorkloadShape] = {
    "builtin.sequential.v1": WorkloadShape(
        "builtin.sequential.v1", NATIVE_PROTOCOL, "continuous", 1, "0", None,
        ("observation", "output", "inventory", "summary"),
    ),
    "paced.continuous.v1": WorkloadShape(
        "paced.continuous.v1", NATIVE_PROTOCOL, "continuous", 1, "10000000",
        "paced-continuous-10ms-v1", ("observation", "output", "inventory", "summary", "collector-summary", "pacing"),
    ),
    "paced.intermittent.v1": WorkloadShape(
        "paced.intermittent.v1", NATIVE_PROTOCOL, "intermittent", 1, "10000000",
        "paced-intermittent-10ms-v1", (), supported=False,
        blocked_reason="frozen onset/burst event pattern is not pinned",
    ),
    "paced.multistream.v1": WorkloadShape(
        "paced.multistream.v1", NATIVE_PROTOCOL, "continuous", 16, "10000000",
        "paced-multistream-10ms-v1", (), supported=False,
        blocked_reason="multi-stream runner and per-stream clock semantics are not pinned",
    ),
    "adapter.single_attempt.v1": WorkloadShape(
        "adapter.single_attempt.v1", ADAPTER_PROTOCOL, "continuous", 1, "0", None,
        (), supported=False,
        blocked_reason="audioml-adapter/1 worker command is frozen as a boundary only; no worker is pinned",
    ),
    "control.passthrough.v1": WorkloadShape(
        "control.passthrough.v1", NATIVE_PROTOCOL, "continuous", 1, "0", None,
        ("observation", "output", "inventory", "summary"),
    ),
    "ablation.parent.v1": WorkloadShape(
        "ablation.parent.v1", NATIVE_PROTOCOL, "continuous", 1, "0", None,
        ("observation", "output", "inventory", "summary"),
    ),
    "target.device.continuous.v1": WorkloadShape(
        "target.device.continuous.v1", NATIVE_PROTOCOL, "continuous", 1, "0", None,
        (), supported=False, blocked_reason="target-device runner and firmware contract are not pinned",
    ),
    "dns5.no_reference.v1": WorkloadShape(
        "dns5.no_reference.v1", NATIVE_PROTOCOL, "continuous", 1, "0", None,
        (), supported=False, blocked_reason="no pinned non-intrusive scoring protocol or clean references",
    ),
}


def resolve(shape_id: str) -> WorkloadShape:
    """Return a shape or fail closed with an explicit incompatible status."""
    shape = SHAPES.get(shape_id)
    if shape is None:
        raise BlockedError("incompatible_contract", f"unknown workload shape: {shape_id}")
    if not shape.supported:
        raise BlockedError("incompatible_contract", f"{shape_id}: {shape.blocked_reason}")
    return shape


def supported_shape_ids() -> tuple[str, ...]:
    return tuple(shape_id for shape_id, shape in SHAPES.items() if shape.supported)


def all_shape_ids() -> tuple[str, ...]:
    return tuple(SHAPES)


def _native_digest(name: str) -> str:
    return canonical.digest_of({"protocol": NATIVE_PROTOCOL, "artifact": name})


def build_context(
    *,
    workload_shape_id: str,
    sdk_package_digest: str,
    sdk_config_digest: str,
    adapter_descriptor: Mapping[str, Any] | None = None,
    control_id: str | None = None,
    ablation_id: str | None = None,
    parent_configuration_id: str | None = None,
    runtime_target_id: str = "local-workstation-not-qualified",
    workspace_root_id: str = "workspace",
    attempt_root_id: str = "attempt",
    validator: Validator | None = None,
) -> dict[str, Any]:
    """Freeze a validated context for one shape; no host path or executable is accepted."""
    shape = resolve(workload_shape_id)
    validator = validator or Validator()
    if shape.protocol_id == ADAPTER_PROTOCOL:
        if adapter_descriptor is None:
            raise ValidationError(f"{workload_shape_id} requires an audioml-adapter/1 descriptor")
        validator.validate("adapter-descriptor", adapter_descriptor)
        adapter_id = adapter_descriptor["descriptor_id"]
        adapter_digest = canonical.digest_of(adapter_descriptor)
        adapter_protocol: str | None = ADAPTER_PROTOCOL
        worker_digest: str | None = canonical.digest_of({
            "entrypoint_id": adapter_descriptor["entrypoint_id"],
            "worker_command_id": adapter_descriptor["worker_command_id"],
            "cli": adapter_descriptor["cli"],
        })
        command_digest = worker_digest
    else:
        if adapter_descriptor is not None:
            raise ValidationError(f"{workload_shape_id} does not accept an adapter descriptor")
        adapter_id = "native-ipc-v1"
        adapter_digest = _native_digest("adapter-placeholder")
        adapter_protocol = None
        worker_digest = None
        command_digest = _native_digest("collector-command")

    if (control_id is None) != (ablation_id is None):
        raise ValidationError("control_id and ablation_id must be supplied together")
    eligibility = "candidate"
    if shape.shape_id == "control.passthrough.v1":
        eligibility = "control"
    elif shape.shape_id == "ablation.parent.v1":
        eligibility = "ablation"

    context: dict[str, Any] = {
        "schema_id": "audio-bench/execution-context/0.1",
        "identity_algorithm": "jcs-sha256-v1",
        "execution_context_id": None,
        "protocol_id": shape.protocol_id,
        "adapter_descriptor_id": adapter_id,
        "adapter_descriptor_digest": adapter_digest,
        "cli": {
            "single_attempt": True,
            "request_flag": "--request",
            "result_flag": "--result",
            "command_digest": command_digest,
        },
        "workspace_root_id": workspace_root_id,
        "attempt_root_id": attempt_root_id,
        "writable_roots": [attempt_root_id],
        "read_grants": [workspace_root_id],
        "sandbox_profile_digest": _native_digest("sandbox-deny-network-fail-closed"),
        "deny_network": True,
        "downloads": "denied",
        "nested_sandbox_policy": "fail_closed",
        "asset_identity": [],
        "workload_shape_id": shape.shape_id,
        "duty_cycle": shape.duty_cycle,
        "concurrency": str(shape.stream_count),
        "stream_count": str(shape.stream_count),
        "delivery_budget_ns": shape.delivery_budget_ns,
        "pacing_profile_id": shape.pacing_profile_id or "sequential-v1",
        "control_id": control_id,
        "ablation_id": ablation_id,
        "parent_configuration_id": parent_configuration_id,
        "eligibility": eligibility,
        "compatibility_identity": {
            "sdk_package_digest": sdk_package_digest,
            "sdk_config_digest": sdk_config_digest,
            "native_protocol_version": 1,
            "adapter_protocol_id": adapter_protocol,
            "worker_command_digest": worker_digest,
            "runtime_target_id": runtime_target_id,
        },
        "claim_boundary": "local execution evidence; not qualification",
    }
    context["execution_context_id"] = canonical.content_id(context, "execution_context_id")
    validator.validate("execution-context", context)
    return context


def context_digest(context: Mapping[str, Any]) -> str:
    return canonical.digest_of(context)


def execute(
    context: Mapping[str, Any],
    action: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    *,
    validator: Validator | None = None,
) -> dict[str, Any]:
    """Run one already-frozen context through the sole workload entry point."""
    validator = validator or Validator()
    validator.validate("execution-context", context)
    shape = resolve(context["workload_shape_id"])
    if shape.protocol_id != context["protocol_id"]:
        raise ValidationError("context protocol does not match its workload shape")
    outcome = dict(action(context))
    if "execution_status" not in outcome:
        raise ValidationError("workload action must return an explicit execution_status")
    status = outcome["execution_status"]
    if status not in {"passed", "failed", "blocked", "invalid", "not_applicable", "not_run"}:
        raise ValidationError(f"invalid workload execution status: {status}")
    reason = outcome.get("reason")
    if status == "passed" and reason is not None:
        raise ValidationError("passed workload result cannot carry a reason")
    if status != "passed" and reason is None:
        raise ValidationError(f"workload result {status} requires a reason")
    result = {
        "schema_id": "audio-bench/workload-result/0.1",
        "workload_shape_id": shape.shape_id,
        "execution_context_id": context["execution_context_id"],
        "execution_context_digest": context_digest(context),
        "protocol_id": shape.protocol_id,
        "required_artifacts": list(shape.required_artifacts),
        "execution_status": status,
        "reason": reason,
        "claim_boundary": "local execution evidence; not qualification",
    }
    validator.validate("workload-result", result)
    return result
