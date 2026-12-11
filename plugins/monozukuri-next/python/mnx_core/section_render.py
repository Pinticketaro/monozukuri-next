from __future__ import annotations

import dataclasses
import importlib.util
import math
import os
import re
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple
from xml.sax.saxutils import escape

from .checks_report import CheckFinding

if TYPE_CHECKING:
    from .geometry_io import LoadedAssembly, LoadedPart

__all__ = ["SECTION_PLANES", "VIEWS_DIR", "attach_auto_sections", "render_section_svg"]

Vec3 = Tuple[float, float, float]

CANVAS_PX = 640
SECTION_SEVERITIES = frozenset({"blocker", "advisory"})
VIEWS_DIR = "views"
# 理由: 仕様書 §2-10 (2)。平面の名前、法線の軸、(u, v) を取り出す固定の 4×4 変換（行列式は +1 で、u・v・法線が右手系）
SECTION_PLANES: Mapping[str, Tuple[int, Tuple[Tuple[float, ...], ...]]] = {
    "YZ": (0, ((0.0, 1.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0), (1.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))),
    "XZ": (1, ((1.0, 0.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0), (0.0, -1.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))),
    "XY": (2, ((1.0, 0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0), (0.0, 0.0, 0.0, 1.0))),
}
NORMAL_TO_PLANE = {"X": "YZ", "Y": "XZ", "Z": "XY"}
# 理由: 対象の箱の厚みが同じとき、正面図（XZ）・右側面図（YZ）・平面図（XY）の順に選ぶ。製図の第三角法で最初に描く順
PLANE_TIE_ORDER = ("XZ", "YZ", "XY")
# 理由: 仕様書 §2-10 (4)。対象のスパンの 2.5 倍を見せ、最小 20 mm・最大 400 mm に収める
ZOOM_FACTOR = 2.5
VIEW_MIN_MM = 20.0
VIEW_MAX_MM = 400.0
COLOR_PRIMARY = "#dc2626"
COLOR_SECONDARY = "#2563eb"
COLOR_OTHER_TARGET = "#d97706"
COLOR_CONTEXT_FILL = "#94a3b8"
COLOR_CONTEXT_LINE = "#64748b"
HEADER_MAX_VALUES = 3
NUMBER_DIGITS = 6
ATTR_ENTITIES = {'"': "&quot;"}
FILE_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
SECTION_FILE_GLOBS = ("section_*.png", "section_*.svg")


def _plane_for(finding: CheckFinding, box: Optional[Tuple[Vec3, Vec3]]) -> str:
    explicit = finding.measured.get("section_plane")
    if isinstance(explicit, str) and explicit.upper() in NORMAL_TO_PLANE:
        return NORMAL_TO_PLANE[explicit.upper()]
    if box is None:
        return PLANE_TIE_ORDER[0]
    lo, hi = box
    extent = [hi[i] - lo[i] for i in range(3)]
    return min(PLANE_TIE_ORDER, key=lambda name: (extent[SECTION_PLANES[name][0]], PLANE_TIE_ORDER.index(name)))


def _target_box(parts: Sequence["LoadedPart"]) -> Optional[Tuple[Vec3, Vec3]]:
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0].aabb_min_mm, parts[0].aabb_max_mm
    a, b = parts[0], parts[1]
    lo: List[float] = []
    hi: List[float] = []
    for i in range(3):
        inner_lo = max(a.aabb_min_mm[i], b.aabb_min_mm[i])
        inner_hi = min(a.aabb_max_mm[i], b.aabb_max_mm[i])
        lo.append(min(inner_lo, inner_hi))
        hi.append(max(inner_lo, inner_hi))
    return (lo[0], lo[1], lo[2]), (hi[0], hi[1], hi[2])


def _loops(mesh: Any, origin: Vec3, plane: str) -> List[List[Tuple[float, float]]]:
    import numpy as np

    axis, matrix = SECTION_PLANES[plane]
    normal = [0.0, 0.0, 0.0]
    normal[axis] = 1.0
    sec = mesh.section(plane_origin=list(origin), plane_normal=normal)
    if sec is None:
        return []
    path2d, _ = sec.to_2D(to_2D=np.array(matrix))
    loops: List[List[Tuple[float, float]]] = []
    for poly in path2d.polygons_closed:
        if poly is None or poly.is_empty:
            continue
        loops.append([(float(u), float(v)) for u, v in poly.exterior.coords])
    return loops


