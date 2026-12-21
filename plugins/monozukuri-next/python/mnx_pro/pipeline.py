from __future__ import annotations

from mnx_core.pipeline import register_pro_exporter

__all__ = ["register_pro_pipeline_hooks"]


def register_pro_pipeline_hooks() -> None:
    from . import register_pro_checkers
    from .cad import export_pro_formats

    register_pro_checkers()
    register_pro_exporter(export_pro_formats)
