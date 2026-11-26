---
name: monozukuri-next-setup
description: >
  Use this skill when the user asks to "monozukuri-next の環境を整えて", "build123d の機構設計環境をセットアップして",
  "レンダリングとDFM検査が動くようにして", "set up monozukuri-next", "install the build123d mechanical environment",
  "fix missing build123d or Chromium dependencies", or whenever a monozukuri-next script fails due to a missing
  Python environment, build123d/OCP, manifold3d, trimesh, networkx, Playwright Chromium, Three.js, or CJK font.
  Provisions an isolated Python 3.12 virtual environment at ~/.monozukuri-next/venv via uv without touching
  any existing ~/.monozukuri/venv installation, and verifies B-rep export, mesh checks, and headless rendering.
license: MIT
compatibility: >
  macOS, Linux, Windows (PowerShell, Git Bash, WSL). Requires uv (or Python to bootstrap uv) and Node.js.
  Note: On Windows ARM64, OpenCascade (OCP / build123d) requires x64 Python 3.12 under emulation.
metadata:
  version: "0.1.0"
  phase: "Phase 1 (Spec Review — scripts implemented in Phase 2)"
---

# Environment Setup (`monozukuri-next-setup`)

Provisions and verifies the isolated runtime used by all `monozukuri-next` skills while keeping any existing `monozukuri` (`~/.monozukuri/venv`) installation completely untouched.

## Language & Terminology Rule
- Converse with the user in the language they used (`ja` or `en`).
- When writing Japanese, strictly follow `../monozukuri-next-design/references/ai-words-ja.md` (use standard engineering, CAD, and slicer loanwords; never invent literal Japanese translations).

## Isolation & Shared Paths
- **Virtual environment**: `~/.monozukuri-next/venv` (Python 3.12 managed via `uv`).
- **Environment record**: `~/.cache/monozukuri-next/env.json` (`python`, `python_posix`, `ocp_version`, `build123d_version`, `chromium_ok`, `shelf_dir`).
- **Shared personal library**: `~/.monozukuri/shelf/` (read/write compatible via `shelf_bridge.py`; never delete or overwrite legacy keys).

## Required Stack
1. **Python 3.12** (`x86_64` or `arm64` on macOS/Linux; `x86_64` on Windows if ARM64 wheels for `cadquery-ocp` are unavailable).
2. **CAD & Geometry Kernel**: `build123d`, `manifold3d`, `trimesh`, `shapely`, `networkx`, `numpy`, `scipy`.
3. **Headless Visualization & Review UI**: `playwright` + Chromium browser binary, bundled `three.min.js` + `GLTFLoader.js`, and a CJK-capable sans-serif font for cross-section dimension annotations.

## Procedure

### 1. Check Current Environment First
Run the read-only environment check script (relative to this skill folder):
```bash
python3 scripts/check_env.py
```
- On Windows PowerShell where `python3` may alias the Microsoft Store stub, try `py -3 scripts/check_env.py` or `uv run python scripts/check_env.py`.
- If all checks report `OK`, read the `python` path printed on the last line and return immediately without reinstalling.

### 2. Provision or Repair Environment
If any component is missing or broken, run:
```bash
python3 scripts/setup_env.py
```
- `setup_env.py` uses a file lock so concurrent runs never corrupt `~/.monozukuri-next/venv`.
- If `uv` is missing, prompt the user before installing `uv` or use an existing local Python 3.12 installation.
- On Windows PowerShell, invoke quoted interpreter paths with `&`:
  `& "C:/Users/<user>/.monozukuri-next/venv/Scripts/python.exe" scripts/check_env.py`

### 3. Smoke Verification
`setup_env.py` runs an end-to-end smoke test before marking `env.json` healthy:
1. Builds a small `build123d` part with a fillet, chamfer, hole, and `RigidJoint`.
2. Exports `STEP`, `3MF`, `STL`, and `DXF` and verifies millimeter bounding-box consistency (`check_units`).
3. Runs a `manifold3d` boolean intersection check and a headless Chromium GLB preview render.
   - If Chromium cannot run in a restricted cloud container, record `"chromium_ok": false` in `env.json`; downstream skills automatically fall back to exact orthographic/section SVG+PNG projections (`M2` fallback).

## Reporting
Summarize in 2–3 sentences: whether the environment is ready, the recorded Python path, and any fallback mode (such as headless Chromium unavailability).
