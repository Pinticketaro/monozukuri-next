from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from .audit_manifest import AuditContext
from .params_dag import VERSION_RE, CheckFinding
from .safe_expr import is_finite_real

if TYPE_CHECKING:
    from .geometry_io import LoadedAssembly

__all__ = [
    "AUTO_REPAIR_IDS",
    "CheckFinding",
    "CheckerFn",
    "CheckerSpec",
    "FREE_CHECK_IDS",
    "PRO_CHECK_IDS",
    "RESOLUTION_MODES",
    "SEVERITY_ORDER",
    "TIERS",
    "assemble_checks_report",
    "get_checker",
    "list_checkers",
    "register_checker",
]

FREE_CHECK_IDS: Tuple[str, ...] = ("K1", "K8", "K9-graph", "K10-hole")
PRO_CHECK_IDS: Tuple[str, ...] = ("K0", "K2", "K2-io", "K3", "K4", "K5", "K6", "K9-rot", "K10-sweep")
TIERS: Tuple[str, ...] = ("free", "pro")
SEVERITY_ORDER: Mapping[str, int] = {"blocker": 0, "advisory": 1, "unverified": 2}
RESOLUTION_MODES: Tuple[str, ...] = ("missing_context", "auto_repair", "design_decision")
AUTO_REPAIR_IDS: FrozenSet[str] = frozenset({"K7-cycle", "K7-stale", "K7-parent", "K8-brep", "K8-mesh", "K0-io"})
REPORT_SCHEMA_VERSION = 1

CheckerFn = Callable[["LoadedAssembly", AuditContext], Sequence[CheckFinding]]


@dataclass(frozen=True)
class CheckerSpec:
    check_id: str
    tier: str
    runner: CheckerFn
    requires_manifest: bool = False


_REGISTRY: Dict[str, CheckerSpec] = {}
_KNOWN_TIER: Mapping[str, str] = {
    **{check_id: "free" for check_id in FREE_CHECK_IDS},
    **{check_id: "pro" for check_id in PRO_CHECK_IDS},
}
_CANONICAL_ORDER: Mapping[str, int] = {cid: i for i, cid in enumerate(FREE_CHECK_IDS + PRO_CHECK_IDS)}


def register_checker(check_id: str, tier: str, runner: CheckerFn, *, requires_manifest: bool = False) -> None:
    if type(check_id) is not str or check_id.strip() == "":
        raise ValueError("check_id must be a non-empty string")
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {list(TIERS)}, got {tier!r}")
    if not callable(runner):
        raise ValueError(f"runner for {check_id!r} must be callable")
    if type(requires_manifest) is not bool:
        raise ValueError("requires_manifest must be true or false")
    expected = _KNOWN_TIER.get(check_id)
    if expected is not None and expected != tier:
        raise ValueError(f"{check_id!r} belongs to the {expected!r} tier, not {tier!r}")
    spec = CheckerSpec(check_id=check_id, tier=tier, runner=runner, requires_manifest=requires_manifest)
    current = _REGISTRY.get(check_id)
    if current is None:
        _REGISTRY[check_id] = spec
        return
    if current != spec:
        raise ValueError(f"{check_id!r} is already registered with a different definition")


def _registry_order(spec: CheckerSpec) -> Tuple[int, int, str]:
    return (TIERS.index(spec.tier), _CANONICAL_ORDER.get(spec.check_id, len(_CANONICAL_ORDER)), spec.check_id)


def list_checkers(tier: Optional[str] = None) -> Tuple[CheckerSpec, ...]:
    if tier is not None and tier not in TIERS:
        raise ValueError(f"tier must be one of {list(TIERS)} or None, got {tier!r}")
    specs = [s for s in _REGISTRY.values() if tier != "free" or s.tier == "free"]
    return tuple(sorted(specs, key=_registry_order))


def get_checker(check_id: str) -> Optional[CheckerSpec]:
    return _REGISTRY.get(check_id)


