from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .audit_manifest import (
    VALID_PROCESSES,
    AuditContext,
    AuditManifestError,
    _native_envelope,
    _native_fab,
    build_audit_context_from_manifest,
    build_audit_context_from_native,
    load_audit_manifest,
)
from .checks_report import PRO_CHECK_IDS, CheckerSpec, assemble_checks_report
from .params_dag import VERSION_RE, CheckFinding, ParamsValidationError, check_k7, load_params_doc
from .section_render import VIEWS_DIR

__all__ = [
    "AUDIT_MANIFEST_NAME",
    "AuditInputError",
    "AuditTarget",
    "PROCESS_CHOICES",
    "REPORT_NAME",
    "check_out_dir",
    "default_out_dir",
    "detect_target",
    "pro_tier_findings",
    "run_audit",
]

AUDIT_MANIFEST_NAME = "audit_manifest.json"
REPORT_NAME = "checks_report.json"
PROCESS_CHOICES: Tuple[str, ...] = ("auto",) + tuple(sorted(VALID_PROCESSES))
GEOMETRY_SUFFIXES: Tuple[str, ...] = (".step", ".stp", ".stl", ".3mf")
DXF_SUFFIX = ".dxf"
SLUG_UNSAFE = re.compile(r"[^a-z0-9._-]+")
VERSION_PARTS = re.compile(r"v([0-9]+)(.*)\Z")
SLUG_MAX = 48
RULE_DOC = "monozukuri-next-audit/references/checks-k0-k12.md"
K7_ID = "K7"


class AuditInputError(ValueError):
    pass


@dataclass(frozen=True)
class AuditTarget:
    path: Path
    mode: str
    version: str
    context: AuditContext
    geometry: Optional[Path]
    params_doc: Optional[Mapping[str, Any]] = None
    parent_doc: Optional[Mapping[str, Any]] = None
    geometry_missing_reason: Optional[str] = None


def _is_inside(path: Path, root: Path) -> bool:
    candidate = Path(os.path.realpath(path))
    # 理由: realpath は大文字小文字をそろえないので、大文字小文字を区別しないファイルシステム（macOS の既定）でも同じフォルダと分かるよう、実在する祖先をファイルの同一性で比べる
    for ancestor in (candidate, *candidate.parents):
        try:
            if os.path.samefile(ancestor, root):
                return True
        except OSError:
            continue
    return False


def default_out_dir(target: Path, cache_dir: Path) -> Path:
    absolute = Path(os.path.realpath(target))
    name = absolute.stem if absolute.is_file() else absolute.name
    slug = SLUG_UNSAFE.sub("_", name.lower()).strip("_")[:SLUG_MAX] or "target"
    return Path(cache_dir) / "audits" / f"{slug}_{hashlib.sha256(str(absolute).encode('utf-8')).hexdigest()[:8]}"


def check_out_dir(target: Path, out_dir: Path) -> None:
    absolute = Path(os.path.realpath(target))
    root = absolute if absolute.is_dir() else absolute.parent
    for written in (Path(out_dir), Path(out_dir) / REPORT_NAME, Path(out_dir) / VIEWS_DIR):
        if _is_inside(written, root):
            raise AuditInputError(
                f"the output {written} is inside the audited folder {root}, which is never written: "
                "pass --out with a folder outside it"
            )


def _version_key(name: str) -> Tuple[int, str, str]:
    match = VERSION_PARTS.match(name)
    return (int(match.group(1)), match.group(2), name) if match else (-1, "", name)


def _read_json(path: Path, label: str) -> Dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuditInputError(f"{label} {path}: cannot read: {exc}") from None
    if not isinstance(doc, dict):
        raise AuditInputError(f"{label} {path}: must be a JSON object")
    return doc


def _is_native(target: Path) -> bool:
    return target.is_dir() and ((target / "project.json").is_file() or any((target / "params").glob("*.json")))


