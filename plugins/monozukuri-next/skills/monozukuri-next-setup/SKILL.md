---
name: monozukuri-next-setup
description: >
  Use this skill when the user asks to "monozukuri-next の環境を整えて", "build123d の機構設計環境をセットアップして",
  "レンダリングとDFM検査が動くようにして", "set up monozukuri-next", "install the build123d mechanical environment",
  "fix missing build123d or Chromium dependencies", or whenever a monozukuri-next script fails due to a missing
  Python environment, build123d/OCP, manifold3d, trimesh, networkx, ezdxf, lxml, Playwright Chromium, Three.js, or CJK font.
  Provisions an isolated Python 3.13 virtual environment at ~/.monozukuri-next/venv via uv (from pinned requirements-venv.txt),
  isolates Playwright Chromium at ~/.monozukuri-next/browsers, and initializes the independent library at ~/.monozukuri-next/library/,
  verifying B-rep export, mesh checks, and headless rendering.
license: UNLICENSED
compatibility: >
  Local Coding Agents (Claude Code, Antigravity, Codex) on macOS, Linux, and Windows (PowerShell, Git Bash, WSL2),
  including SSH / Dev Container environments. Requires Git, host Python 3.9+ or uv (to invoke initial setup),
  ~2.5 GB (2.5 GiB) free disk space, and internet access for initial setup (Python 3.13 is provisioned automatically via uv;
  Node.js is NOT required). Note: On Windows ARM64, OpenCascade (OCP / build123d) uses x64 Python 3.13 under emulation.
metadata:
  version: "0.1.0"
  phase: "Phase 1 (Spec Review — scripts implemented in Phase 2)"
---

# Environment Setup (`monozukuri-next-setup`)

Provisions and verifies the isolated runtime (`~/.monozukuri-next/venv`), isolated browser binaries (`~/.monozukuri-next/browsers`), and canonical English library directory (`~/.monozukuri-next/library/`) used by all `monozukuri-next` skills. Designed for local Coding Agents (including SSH, WSL2, and Dev Container workflows); web-only chat containers are out of scope.

## Language & Terminology Rule
- Converse with the user in the language they used (`ja` or `en`).
- When writing Japanese, strictly follow `../monozukuri-next-design/references/ai-words-ja.md` (use standard engineering, CAD, and slicer loanwords; never invent literal Japanese translations).

## Isolated Paths
- **Virtual environment**: `~/.monozukuri-next/venv` (Python 3.13 managed via `uv`, bytecode precompiled).
- **Managed Python & Browsers**: `~/.monozukuri-next/python` (`UV_PYTHON_INSTALL_DIR`) and `~/.monozukuri-next/browsers` (`PLAYWRIGHT_BROWSERS_PATH`).
- **Environment record**: `~/.cache/monozukuri-next/env.json` (`python`, `python_posix`, `ocp_version`, `build123d_version`, `requirements_sha256`, `chromium_ok`, `fallback_mode`, `library_dir`, etc.).
- **Independent personal library**: `~/.monozukuri-next/library/` (`machines/`, `materials/`, `parts/`, `suppliers/` in canonical English JSON schemas, plus `theory/` for user-authored Executable Theory Cards validated with worked-example `test_cases`).

## Required Stack & Host Prerequisites
- **Host prerequisites**: Git, **host Python 3.9+ or `uv`** (to launch the initial check/setup script), a modern browser on the host machine (for the local review UI), initial network access, and **~2.5 GB (`2.5 GiB`) free disk space**. **Node.js is not required.**
  - If a fresh Windows machine or minimal container has neither `python3`/`py` nor `uv`, confirm with the user and install `uv` first (`curl -LsSf https://astral.sh/uv/install.sh | sh` on macOS/Linux or `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"` on Windows), then invoke via `uv run python scripts/setup_env.py`.
1. **Python 3.13** (provisioned via `uv`; native `x86_64` or `arm64` on macOS/Linux/Windows x64; `x86_64` under emulation via `cpython-3.13-windows-x86_64-none` on Windows ARM64 where ARM64 wheels for `cadquery-ocp-novtk` are unavailable).
2. **Pinned CAD, Geometry & Theory Inspection Kernel (`requirements-venv.txt`)**: `build123d`, `manifold3d`, `trimesh`, `shapely`, `networkx`, `numpy`, `scipy`, `pypdf`, `playwright`, `ezdxf`, `lxml` (plus `OCP` runtime verification).
3. **Headless Visualization & Review UI**: `playwright` + isolated Chromium binary, bundled `three@0.187.0` ESM (`three.module.min.js`, `three.core.js`, `GLTFLoader.js`, `BufferGeometryUtils.js`, `SkeletonUtils.js`), and a CJK-capable sans-serif font for cross-section dimension annotations.

## Procedure

### 1. Check Current Environment First
Run the read-only environment check script (relative to this skill folder):
```bash
python3 scripts/check_env.py
```
- On Windows PowerShell where `python3` may alias the Microsoft Store stub, try `py -3 scripts/check_env.py` or `uv run python scripts/check_env.py`.
- If all checks report `OK` (exit code `0`), read the `python_posix` path printed on the last line and return immediately without reinstalling.

### 2. Provision or Repair Environment
If any component is missing, stale, or broken, run:
```bash
python3 scripts/setup_env.py
```
- `setup_env.py` uses an exclusive lock (`~/.monozukuri-next/.setup.lock` + `.setup.lock.info.json`; exit code `11` on lock timeout) so concurrent runs never corrupt `~/.monozukuri-next/venv`.
- If `uv` is missing, `setup_env.py` exits with code `10` without running remote scripts; prompt the user before re-running with `--install-uv`, or pass `--python313 <local-py313-path>` to bootstrap from an existing local Python 3.13 installation.
- On Windows PowerShell, invoke quoted `python_posix` interpreter paths with `&`:
  `& "C:/Users/<user>/.monozukuri-next/venv/Scripts/python.exe" scripts/check_env.py`

### 3. Smoke Verification (`scripts/_smoke_worker.py`)
`setup_env.py` runs an end-to-end smoke test inside the provisioned `venv` before writing `env.json` atomically:
1. Builds a reference `build123d` solid (`20 × 15 × 10 mm`) with non-adjacent fillet, chamfer, through-hole, and `RigidJoint`, verifying `is_valid` and exact theoretical volume (`2869.69 mm³ ± 0.05 mm³`).
2. Exports all 5 formats (`STEP`, `3MF`, `STL`, `DXF`, and `GLB`) and reloads each to verify millimeter bounding-box consistency (`check_units`, `±0.05 mm`).
3. Runs a `manifold3d` boolean intersection check (`500.0 mm³ ± 1e-3 mm³`) and a headless Chromium GLB preview render verified by both WebGL JS state (`window.__mnxSmokeResult`) and decoded PNG non-background pixel ratio (`5%–80%`).
   - By default, `--enable-unsafe-swiftshader` is NOT passed (pass `--allow-swiftshader` only when explicitly requested for local loopback rendering on GPU-less hosts). In SSH or Dev Container environments without display/GPU/Chromium libraries, `setup_env.py` records `"chromium_ok": false, "fallback_mode": "M2_2d_orthographic"` in `env.json` and succeeds; downstream skills automatically fall back to exact orthographic and cross-section SVG/PNG projections (`M2` fallback).

## Reporting
Summarize in 2–3 sentences: whether the environment is ready, the recorded `python_posix` path and `library_dir`, and any fallback mode (such as `M2_2d_orthographic` headless Chromium unavailability).