def _num(value: float) -> str:
    text = f"{value:.{NUMBER_DIGITS}f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _path_d(loops: Sequence[Sequence[Tuple[float, float]]]) -> str:
    parts: List[str] = []
    for loop in loops:
        pts = " L ".join(f"{_num(u)} {_num(-v)}" for u, v in loop)
        parts.append(f"M {pts} Z")
    return " ".join(parts)


def _nice_length(view_mm: float) -> float:
    target = view_mm / 4.0
    exponent = math.floor(math.log10(target))
    best = 10.0 ** exponent
    for step in (1.0, 2.0, 5.0, 10.0):
        if step * 10.0 ** exponent <= target:
            best = step * 10.0 ** exponent
    return best


def _header(finding: CheckFinding, plane: str, location: Vec3) -> str:
    values: List[str] = []
    for key, value in finding.measured.items():
        if len(values) >= HEADER_MAX_VALUES:
            break
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append(f"{key}={_num(float(value))}")
    loc = ", ".join(_num(c) for c in location)
    return f"{finding.id} {finding.severity} | {plane} @ ({loc}) | " + " ".join(values)


def render_section_svg(finding: CheckFinding, assembly: "LoadedAssembly") -> str:
    if finding.location_mm is None:
        raise ValueError(f"{finding.id}: a section needs location_mm")
    x, y, z = (float(c) for c in finding.location_mm)
    location: Vec3 = (x, y, z)
    targets = [assembly.part_map[k] for k in finding.parts if k in assembly.part_map]
    box = _target_box(targets)
    plane = _plane_for(finding, box)
    axis, _ = SECTION_PLANES[plane]
    in_plane = [i for i in range(3) if i != axis]
    span = 0.0 if box is None else max(box[1][i] - box[0][i] for i in in_plane)
    view = min(max(ZOOM_FACTOR * span, VIEW_MIN_MM), VIEW_MAX_MM)
    u_loc, v_loc = location[in_plane[0]], location[in_plane[1]]
    colors: Dict[str, Tuple[str, str, str, str]] = {}
    for index, key in enumerate(finding.parts):
        color = (COLOR_PRIMARY, COLOR_SECONDARY)[index] if index < 2 else COLOR_OTHER_TARGET
        colors.setdefault(key, (color, color, "0.35", "1.5"))
    layers: List[str] = []
    ordered = sorted(assembly.parts, key=lambda p: (p.part_key in colors, p.part_key))
    for part in ordered:
        if part.trimesh_mesh is None:
            continue
        loops = _loops(part.trimesh_mesh, location, plane)
        if not loops:
            continue
        fill, line, opacity, width = colors.get(part.part_key, (COLOR_CONTEXT_FILL, COLOR_CONTEXT_LINE, "0.18", "0.75"))
        layers.append(
            f'<path data-part="{escape(part.part_key, ATTR_ENTITIES)}" d="{_path_d(loops)}" fill="{fill}" '
            f'fill-opacity="{opacity}" fill-rule="evenodd" stroke="{line}" stroke-width="{width}" '
            'vector-effect="non-scaling-stroke" />'
        )
    half = view / 2.0
    view_box = f"{_num(u_loc - half)} {_num(-v_loc - half)} {_num(view)} {_num(view)}"
    bar_mm = _nice_length(view)
    bar_px = bar_mm / view * CANVAS_PX
    c = CANVAS_PX / 2.0
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{CANVAS_PX}" height="{CANVAS_PX}" '
        f'viewBox="0 0 {CANVAS_PX} {CANVAS_PX}" data-plane="{plane}">',
        f'<rect width="{CANVAS_PX}" height="{CANVAS_PX}" fill="#ffffff" />',
        f'<svg x="0" y="0" width="{CANVAS_PX}" height="{CANVAS_PX}" viewBox="{view_box}" '
        'preserveAspectRatio="xMidYMid meet">',
        *layers,
        "</svg>",
        f'<g stroke="#111827" stroke-width="1"><line x1="{c - 14}" y1="{c}" x2="{c + 14}" y2="{c}" />'
        f'<line x1="{c}" y1="{c - 14}" x2="{c}" y2="{c + 14}" /></g>',
        f'<rect width="{CANVAS_PX}" height="32" fill="#ffffff" fill-opacity="0.85" />',
        f'<text x="12" y="22" font-family="sans-serif" font-size="13" fill="#111827">'
        f"{escape(_header(finding, plane, location))}</text>",
        f'<g data-scale-mm="{_num(bar_mm)}"><line x1="16" y1="{CANVAS_PX - 20}" x2="{_num(16 + bar_px)}" '
        f'y2="{CANVAS_PX - 20}" stroke="#111827" stroke-width="3" />'
        f'<text x="16" y="{CANVAS_PX - 28}" font-family="sans-serif" font-size="12" fill="#111827">'
        f"{_num(bar_mm)} mm</text></g>",
        "</svg>",
    ])


