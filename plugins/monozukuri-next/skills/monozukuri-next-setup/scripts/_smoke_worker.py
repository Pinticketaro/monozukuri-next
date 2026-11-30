#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.server
import importlib
import importlib.metadata
import json
import math
import os
import platform
import posixpath
import socketserver
import struct
import sys
import tempfile
import threading
import urllib.parse
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

THEORETICAL_VOLUME_MM3 = (
    (20.0 * 15.0 * 10.0)
    - (math.pi * (2.0 ** 2) * 10.0)
    - (10.0 * (1.0 - math.pi / 4.0))
    - (0.5 * (0.5 ** 2) * 20.0)
)
VOLUME_TOL_MM3 = 0.05
UNIT_BBOX_TOL_MM = 0.05
MANIFOLD_VOL_REF_MM3 = 500.0
MANIFOLD_VOL_TOL_MM3 = 1e-3

BG_RGB = (248, 250, 252)
BG_DIFF_THRESHOLD = 16
MIN_FG_RATIO = 0.05
MAX_FG_RATIO = 0.80
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

REQUIRED_PIP_PACKAGES: Tuple[str, ...] = (
    "build123d",
    "manifold3d",
    "trimesh",
    "shapely",
    "networkx",
    "numpy",
    "scipy",
    "pypdf",
    "playwright",
    "ezdxf",
    "lxml",
)

REQUIRED_IMPORT_MODULES: Tuple[str, ...] = (
    "build123d",
    "OCP",
    "manifold3d",
    "trimesh",
    "shapely",
    "networkx",
    "numpy",
    "scipy",
    "pypdf",
    "playwright",
    "ezdxf",
    "lxml",
)


def verify_volume_mm3(actual_vol: float) -> Tuple[bool, str]:
    if not math.isfinite(actual_vol):
        return False, f"non-finite volume: {actual_vol!r}"
    diff = abs(actual_vol - THEORETICAL_VOLUME_MM3)
    if diff > VOLUME_TOL_MM3:
        return (
            False,
            f"volume {actual_vol:.6f} mm^3 deviates from theoretical "
            f"{THEORETICAL_VOLUME_MM3:.6f} mm^3 by {diff:.6f} > {VOLUME_TOL_MM3}",
        )
    return True, ""


def verify_unit_extents(
    extents_map: Dict[str, Sequence[float]],
    tol_mm: float = UNIT_BBOX_TOL_MM,
) -> Tuple[bool, str]:
    expected_3d = (20.0, 15.0, 10.0)
    expected_2d = (20.0, 15.0)
    for fmt in ("step", "3mf", "stl", "glb"):
        vals = extents_map.get(fmt)
        if vals is None or len(vals) != 3:
            return False, f"missing 3D extents for format {fmt!r}: {vals!r}"
        for axis_idx, (actual, ref) in enumerate(zip(vals, expected_3d)):
            if not math.isfinite(actual) or abs(actual - ref) > tol_mm:
                return (
                    False,
                    f"{fmt} axis[{axis_idx}] extent {actual:.6f} mm != expected {ref:.2f} mm (tol={tol_mm})",
                )
    dxf_vals = extents_map.get("dxf")
    if dxf_vals is None or len(dxf_vals) != 2:
        return False, f"missing 2D extents for 'dxf': {dxf_vals!r}"
    for axis_idx, (actual, ref) in enumerate(zip(dxf_vals, expected_2d)):
        if not math.isfinite(actual) or abs(actual - ref) > tol_mm:
            return (
                False,
                f"dxf axis[{axis_idx}] extent {actual:.6f} mm != expected {ref:.2f} mm (tol={tol_mm})",
            )
    return True, ""


