from __future__ import annotations

from typing import Tuple

from mnx_core.checks_report import CheckerFn, CheckerSpec, register_checker

from .checks_function_fastener_rot import check_k0, check_k3, check_k9_rot
from .checks_keepout_pcb import check_k2, check_k2_io, check_k6
from .checks_play_assembly_sweep import check_k4, check_k5, check_k10_sweep
from .pipeline import register_pro_pipeline_hooks
from .synth import register_pro_synth_solvers

__all__ = ["PRO_CHECKERS", "register_pro_checkers", "register_pro_pipeline_hooks", "register_pro_synth_solvers"]

PRO_CHECKERS: Tuple[Tuple[str, CheckerFn], ...] = (
    ("K0", check_k0),
    ("K2", check_k2),
    ("K2-io", check_k2_io),
    ("K3", check_k3),
    ("K4", check_k4),
    ("K5", check_k5),
    ("K6", check_k6),
    ("K9-rot", check_k9_rot),
    ("K10-sweep", check_k10_sweep),
)


def register_pro_checkers() -> Tuple[CheckerSpec, ...]:
    specs = tuple(CheckerSpec(check_id=check_id, tier="pro", runner=runner) for check_id, runner in PRO_CHECKERS)
    for spec in specs:
        register_checker(spec.check_id, spec.tier, spec.runner, requires_manifest=spec.requires_manifest)
    return specs