def _detect_native(target: Path, version: Optional[str], process: str) -> AuditTarget:
    versions = sorted((p.stem for p in (target / "params").glob("*.json") if VERSION_RE.match(p.stem)), key=_version_key)
    if not versions:
        raise AuditInputError(f"{target}: no params/vNN.json found in this project")
    chosen = version or versions[-1]
    if chosen not in versions:
        raise AuditInputError(f"{target}: params/{chosen}.json not found (have {versions})")
    try:
        params_doc = load_params_doc(target / "params" / f"{chosen}.json")
    except ParamsValidationError as exc:
        raise AuditInputError(f"params/{chosen}.json: {exc}") from None
    parent_doc: Optional[Dict[str, Any]] = None
    parents = params_doc.get("parents") or []
    if parents and (target / "params" / f"{parents[0]}.json").is_file():
        parent_doc = _read_json(target / "params" / f"{parents[0]}.json", "parent params")
    project_path = target / "project.json"
    project_doc = _read_json(project_path, "project") if project_path.is_file() else {}
    if process != "auto":
        project_doc = {**project_doc, "processes": [process]}
    spec_path = target / "design" / f"spec_{chosen}.json"
    spec_doc = _read_json(spec_path, "spec") if spec_path.is_file() else None
    merged_manifest = target / "out" / chosen / AUDIT_MANIFEST_NAME
    try:
        if merged_manifest.is_file():
            doc = load_audit_manifest(merged_manifest)
            if process != "auto":
                raw_parts = doc.get("parts")
                updated_parts = (
                    {
                        k: ({**v, "process": process} if isinstance(v, Mapping) and v.get("role", "manufactured") == "manufactured" else v)
                        for k, v in raw_parts.items()
                    }
                    if isinstance(raw_parts, Mapping)
                    else raw_parts
                )
                fab, _ = _native_fab(params_doc, None)
                envelope, _ = _native_envelope(fab, [process])
                doc = {**doc, "default_process": process, "parts": updated_parts, "envelope_mm": envelope}
            base_context = build_audit_context_from_manifest(doc)
            datums = spec_doc.get("datums", {}) if isinstance(spec_doc, Mapping) else {}
            datum_root = (
                datums.get("root")
                if isinstance(datums, Mapping) and isinstance(datums.get("root"), str) and datums.get("root").strip()
                else None
            )
            context = dataclasses.replace(base_context, source_mode="native", datum_root=datum_root)
        else:
            context = build_audit_context_from_native(project_doc, params_doc, spec_doc)
    except AuditManifestError as exc:
        raise AuditInputError(f"{target}: {exc}") from None
    # 理由: 新規設計パイプライン（#9）が書き出す組立 STEP の場所（全体仕様書 §7-2 の out/vNN/mfg/step/assembly_vNN.step）。部品別 STEP も同じフォルダにあるので、フォルダごと読むと同じ形が 2 回入る
    geometry = target / "out" / chosen / "mfg" / "step" / f"assembly_{chosen}.step"
    return AuditTarget(
        path=target, mode="native", version=chosen, context=context,
        geometry=geometry if geometry.is_file() else None, params_doc=params_doc, parent_doc=parent_doc,
        geometry_missing_reason=None if geometry.is_file() else "native_assembly_step_not_found",
    )


def _only_dxf(target: Path) -> bool:
    if target.is_file():
        return target.suffix.lower() == DXF_SUFFIX
    files = [p for p in target.iterdir() if p.is_file()]
    return any(p.suffix.lower() == DXF_SUFFIX for p in files) and not any(
        p.suffix.lower() in GEOMETRY_SUFFIXES for p in files
    )