def _measured_json(finding: CheckFinding) -> str:
    try:
        return json.dumps(dict(finding.measured), sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{finding.id}: measured must be finite JSON data ({exc})") from None


def _is_text(value: object) -> bool:
    return type(value) is str and value.strip() != ""


def _check_finding(finding: object) -> CheckFinding:
    if not isinstance(finding, CheckFinding):
        raise ValueError(f"findings must be CheckFinding objects, got {type(finding).__name__}")
    if not _is_text(finding.id):
        raise ValueError(f"finding id must be a non-empty string, got {finding.id!r}")
    if type(finding.severity) is not str or finding.severity not in SEVERITY_ORDER:
        raise ValueError(f"{finding.id}: severity must be one of {list(SEVERITY_ORDER)}, got {finding.severity!r}")
    if not isinstance(finding.parts, tuple) or not all(_is_text(p) for p in finding.parts):
        raise ValueError(f"{finding.id}: parts must be a tuple of non-empty strings, got {finding.parts!r}")
    location = finding.location_mm
    if location is not None and not (
        isinstance(location, (tuple, list)) and len(location) == 3 and all(is_finite_real(c) for c in location)
    ):
        raise ValueError(f"{finding.id}: location_mm must be 3 finite numbers or None")
    return finding


def _sort_key(finding: CheckFinding) -> Tuple[Any, ...]:
    loc = tuple(float(c) for c in finding.location_mm) if finding.location_mm is not None else (math.inf,) * 3
    return (SEVERITY_ORDER[finding.severity], finding.id, tuple(finding.parts), loc, _measured_json(finding))


def _family(check_id: str, evaluated: Sequence[str]) -> Optional[str]:
    if check_id in evaluated:
        return check_id
    if "-" in check_id:
        prefix = check_id.split("-", 1)[0]
        if prefix in evaluated:
            return prefix
    return None


def _resolution_mode(finding: CheckFinding) -> str:
    if finding.severity == "unverified":
        return "missing_context"
    if finding.id in AUTO_REPAIR_IDS:
        return "auto_repair"
    return "design_decision"


def assemble_checks_report(
    version: str,
    findings: Sequence[CheckFinding],
    evaluated_check_ids: Sequence[str],
    *,
    tier_evaluated: str = "pro",
) -> Dict[str, Any]:
    if not (type(version) is str and VERSION_RE.match(version)):
        raise ValueError(f"version must match {VERSION_RE.pattern}, got {version!r}")
    if tier_evaluated not in TIERS:
        raise ValueError(f"tier_evaluated must be one of {list(TIERS)}, got {tier_evaluated!r}")
    if isinstance(evaluated_check_ids, str) or not all(type(c) is str and c for c in evaluated_check_ids):
        raise ValueError("evaluated_check_ids must be a sequence of non-empty strings")
    evaluated = list(dict.fromkeys(evaluated_check_ids))
    ordered = sorted((_check_finding(f) for f in findings), key=_sort_key)

    counters: Dict[str, int] = {}
    entries: List[Dict[str, Any]] = []
    flagged: set = set()
    for finding in ordered:
        base = f"{finding.id}:{'+'.join(sorted(finding.parts)) if finding.parts else 'project'}"
        counters[base] = counters.get(base, 0) + 1
        body = finding.to_dict()
        entry: Dict[str, Any] = {
            "id": body.pop("id"),
            "finding_key": f"{base}:{counters[base]:03d}",
            "severity": body.pop("severity"),
            "resolution_mode": _resolution_mode(finding),
        }
        entry.update(body)
        entries.append(entry)
        family = _family(finding.id, evaluated)
        if family is not None:
            flagged.add(family)

    summary = {
        "blocker": sum(1 for f in ordered if f.severity == "blocker"),
        "advisory": sum(1 for f in ordered if f.severity == "advisory"),
        "unverified": sum(1 for f in ordered if f.severity == "unverified"),
        "pass": sum(1 for check_id in evaluated if check_id not in flagged),
    }
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "version": version,
        "tier_evaluated": tier_evaluated,
        "gate_passed": summary["blocker"] == 0,
        "evaluated_checks": evaluated,
        "summary": summary,
        "findings": entries,
    }
