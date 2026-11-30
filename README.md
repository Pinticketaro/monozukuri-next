# monozukuri-next (Provisional Name)

Systematic mechanical & mechatronic engineering tool powered by **build123d** and classical design methodology (VDI 2221 / VDI 2206 V-Model, Axiomatic Design, Exact Constraint Design, Datum Flow Chains, and multi-process DFMA) for software developers and hardware makers.

> **Current Status**: v0.1.0-draft — Agent Skills architecture and MVV/system requirements defined; script implementation tracked in the development roadmap.

## Philosophy: Pair Mechanical Engineering & Open Deliverables

- **Target User**: Software engineers, electronics hobbyists, and makers comfortable with Coding Agents and code, who want to design and manufacture reliable enclosures, brackets, sheet-metal parts, CNC parts, and moving mechanisms without prior formal mechanical engineering training.
- **Pair Design (Not a Black-Box Generator)**: Implementation bugs (non-watertight solids, missing boolean cuts, stale parameter references) are auto-repaired in the background, while engineering decisions (drive-lock style, bearing pair roles, collision-avoiding dimension/split trade-offs) are surfaced with automated cross-sections and structured options so the developer learns and decides.
- **Open, Maintainable Deliverables (Buy-to-Own)**: Free desktop-fabrication and review artifacts (`GLB`, `PNG`, `STL`, `3MF`, `SVG`, `params`, `docs/decisions.md`) are available immediately; production CAD/metal hand-off formats (`STEP`, sheet-metal/2D `DXF`, tolerance `PDF`) and clean, human-readable `build123d` code (`model.py`) unlock together at build/procurement checkout without vendor lock-in.
- **Canonical English Core + Bilingual Display (`en` / `ja`)**: File paths, JSON keys, CAD identifiers, and skill instructions are unified in English for token efficiency and cross-OS stability; user conversations, review boards, and generated documentation adapt to English or Japanese.
- **Deterministic Pre-CAD Synthesis (`mnx_synth`)**: Before writing CAD code, the agent invokes deterministic mechanical engineering solvers (`size_drive`, `solve_mechanism`, `solve_tolerance_and_dof`, `size_fastener_and_beam`, `resolve_shop_limits`) to lock motor torque margins, commercial GT2 belt center distances, 6-DOF constraints, worst-case tolerances, real JIS screw lengths, and shop limits — avoiding trial-and-error LLM mental math.
- **MCP-Ready 3-Layer Architecture (`mnx_core` / `mnx_pro`)**: Thin CLI adapters (`scripts/*.py`) sit over transport-independent pure Python engines split cleanly into `mnx_core` (basic synthesis, modeling, DAG, static checks `K1`/`K7`/`K8`/`K9-graph`, free `export_tier="free"` formats `GLB`/`PNG`/`STL`/`3MF`/`SVG`) and `mnx_pro` (drive/mechanism synthesis, kinematics/assembly/PCB checks, CNC/sheet-metal B-rep DFM `K11`/`K12`, `export_tier="pro"` formats `STEP`/`DXF`/`PDF`/`model.py` source bundle, supplier preflight & procurement BOM) so remote/local MCP + MCP Apps UI can wrap the engine while protecting pre-checkout `STEP`/`model.py` generation in commercial deployments.
- **Hybrid & Full-Fabless Manufacturing**: Supports both hybrid workflows (local printer/laser/CNC coupon calibration with `status: "measured"`) and full-fabless workflows (100% online rapid manufacturing using supplier capability specs `status: "supplier"` and `JIS`/`ISO` standards `status: "standard"`).

## System Requirements & Supported Environments

- **Supported Clients**: Local Coding Agents only (**Claude Code**, **Antigravity**, **Codex**), including remote/headless workflows over **SSH**, **WSL2**, or **Dev Containers**. Web-only chat containers and browser-sandboxed runtimes are out of scope.
- **Operating Systems**:
  - **macOS** (`arm64` / `x86_64`)
  - **Windows 10/11** (PowerShell, Git Bash, or WSL2; Windows ARM64 runs `cadquery-ocp-novtk` via `x86_64` Python 3.13 under emulation)
  - **Linux** (`x86_64` / `arm64`, e.g., Ubuntu 22.04+)
- **Prerequisites**: Git, host Python 3.9+ or `uv` (to launch initial setup), a modern browser on the host machine (for the local review board), internet access during initial setup, and **~2.5 GB (`2.5 GiB`) free disk space**.
- **Zero Node.js Requirement**: Frontend assets (`three@0.187.0` ESM modules) are bundled directly and served via Python's standard HTTP server. `monozukuri-next-setup` automatically provisions `uv`, an isolated Python 3.13 runtime at `~/.monozukuri-next/venv`, isolated Playwright Chromium at `~/.monozukuri-next/browsers`, and an English-canonical personal library at `~/.monozukuri-next/library/` (`machines/`, `materials/`, `parts/`, `suppliers/`, `theory/`).

## Included Skills (`plugins/monozukuri-next/skills/`)

1. **`monozukuri-next-setup`** — Isolated `uv` + Python 3.13 environment provisioning (pinned `build123d`, `manifold3d`, `trimesh`, `shapely`, `networkx`, `scipy`, `pypdf`, `playwright`, `ezdxf`, `lxml`) and `~/.monozukuri-next/library/` initialization.
2. **`monozukuri-next-design`** — Pre-CAD engineering synthesis (`mnx_synth`), V-Model workflow, Tier 1–3 gating, top-down `build123d` modeling, physical coupons, and multi-process manufacturing package export.
3. **`monozukuri-next-review`** — Interactive local review board (3D GLB with per-part toggles, exploded-view and joint-motion sliders, `K0`–`K12` badges with auto-sections, `EN/JA` toggle, port-forward support for SSH/WSL2/Dev Containers, and manufacturing ZIP export).
4. **`monozukuri-next-audit`** — Standalone mechanical, kinematic, and multi-process B-rep DFM auditor (`K0`–`K12`) for native `monozukuri-next` projects and standard `STEP` / `STL` / `DXF` assemblies (with optional `audit_manifest.json`).

## License

UNLICENSED — All rights reserved during pre-release development (planned Open-Core split: OSS Core + Commercial Pro / MCP).