def _detect_standard(target: Path, manifest: Optional[Path], version: Optional[str], process: str) -> AuditTarget:
    if manifest is None and target.is_dir() and (target / AUDIT_MANIFEST_NAME).is_file():
        manifest = target / AUDIT_MANIFEST_NAME
    try:
        doc = load_audit_manifest(manifest) if manifest is not None else {"schema_version": 1}
        if version is not None:
            doc = {**doc, "version": version}
        if process != "auto":
            doc = {**doc, "default_process": process}
        context = build_audit_context_from_manifest(doc)
    except AuditManifestError as exc:
        raise AuditInputError(f"{manifest}: {exc}") from None
    if _only_dxf(target):
        return AuditTarget(path=target, mode="standard", version=context.version, context=context, geometry=None,
                           geometry_missing_reason="dxf_only_input")
    return AuditTarget(path=target, mode="standard", version=context.version, context=context, geometry=target)


def detect_target(
    target: Path, *, manifest: Optional[Path] = None, version: Optional[str] = None, process: str = "auto"
) -> AuditTarget:
    target = Path(target)
    if not target.exists():
        raise AuditInputError(f"{target}: not found")
    if process not in PROCESS_CHOICES:
        raise AuditInputError(f"process must be one of {list(PROCESS_CHOICES)}, got {process!r}")
    if version is not None and not VERSION_RE.match(version):
        raise AuditInputError(f"version must match {VERSION_RE.pattern}, got {version!r}")
    if manifest is not None and not Path(manifest).is_file():
        raise AuditInputError(f"{manifest}: manifest not found")
    if _is_native(target):
        if manifest is not None:
            raise AuditInputError(
                f"{target} is a monozukuri-next project, which is audited from design/spec_vNN.json: drop --manifest, "
                "or pass the exported STEP file or folder as the target"
            )
        return _detect_native(target, version, process)
    return _detect_standard(target, Path(manifest) if manifest is not None else None, version, process)


def _unverified(check_id: str, reason: str, action: str) -> CheckFinding:
    return CheckFinding(
        id=check_id, severity="unverified", parts=(), measured={"reason": reason},
        rule={"source": f"{RULE_DOC}#{check_id}", "limit": "the check needs this input to run"},
        suggested_action=action,
    )


def pro_tier_findings() -> List[CheckFinding]:
    return [
        _unverified(cid, "pro_tier_required", "Run with the Pro tier (mnx_pro) to evaluate this check.")
        for cid in PRO_CHECK_IDS
    ]


def run_audit(
    audit: AuditTarget,
    checkers: Sequence[CheckerSpec],
    out_dir: Path,
    *,
    tier: str,
    use_chromium: bool = True,
) -> Dict[str, Any]:
    from .geometry_io import GeometryError, load_assembly
    from .section_render import attach_auto_sections

    findings: List[CheckFinding] = []
    evaluated: List[str] = []
    if audit.mode == "native":
        evaluated.append(K7_ID)
        findings.extend(check_k7(audit.params_doc, audit.parent_doc, require_parent_when_declared=True))
    if tier == "free":
        findings.extend(pro_tier_findings())
        evaluated.extend(PRO_CHECK_IDS)
    evaluated.extend(spec.check_id for spec in checkers)
    assembly = None
    if audit.geometry is None:
        reason = audit.geometry_missing_reason or "geometry_not_found"
        findings.extend(_unverified(spec.check_id, reason, "Export the 3D model (STEP / STL) and audit it.")
                        for spec in checkers)
    else:
        try:
            assembly = load_assembly(audit.geometry, audit.context)
        except GeometryError as exc:
            raise AuditInputError(str(exc)) from None
        for spec in checkers:
            findings.extend(spec.runner(assembly, audit.context))
        findings = list(attach_auto_sections(findings, assembly, out_dir, use_chromium=use_chromium))
    report = assemble_checks_report(audit.version, findings, evaluated, tier_evaluated=tier)
    report["target"] = {"mode": audit.mode, "path": os.path.realpath(audit.path)}
    if assembly is not None and assembly.warnings:
        report["load_warnings"] = list(assembly.warnings)
    return report