def _browsers_dir() -> Optional[Path]:
    from .env_setup import resolve_env_paths

    try:
        return resolve_env_paths().browsers_dir
    except Exception:
        return None


def _chromium_ready(browsers_dir: Optional[Path]) -> bool:
    if browsers_dir is None or not browsers_dir.is_dir():
        return False
    if importlib.util.find_spec("playwright") is None:
        return False
    return any(p.is_dir() and p.name.startswith("chromium") for p in browsers_dir.iterdir())


def _rasterize(jobs: Sequence[Tuple[str, Path]], browsers_dir: Path) -> List[str]:
    blocked: List[str] = []
    previous = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_dir)
    try:
        from playwright.sync_api import sync_playwright

        def _route(route: Any) -> None:
            url = route.request.url
            if url.startswith("data:") or url.startswith("about:"):
                route.continue_()
            else:
                blocked.append(url)
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": CANVAS_PX, "height": CANVAS_PX}, device_scale_factor=1)
                page.route("**/*", _route)
                for svg, png_path in jobs:
                    page.set_content(
                        '<!DOCTYPE html><html><head><meta charset="utf-8"><style>html,body{margin:0;padding:0;'
                        f'overflow:hidden;background:#fff}}svg{{display:block}}</style></head><body>{svg}</body></html>'
                    )
                    png_path.write_bytes(page.screenshot(type="png", clip={
                        "x": 0, "y": 0, "width": CANVAS_PX, "height": CANVAS_PX}))
            finally:
                browser.close()
    finally:
        if previous is None:
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
        else:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = previous
    return blocked


def attach_auto_sections(
    findings: Sequence[CheckFinding],
    assembly: "LoadedAssembly",
    out_dir: Path,
    *,
    use_chromium: bool = True,
) -> Tuple[CheckFinding, ...]:
    views = Path(out_dir) / VIEWS_DIR
    # 理由: 同じ出力先へ監査をやり直したとき、前の回の断面（消えた所見の連番や、PNG と SVG の両方）が残ると、今の所見と取り違えるため
    if views.is_dir():
        for pattern in SECTION_FILE_GLOBS:
            for stale in views.glob(pattern):
                stale.unlink()
    browsers_dir = _browsers_dir() if use_chromium else None
    as_png = use_chromium and _chromium_ready(browsers_dir)
    counters: Dict[str, int] = {}
    rendered: List[Tuple[int, str, str]] = []
    for index, finding in enumerate(findings):
        if finding.location_mm is None or finding.severity not in SECTION_SEVERITIES:
            continue
        safe_id = FILE_NAME_UNSAFE.sub("_", finding.id)
        counters[safe_id] = counters.get(safe_id, 0) + 1
        stem = f"section_{safe_id}_{counters[safe_id]:03d}"
        rendered.append((index, stem, render_section_svg(finding, assembly)))
    if not rendered:
        return tuple(findings)
    views.mkdir(parents=True, exist_ok=True)
    suffix = ".svg"
    if as_png and browsers_dir is not None:
        try:
            _rasterize([(svg, views / f"{stem}.png") for _, stem, svg in rendered], browsers_dir)
            suffix = ".png"
        except Exception as exc:
            for _, stem, _svg in rendered:
                (views / f"{stem}.png").unlink(missing_ok=True)
            warnings.warn(f"Chromium could not rasterize the sections, saved SVG instead: {exc}", RuntimeWarning,
                          stacklevel=2)
    if suffix == ".svg":
        for _, stem, svg in rendered:
            (views / f"{stem}.svg").write_text(svg, encoding="utf-8")
    out = list(findings)
    for index, stem, _ in rendered:
        out[index] = dataclasses.replace(out[index], auto_section=f"views/{stem}{suffix}")
    return tuple(out)
