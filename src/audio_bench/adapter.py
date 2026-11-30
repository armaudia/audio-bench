# SPDX-FileCopyrightText: 2026 Tsakanyan Hovhannes
# SPDX-License-Identifier: Apache-2.0
"""Strict, bounded parsing of ``audioml-adapter/1`` boundary records.

This module is evidence parsing only. It never launches an entrypoint, opens a
network connection, follows a host path from a request/result, or promotes a
candidate. The descriptor and result are validated against closed schemas; the
status mapping is explicit so adapter vocabulary cannot leak into the sealed
``execution_status`` enum.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping

from . import canonical
from .errors import ValidationError
from .schemas import Validator

ADAPTER_PROTOCOL = "audioml-adapter/1"

_STATUS_MAP = {
    "completed": "passed",
    "failed": "failed",
    "blocked": "blocked",
    "invalid": "invalid",
    "not_run": "not_run",
}


def load_descriptor(path: Path, *, validator: Validator | None = None) -> dict[str, Any]:
    """Load a closed adapter descriptor; host paths are not part of the schema."""
    validator = validator or Validator()
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise ValidationError(f"cannot read adapter descriptor: {exc}", path=str(path)) from None
    record = canonical.require_canonical(payload, path=str(path))
    validator.validate("adapter-descriptor", record, path=str(path))
    if record["protocol_id"] != ADAPTER_PROTOCOL:
        raise ValidationError("adapter descriptor protocol_id mismatch", path=str(path))
    if record["deny_network"] is not True or record["downloads"] != "denied":
        raise ValidationError("adapter descriptor must deny network and downloads", path=str(path))
    if record["nested_sandbox_policy"] != "fail_closed":
        raise ValidationError("adapter descriptor must fail closed on nested sandboxes", path=str(path))
    if record["production_callback"] != "none":
        raise ValidationError("adapter descriptor must declare no production callback", path=str(path))
    return record


def parse_result(payload: bytes, *, validator: Validator | None = None,
                 path: str | None = None) -> dict[str, Any]:
    """Validate a single-attempt adapter result without executing anything."""
    validator = validator or Validator()
    record = canonical.strict_loads(payload, path=path or "<adapter-result>", max_bytes=1024 * 1024)
    validator.validate("adapter-result", record, path=path)
    if record["protocol_id"] != ADAPTER_PROTOCOL:
        raise ValidationError("adapter result protocol_id mismatch", path=path)
    if "network" in record or "download" in record:
        raise ValidationError("adapter result cannot request network or downloads", path=path)
    return record


def map_status(result: Mapping[str, Any]) -> dict[str, Any]:
    """Map adapter status/reason into the frozen sealed-run status vocabulary."""
    status = result.get("status")
    if status not in _STATUS_MAP:
        raise ValidationError(f"adapter result has unmapped status: {status!r}")
    execution_status = _STATUS_MAP[status]
    reason = result.get("reason")
    if execution_status == "passed" and reason is not None:
        raise ValidationError("a completed adapter result cannot carry an exclusion reason")
    if execution_status != "passed" and reason is None:
        raise ValidationError(f"adapter result {status} requires a stable reason code")
    if result.get("result_manifest_digest") is None and execution_status == "passed":
        raise ValidationError("a completed adapter result requires a result manifest digest")
    return {"execution_status": execution_status, "reason": reason}


def verify_manifest_digest(path: Path, expected: str) -> str:
    """Verify a result-manifest digest without copying or executing its assets."""
    actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != expected:
        raise ValidationError(f"adapter result manifest digest mismatch: {actual} != {expected}")
    return actual


def allowed_assets(result: Mapping[str, Any], granted_asset_ids: set[str]) -> list[str]:
    """Reject undeclared asset IDs; rights references are checked by the context schema."""
    reported = set(result.get("assets", []))
    unknown = sorted(reported - granted_asset_ids)
    if unknown:
        raise ValidationError(f"adapter result reports ungranted assets: {unknown}")
    return sorted(reported)
