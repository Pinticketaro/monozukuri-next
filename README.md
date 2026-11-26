# monozukuri-next (Provisional Name)

Systematic mechanical & mechatronic design plugin powered by **build123d** and classical engineering design methodology (VDI 2221 / VDI 2206 V-Model, Axiomatic Design, Exact Constraint Design, Datum Flow Chains, and multi-process DFMA).

> **Current Status**: v0.1.0-draft — Agent Skills architecture ready; implementation tracked in the workspace `roadmap/`.

## Architecture Overview

- **Canonical English Core + Bilingual Display (`en` / `ja`)**: File paths, JSON keys, CAD identifiers, and skill instructions are unified in English for token efficiency and cross-OS stability; user conversations, review pages, and generated documentation adapt seamlessly to English or Japanese.
- **Production-Ready Multi-Process CAD (`build123d`)**: Supports FDM / SLA / SLS 3D printing, 2D laser/router cutting (kerf-compensated SVG/DXF), 3-axis CNC machining & turning (AP214 STEP + B-rep DFM checks), sheet metal bending (3D STEP + K-factor flat pattern DXF), COTS mechanical components, and PCB/connector mechanical integration.
- **Closed-Loop Automated Verification (`K0`–`K12`)**: Blocker defects (static/dynamic collisions, spinning unkeyed shafts, floating parts, unreachable external I/O ports, non-watertight solids, build-volume overflows, impossible CNC internal corners or sheet-metal bends) are automatically repaired before a version is presented.
- **Interoperable with `monozukuri` v0.x**: Runs in an isolated Python 3.12 virtual environment (`~/.monozukuri-next/venv`), shares personal machine/material/part measurements (`~/.monozukuri/shelf/`), and can audit existing `monozukuri` projects via `monozukuri-next-audit`.

## Included Skills (`plugins/monozukuri-next/skills/`)

1. **`monozukuri-next-setup`** — Isolated `uv` + Python 3.12 environment provisioning (`build123d`, `manifold3d`, `trimesh`, `networkx`, `playwright`).
2. **`monozukuri-next-design`** — V-Model mechanical design workflow, Tier 1–3 gating, top-down `build123d` modeling, test coupons, and manufacturing package export.
3. **`monozukuri-next-review`** — Interactive local review page (exploded view, joint motion preview, `K0`–`K12` badges, auto-cross-sections, `EN/JA` toggle, feedback loop).
4. **`monozukuri-next-audit`** — Standalone mechanical, kinematic, and multi-process B-rep DFM auditor for native and legacy `monozukuri` / external STEP+STL assemblies.

## License

MIT