def verify_manifold_volume(inter_vol: float) -> Tuple[bool, str]:
    if not math.isfinite(inter_vol) or abs(inter_vol - MANIFOLD_VOL_REF_MM3) > MANIFOLD_VOL_TOL_MM3:
        return (
            False,
            f"manifold3d intersection volume {inter_vol!r} != {MANIFOLD_VOL_REF_MM3} +/- {MANIFOLD_VOL_TOL_MM3}",
        )
    return True, ""


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def verify_rendered_png_bytes(
    png_bytes: bytes,
    expected_size: Tuple[int, int] = (256, 256),
) -> Tuple[bool, str, float]:
    if len(png_bytes) <= 200 or not png_bytes.startswith(PNG_MAGIC):
        return False, "invalid PNG header or byte length <= 200", 0.0

    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    interlace = 0
    saw_ihdr = False
    idat_parts: List[bytes] = []

    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        pos += 8
        if pos + length + 4 > len(png_bytes):
            return False, "truncated PNG chunk", 0.0
        chunk_data = png_bytes[pos : pos + length]
        pos += length + 4

        if ctype == b"IHDR":
            if length != 13:
                return False, "invalid IHDR length", 0.0
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            saw_ihdr = True
        elif ctype == b"IDAT":
            idat_parts.append(chunk_data)
        elif ctype == b"IEND":
            break

    if not saw_ihdr or (width, height) != expected_size:
        return False, f"unexpected PNG dimensions {(width, height)} != {expected_size}", 0.0
    if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
        return (
            False,
            f"unsupported PNG format (bit_depth={bit_depth}, color_type={color_type}, interlace={interlace})",
            0.0,
        )

    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    try:
        raw = zlib.decompress(b"".join(idat_parts))
    except zlib.error as exc:
        return False, f"PNG zlib decompression error: {exc}", 0.0

    expected_raw_len = height * (1 + stride)
    if len(raw) != expected_raw_len:
        return False, f"unexpected decompressed PNG size {len(raw)} != {expected_raw_len}", 0.0

    prev_row = bytearray(stride)
    cur_row = bytearray(stride)
    non_bg = 0
    unique_rgb: Set[Tuple[int, int, int]] = set()
    offset = 0

    for _y in range(height):
        ftype = raw[offset]
        offset += 1
        scan = raw[offset : offset + stride]
        offset += stride

        if ftype == 0:
            cur_row[:] = scan
        elif ftype == 1:
            for i in range(stride):
                a = cur_row[i - bpp] if i >= bpp else 0
                cur_row[i] = (scan[i] + a) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                cur_row[i] = (scan[i] + prev_row[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = cur_row[i - bpp] if i >= bpp else 0
                b = prev_row[i]
                cur_row[i] = (scan[i] + ((a + b) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = cur_row[i - bpp] if i >= bpp else 0
                b = prev_row[i]
                c = prev_row[i - bpp] if i >= bpp else 0
                cur_row[i] = (scan[i] + _paeth_predictor(a, b, c)) & 0xFF
        else:
            return False, f"unknown PNG scanline filter {ftype}", 0.0

        for px in range(0, stride, bpp):
            r, g, b = cur_row[px], cur_row[px + 1], cur_row[px + 2]
            if len(unique_rgb) < 4:
                unique_rgb.add((r, g, b))
            if (
                abs(r - BG_RGB[0]) > BG_DIFF_THRESHOLD
                or abs(g - BG_RGB[1]) > BG_DIFF_THRESHOLD
                or abs(b - BG_RGB[2]) > BG_DIFF_THRESHOLD
            ):
                non_bg += 1

        prev_row, cur_row = cur_row, prev_row

    total_px = width * height
    fg_ratio = non_bg / float(total_px)
    if len(unique_rgb) < 2:
        return False, f"solid single-color frame detected (fg_ratio={fg_ratio:.4f})", fg_ratio
    if not (MIN_FG_RATIO <= fg_ratio <= MAX_FG_RATIO):
        return (
            False,
            f"foreground pixel ratio {fg_ratio:.4f} outside [{MIN_FG_RATIO:.2f}, {MAX_FG_RATIO:.2f}]",
            fg_ratio,
        )
    return True, "", fg_ratio


def _build_viewer_html() -> str:
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>html,body{margin:0;padding:0;overflow:hidden;background:#f8fafc;}</style>
<script type="importmap">
{
  "imports": {
    "three": "/vendor/three/build/three.module.min.js",
    "three/addons/": "/vendor/three/examples/jsm/"
  }
}
</script>
</head>
<body>
<script type="module">
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';

async function main() {
  try {
    const renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true });
    renderer.toneMapping = THREE.NoToneMapping;
    renderer.setPixelRatio(1);
    renderer.setSize(256, 256, false);
    document.body.appendChild(renderer.domElement);

    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0xf8fafc);

    const loader = new GLTFLoader();
    const gltf = await loader.loadAsync('/smoke.glb');
    let meshes = 0;
    let vertices = 0;
    const mat = new THREE.MeshLambertMaterial({ color: 0x1d4ed8 });
    gltf.scene.traverse((obj) => {
      if (obj.isMesh && obj.geometry) {
        meshes += 1;
        const pos = obj.geometry.attributes.position;
        if (pos) vertices += pos.count;
        obj.material = mat;
      }
    });
    scene.add(gltf.scene);

    const box = new THREE.Box3().setFromObject(gltf.scene);
    const sphere = new THREE.Sphere();
    box.getBoundingSphere(sphere);
    const r = Math.max(sphere.radius, 1e-3);
    const dist = (r / Math.sin(22.5 * Math.PI / 180.0)) * 1.25;
    const dir = new THREE.Vector3(1, -1, 1).normalize();

    const camera = new THREE.PerspectiveCamera(45, 1.0, 0.1, dist * 10.0);
    camera.up.set(0, 0, 1);
    camera.position.copy(sphere.center).addScaledVector(dir, dist);
    camera.lookAt(sphere.center);

    scene.add(new THREE.AmbientLight(0xffffff, 0.6));
    const dLight = new THREE.DirectionalLight(0xffffff, 0.8);
    dLight.position.copy(camera.position);
    dLight.target.position.copy(sphere.center);
    scene.add(dLight);
    scene.add(dLight.target);

    renderer.render(scene, camera);
    const gl = renderer.getContext();
    const glErr = gl.getError();
    window.__mnxSmokeResult = {
      ok: meshes >= 1 && vertices > 0 && glErr === gl.NO_ERROR,
      meshes,
      vertices,
      glErr
    };
  } catch (err) {
    window.__mnxSmokeResult = { ok: false, error: String(err) };
  }
}
main();
</script>
</body>
</html>
"""


class _SmokeHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _make_handler(html_bytes: bytes, glb_path: Path, threejs_dir: Path) -> type:
    three_root = threejs_dir.resolve()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path).path
            if parsed in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", html_bytes)
                return
            if parsed == "/smoke.glb":
                self._send(200, "model/gltf-binary", glb_path.read_bytes())
                return
            if parsed.startswith("/vendor/three/"):
                rel = posixpath.normpath(parsed[len("/vendor/three/") :]).lstrip("/")
                cand = (three_root / rel).resolve()
                if cand != three_root and str(cand).startswith(str(three_root) + os.sep) and cand.is_file():
                    ctype = "text/javascript; charset=utf-8" if cand.suffix == ".js" else "text/plain"
                    self._send(200, ctype, cand.read_bytes())
                    return
            self._send(404, "text/plain", b"not found")

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def _run_headless_chromium_smoke(
    glb_path: Path,
    threejs_dir: Path,
    allow_swiftshader: bool,
) -> Tuple[bool, Optional[str]]:
    from playwright.sync_api import sync_playwright

    html_bytes = _build_viewer_html().encode("utf-8")
    handler_cls = _make_handler(html_bytes, glb_path, threejs_dir)
    server = _SmokeHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    launch_args: List[str] = []
    if allow_swiftshader:
        launch_args = [
            "--use-gl=angle",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
            "--enable-webgl",
            "--ignore-gpu-blocklist",
        ]

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=launch_args, timeout=30000)
            try:
                page = browser.new_page(viewport={"width": 256, "height": 256})
                page.route(
                    "**/*",
                    lambda route: (
                        route.continue_()
                        if route.request.url.startswith(base_url + "/") or route.request.url == base_url
                        else route.abort()
                    ),
                )
                page.goto(f"{base_url}/index.html", wait_until="load", timeout=30000)
                page.wait_for_function("() => window.__mnxSmokeResult !== undefined", timeout=30000)
                js_res = page.evaluate("() => window.__mnxSmokeResult")
                if not isinstance(js_res, dict) or js_res.get("ok") is not True:
                    return False, f"WebGL JS check failed: {js_res}"
                png_bytes = page.screenshot(type="png", timeout=30000)
            finally:
                browser.close()
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        server.shutdown()
        server.server_close()

    ok_png, png_err, _fg_ratio = verify_rendered_png_bytes(png_bytes)
    if not ok_png:
        return False, f"PNG pixel check failed: {png_err}"
    return True, None


def run_smoke(
    threejs_dir: Path,
    work_dir: Path,
    skip_chromium: bool = False,
    allow_swiftshader: bool = False,
) -> Dict[str, object]:
    if sys.version_info[:2] != (3, 13):
        raise RuntimeError(f"expected Python 3.13, got {sys.version}")

    for mod_name in REQUIRED_IMPORT_MODULES:
        importlib.import_module(mod_name)

    pkg_versions: Dict[str, str] = {}
    for pkg in REQUIRED_PIP_PACKAGES:
        pkg_versions[pkg] = importlib.metadata.version(pkg)

    ocp_version = ""
    for ocp_dist in ("cadquery-ocp-novtk", "cadquery-ocp"):
        try:
            ocp_version = importlib.metadata.version(ocp_dist)
            break
        except importlib.metadata.PackageNotFoundError:
            continue
    if not ocp_version:
        ocp_mod = importlib.import_module("OCP")
        ocp_version = str(getattr(ocp_mod, "__version__", "unknown"))

    import ezdxf
    import ezdxf.bbox
    import manifold3d
    import trimesh
    from build123d import (
        Align,
        Box,
        Cylinder,
        ExportDXF,
        Location,
        Mesher,
        Plane,
        RigidJoint,
        Unit,
        chamfer,
        export_step,
        export_stl,
        fillet,
        import_step,
        section,
    )

    part = Box(20.0, 15.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
    v_edges = [
        e
        for e in part.edges()
        if abs(e.center().X - (-10.0)) < 1e-4
        and abs(e.center().Y - (-7.5)) < 1e-4
        and abs(e.center().Z - 5.0) < 1e-4
    ]
    if len(v_edges) != 1:
        raise RuntimeError(f"expected 1 vertical target edge for fillet, got {len(v_edges)}")
    part = fillet(v_edges[0], radius=1.0)

    top_edges = [
        e
        for e in part.edges()
        if abs(e.center().X - 0.0) < 1e-4
        and abs(e.center().Y - 7.5) < 1e-4
        and abs(e.center().Z - 10.0) < 1e-4
    ]
    if len(top_edges) != 1:
        raise RuntimeError(f"expected 1 top target edge for chamfer, got {len(top_edges)}")
    part = chamfer(top_edges[0], length=0.5)

    part = part - Cylinder(
        radius=2.0,
        height=10.0,
        align=(Align.CENTER, Align.CENTER, Align.MIN),
    )
    RigidJoint("mount", to_part=part, joint_location=Location((0.0, 0.0, 10.0)))

    if not bool(part.is_valid):
        raise RuntimeError("build123d smoke solid is_valid == False")
    if "mount" not in part.joints:
        raise RuntimeError("RigidJoint 'mount' missing on smoke solid")

    ok_vol, vol_err = verify_volume_mm3(float(part.volume))
    if not ok_vol:
        raise RuntimeError(vol_err)

    step_path = work_dir / "smoke.step"
    stl_path = work_dir / "smoke.stl"
    threemf_path = work_dir / "smoke.3mf"
    dxf_path = work_dir / "smoke.dxf"
    glb_path = work_dir / "smoke.glb"

    export_step(part, str(step_path))
    export_stl(part, str(stl_path))
    mesher = Mesher()
    mesher.add_shape(part)
    mesher.write(str(threemf_path))

    sec = section(part, Plane.XY.offset(5.0))
    dxf_exporter = ExportDXF(unit=Unit.MM)
    dxf_exporter.add_shape(sec)
    dxf_exporter.write(str(dxf_path))

    stl_mesh = trimesh.load(str(stl_path), force="mesh")
    stl_mesh.export(str(glb_path), file_type="glb")

    for exported in (step_path, stl_path, threemf_path, dxf_path, glb_path):
        if not exported.is_file() or exported.stat().st_size == 0:
            raise RuntimeError(f"exported file missing or empty: {exported}")

    re_step = import_step(str(step_path))
    step_size = re_step.bounding_box().size
    re_3mf = trimesh.load(str(threemf_path))
    re_glb = trimesh.load(str(glb_path))
    dxf_doc = ezdxf.readfile(str(dxf_path))
    dxf_bbox = ezdxf.bbox.extents(dxf_doc.modelspace())

    extents_map: Dict[str, Sequence[float]] = {
        "step": (float(step_size.X), float(step_size.Y), float(step_size.Z)),
        "stl": tuple(float(v) for v in stl_mesh.extents),
        "3mf": tuple(float(v) for v in re_3mf.extents),
        "glb": tuple(float(v) for v in re_glb.extents),
        "dxf": (float(dxf_bbox.size.x), float(dxf_bbox.size.y)),
    }
    ok_units, unit_err = verify_unit_extents(extents_map)
    if not ok_units:
        raise RuntimeError(unit_err)

    c1 = manifold3d.Manifold.cube([10.0, 10.0, 10.0])
    c2 = manifold3d.Manifold.cube([10.0, 10.0, 10.0]).translate([5.0, 0.0, 0.0])
    ok_man, man_err = verify_manifold_volume(float((c1 ^ c2).volume()))
    if not ok_man:
        raise RuntimeError(man_err)

    if skip_chromium:
        chromium_ok = False
        chromium_reason: Optional[str] = "skipped via --skip-chromium"
    else:
        chromium_ok, chromium_reason = _run_headless_chromium_smoke(
            glb_path=glb_path,
            threejs_dir=threejs_dir,
            allow_swiftshader=allow_swiftshader,
        )

    return {
        "smoke_ok": True,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "venv_arch": platform.machine().strip().lower(),
        "ocp_version": ocp_version,
        "package_versions": pkg_versions,
        "volume_mm3": float(part.volume),
        "extents": {k: list(v) for k, v in extents_map.items()},
        "chromium_ok": chromium_ok,
        "chromium_reason": chromium_reason,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="monozukuri-next isolated venv smoke worker")
    parser.add_argument("--threejs-dir", required=True, help="Path to bundled Three.js vendor directory")
    parser.add_argument("--out-json", required=True, help="Output JSON file path")
    parser.add_argument("--skip-chromium", action="store_true")
    parser.add_argument("--allow-swiftshader", action="store_true")
    args = parser.parse_args(argv)

    out_path = Path(args.out_json).resolve()
    three_dir = Path(args.threejs_dir).resolve()
    with tempfile.TemporaryDirectory(prefix="mnx_smoke_work_") as work_str:
        payload = run_smoke(
            threejs_dir=three_dir,
            work_dir=Path(work_str),
            skip_chromium=bool(args.skip_chromium),
            allow_swiftshader=bool(args.allow_swiftshader),
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
