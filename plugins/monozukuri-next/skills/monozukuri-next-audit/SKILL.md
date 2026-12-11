---
name: monozukuri-next-audit
description: >
  Use this skill when the user asks to review, audit, or check an existing CAD project or STEP/STL/DXF assembly
  for mechanical, kinematic, assembly, or DFM flaws:
  "このプロジェクトを機構チェックして", "レビューして", "干渉や空転を調べて", "CNCや板金で加工できるかDFMチェックして",
  "STEPアセンブリを監査して", "audit this assembly", "check this STEP/STL model for mechanical bugs",
  "run DFM review for CNC / sheet metal / laser / 3D printing".
  Runs fact-based K0-K12 geometric, kinematic, liaison, external-I/O, and B-rep DFM analyzers on both
  monozukuri-next projects and standard STEP/STL/DXF assemblies without modifying the target project
  unless explicitly asked.
license: UNLICENSED
compatibility: >
  Local Coding Agents (Claude Code, Antigravity, Codex) on macOS, Linux, and Windows (PowerShell, Git Bash, WSL2),
  including SSH / Dev Container environments. Requires ~/.monozukuri-next/venv.
metadata:
  version: "0.1.0"
  phase: "Phase 1 (Spec Review — scripts implemented in Phase 2-3)"
---

# Standalone Mechanical, Kinematic & Multi-Process DFM Audit (`monozukuri-next-audit`)

Performs a rigorous, evidence-based engineering audit (`K0`–`K12`) on any mechanical assembly or part:
1. **Native `monozukuri-next` projects** (`model.py` + `design/spec_vNN.json` + B-rep `STEP`).
2. **Standard CAD Assemblies & Parts** (standalone `.step`/`.stp`, `.stl`, `.3mf`, `.dxf` files or a directory of exported parts, optionally paired with an `audit_manifest.json` declaring process, joints, driven shafts, and external I/O directions).

## Core Audit Principles
1. **Read-Only by Default**: Never modify an audited project's files unless the user explicitly asks to fix or port it.
2. **Safety & Ethics First**: Check `../monozukuri-next-design/references/safety-and-ethics.md` first; refuse audits aimed at making prohibited weapons/weapon-shaped items functional or manufacturable.
3. **Fact-Only Geometry Engine + Cited Rule Evaluation**:
   - Read `references/checks-k0-k12.md` and `../monozukuri-next-design/references/dfm-rules.md`.
   - Scripts measure pure geometric facts (intersection volume in $\text{mm}^3$, clearance in $\text{mm}$, rotational play in degrees, concave fillet radius in $\text{mm}$, bend-to-hole distance in $\text{mm}$, connected components).
   - Compare facts against the project's measured `fab` values, user custom standards in `~/.monozukuri-next/library/theory/`, or cited supplier/standard rules (`JIS`, `ISO`, MISUMI meviy, JLCCNC, JLC3DP, SendCutSend, manufacturer datasheets). Mark anything lacking geometry or process context as `unverified` — never guess.
4. **Language Rule**: Report in the user's language (`ja` or `en`), obeying `../monozukuri-next-design/references/ai-words-ja.md` for Japanese.

---

## Audit Procedure

### Step 1: Run Automated Geometric & B-rep Analyzer
```bash
<python> scripts/run_audit.py "<target-path>" [--version v01] [--process auto] [--manifest "<audit_manifest.json>"] [--out "<report-dir>"] [--tier auto|free|pro] [--no-chromium] [--json]
```
`run_audit.py` auto-detects the input type:
- **Native project**: Evaluates full `K0`–`K12` using exact `design/spec_vNN.json` joint/keepout metadata and OpenCascade B-rep topology.
- **Standard CAD assembly / part (`STEP` / `STL` / `DXF`)**: Automatically executes:
  - `K1` (all-pairs static boolean intersection & narrow clearances)
  - `K8` (`is_watertight`, B-rep validity, real `extents` vs. machine/supplier envelope)
  - `K9-graph` (`networkx` contact connectivity → catches floating bezels, disconnected clamps)
  - Manifest-assisted `K2-io` / `K3` / `K9-rot` / `K10-sweep` (using `--manifest <audit_manifest.json>` to declare shaft axes, port directions, or rotating subassemblies on exported CAD files that lack formal `Joint` metadata)
  - `K11` / `K12` B-rep CNC & Sheet Metal analyzers when `.step` / `.stp` files are present.
- Automatically slices a zoomed orthographic cross-section (`YZ` / `XZ` / `XY`, world `+Z` up) through the `location_mm` of every blocker / advisory finding and saves it as `views/section_<finding_id>_<NNN>.png` (`NNN` from `001`). Without Chromium, or with `--no-chromium`, it saves `views/section_<finding_id>_<NNN>.svg` instead. The path is recorded in the finding's `auto_section`.
- The audit never writes into `<target-path>`. Without `--out`, `checks_report.json` and `views/` go to `<cache_dir>/audits/<slug>_<hash8>` (`cache_dir` from `env_setup`, default `~/.cache/monozukuri-next`).
- Exit codes: `0` = finished with no blocker, `3` = finished with at least one blocker, `1` = run / input / environment error (missing target, invalid manifest, no venv), `2` = command-line argument error.

### Step 2: Upstream Engineering Cross-Check (Layer 1–5 Review)
Supplement the script's geometric facts by inspecting source parameters/code or CAD structure against the 5-layer V-Model (`../monozukuri-next-design/references/mech-v-model.md`):
1. **L1 Function & Physics**: Missing origin/homing sensor on open-loop steppers? Unaccounted gravity/centrifugal/thermal load? Drain holes larger than minimum payload cross-section?
2. **L2 Kinematics & Constraints**: Positive drive lock (`D-cut` / key / set-screw) on driven shafts? Locating vs. floating bearing pair? Underconstrained rattling PCBs or overconstrained brittle acrylic press-fits?
3. **L3 Interfaces & Keepouts**: COTS max datasheet dimensions used? Connector overmold plug reach? Wrench/driver access clearance?
4. **L4 Tolerance Stack-up**: Worst-case axial/thickness loop closed? Stale hardcoded offsets?
5. **L5 DFA & DFM**: Valid collision-free assembly sequence & removable service panel? FDM layer anisotropy vs. bending load? CNC internal corner radii & setup access? Sheet-metal bend reliefs & hole-to-bend distances?

### Step 3: Structured Audit Report
Present findings prioritized by severity (`Blocker` → `Advisory` → `Unverified`), explaining *why* each defect breaks physically or fails manufacturing, with a summary table:

| Severity | Check ID | Part / Interface | Measured Fact | Applicable Rule & Source | Concrete Fix Options |
|---|---|---|---|---|---|

When the user asks to resolve findings on an external CAD assembly, offer either (a) generating concrete dimensional/geometric fix instructions for their source CAD tool or (b) porting the design into a parametric `monozukuri-next` (`build123d`) project.
