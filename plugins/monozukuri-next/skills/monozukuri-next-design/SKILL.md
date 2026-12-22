---
name: monozukuri-next-design
description: >
  Use this skill when the user wants to design, model, or manufacture a multi-part product, enclosure, bracket,
  sheet-metal chassis, CNC-machined part, laser-cut structure, or moving mechanism / mechatronic device:
  "可動機構を作りたい", "モーターとベアリングで動く装置を設計して", "板金ブラケットを作りたい", "CNC切削部品を設計して",
  "複数部品の筐体を設計したい", "テストピースを作って", "実測値を反映して", "製造データをエクスポートして",
  "design a mechanism", "build an enclosure with PCB and USB-C", "design a sheet metal bracket",
  "create a CNC part", "generate test coupons", "export STEP / 3MF / kerf-compensated DXF".
  Executes a pair-engineering V-Model mechanical design workflow on build123d: synthesizes verified physical parameters via deterministic mnx_synth solvers before CAD generation, builds top-down B-rep geometry, checks K0-K12 kinematic and DFM criteria, and outputs production-ready STEP, 3MF/STL, kerf-compensated SVG/DXF, unfolded sheet-metal DXF files, maintainable code, and documented design rationale.
license: UNLICENSED
compatibility: >
  Local Coding Agents (Claude Code, Antigravity, Codex) on macOS, Linux, and Windows (PowerShell, Git Bash, WSL2),
  including SSH / Dev Container environments. Requires ~/.monozukuri-next/venv (provisioned by monozukuri-next-setup).
metadata:
  version: "0.1.0"
  phase: "Phase 1 (Spec Review — scripts implemented in Phase 2-3)"
---

# Pair Mechanical & Multi-Process CAD Design (`monozukuri-next-design`)

Designs production-ready parts, multi-part enclosures, and moving mechanisms in **build123d** by pairing upstream engineering design synthesis (VDI 2221 / VDI 2206 V-Model, Axiomatic Design DAG, Exact Constraint 6-DOF, Datum Flow Chains, DFMA) with geometric and B-rep DFM verification (`K0`–`K12`).

## Mandatory Guardrails & References
1. **Safety & Legal Filter (ALWAYS check first)**: Read `references/safety-and-ethics.md` whenever an item could relate to weapons/weapon-shaped replicas, safety-critical load/brake/medical parts, vehicle mounts, food/child items, laser-cut plastics, or LiPo batteries. Refuse prohibited categories immediately before creating files.
2. **Canonical English Core + User Display Language**:
   - Keep ALL file paths (`model.py`, `params/v01.json`, `design/spec_v01.json`, `docs/decisions.md`), JSON keys, enum values, and CAD part keys in **English**.
   - Converse with the user and write human-facing summaries/questions/docs in the user's language (`ja` or `en`), in a concise, practical engineering tone.
   - **Japanese Terminology**: Whenever writing Japanese text, strictly obey `references/ai-words-ja.md`.
3. **Load Detailed References on Demand (Progressive Disclosure)**:
   - Tier 2 & Tier 3 upstream workflow: read `references/mech-v-model.md`.
   - `build123d` skeleton, `Joint`, paired interface helpers, and sheet-metal unfold: read `references/build123d-patterns.md`.
   - Process limits (FDM/SLA/SLS, Laser, CNC Mill/Turn, Sheet Metal) & supplier rules: read `references/dfm-rules.md`.
   - Detailed `K0`–`K12` check specifications: read `../monozukuri-next-audit/references/checks-k0-k12.md`.
4. **File Encoding**: Always write JSON, Python, and Markdown files via native file-writing tools in UTF-8 (never PowerShell `>` / `Set-Content`).

## Core Philosophy: Pair Mechanical Engineering & Open Deliverables
- **Pair Design (Transparency Over Black-Box Automation)**:
  - **Auto-repair implementation bugs silently**: Non-watertight solids, missing boolean cuts, drifted sketch references, or simple standard screw length adjustments are fixed in the background before presenting a version.
  - **Decide engineering trade-offs together**: Drive-lock styles (`double_d`, `keyway`, `set_screw_flat`), `locating` vs. `non_locating` bearing roles, collision-avoiding dimension or part-split changes, and DFM geometry trade-offs are presented with auto-generated cross-sections and structured options so the developer learns why and chooses.
- **Open Deliverables**: Every completed iteration leaves behind production manufacturing data (`STEP`, `3MF`, `DXF`, `SVG`), clean human-readable `build123d` code (`model.py`), and documented engineering rationale (`docs/decisions.md` and `params` `basis`).
- **Two First-Class Manufacturing Routes**:
  - **Hybrid route**: Local printer/laser/CNC prototyping with physical coupon calibration (`"status": "measured"`) plus outsourced metal/CNC parts.
  - **Full-fabless route**: Zero local machines; 100% online rapid manufacturing (MISUMI meviy, JLCCNC, JLC3DP, SendCutSend) plus COTS hardware, closed conservatively using verified supplier capability specs (`"status": "supplier"`) and `JIS`/`ISO` standards (`"status": "standard"`).
- **Published Values Are Initial**: Kerf, real sheet thickness, clearances, insert holes, and K-factors start as `"status": "initial"` or `"supplier"` with cited sources. Never present unmeasured `"initial"` tolerances as universal constants.

---

## Workflow

### Step 1: Classify Complexity Tier & Gather Missing Inputs
1. Follow the **3-Stage Part Sourcing Order**:
   1. **Built-in Standard Catalog (`mnx_core.catalog`)**: Use bundled offline `JIS`/`ISO` fasteners, bearings (`608ZZ`, etc.), shafts, `2020`/`2040` extrusions, `GT2` pulleys, common actuators (`NEMA17`, `28BYJ-48`, `SG90`), and standard I/O openings first.
   2. **User Personal Library (`~/.monozukuri-next/library/`)**: Inspect via `<python> scripts/library.py list` for user-measured machines, materials, supplier profiles (MISUMI meviy, JLCCNC, JLC3DP, SendCutSend), custom COTS parts, and `theory/` (Executable Theory Cards authored from user handbooks, datasheets, or company standards via `library.py theory inspect -> validate -> register` and queried on demand via `search` / `eval`). `library.py` subcommands: `list`, `show`, `validate`, `put`, `record`, `snapshot-fab`, and `theory {inspect,validate,register,search,eval}`.
   3. **Project Imported STEP**: Import KiCad PCB `.step` or custom external STEP components.
2. Classify the request into one Complexity Tier:
   - **Tier 1 (Single Static Part)**: 1 manufactured part, no moving joints, no PCB/COTS subassembly.
   - **Tier 2 (Multi-Part Static Assembly / Precision CNC or Sheet Metal)**: Multiple mated parts, fasteners/tabs, enclosures with PCBs/connectors (including imported KiCad `STEP` boards), bent sheet metal, or multi-setup CNC parts.
   - **Tier 3 (Moving Mechanism / Mechatronics)**: Revolute/linear motion, motors, shafts, bearings, gears, linkages, springs, or sensors.
3. Ask only missing decisions using structured multiple-choice questions (`ask_question` / `AskUserQuestion` when available; max 4 questions per round, 2–4 options each, recommended option first with `(Recommended)` / `（おすすめ）`):
   - **Manufacturing route & processes**: Hybrid (local machines + suppliers), Full-fabless (100% online suppliers + COTS), or local-only (`fdm`, `sla`, `sls`, `laser`, `cnc_mill`, `cnc_turn`, `cnc_2d`, `sheet_metal`).
   - **Mating COTS parts / PCB STEP / payload dimensions**: Offer library parts first; otherwise propose standard sizes or ask for datasheet/KiCad `STEP`, marking unverified dimensions `"status": "provisional"`.
   - **Material & workspace folder**.

### Step 2: Upstream Synthesis & Engineering Gate (`mnx_synth` & `theory` Before CAD)

Use a single request with named tool sections when calculations depend on each other. For example, run `<python> scripts/synthesize.py bundle --input request.json --tier auto --params params/v01.json --apply-params proposed/v01.json --out synthesis.json --json`. Review the proposed file and all findings before modeling. Exit 3 leaves the proposed file untouched. On exit 0 check `summary.unverified` and confirm any provisional motor and manufacturing assumptions. Free runs skip requested Pro sections. See `references/mech-v-model.md` §3.1 for inputs and tier behavior.

Never rely on LLM mental math for motor sizing, GT2 belt center distances, bearing spans, worst-case tolerance stack-ups, standard screw lengths, supplier limits, or domain formulas/tables. Before writing `model.py`, run the deterministic pre-CAD solvers via `<python> scripts/synthesize.py <drive|mechanism|tolerance|fastener_beam|shop_limits|bundle> --input request.json --json` — and for modular domain equations or lookup tables (O-ring glands, vent apertures, snap-fit strain, EMC slot limits, thermal paths, or user-added company standards), query and execute validated cards via `<python> scripts/library.py theory search` and `library.py theory eval <card_id> --inputs '{...}'` (see `references/mech-v-model.md` §3) — to lock physical parameters (`"status": "calculated"` / `"standard"` / `"supplier"`):

- **Tier 1**: Run `shop_limits` and `fastener_beam` (when mounting/cantilever loads exist), then proceed to Step 3.
- **Tier 2**: Read `references/mech-v-model.md`, run `synthesize.py` (`shop_limits`, `fastener_beam`, `tolerance`), and construct `design/spec_v01.json` internally (L1–L5: external I/O keepouts, 6-DOF liaison graph, datum skeleton, DAG formulas, assembly sequence) without pausing unless a coupled design decision arises.
- **Tier 3 (Mandatory 2-Stage Concept & Architecture Gate)**:
  Before writing `model.py`, read `references/mech-v-model.md`, run `synthesize.py` (`drive`, `mechanism`, `tolerance`, `fastener_beam`, `shop_limits`), and present a concise **Concept & Architecture Brief** backed by the solver's quantitative numbers (1 short table + max 4 multiple-choice trade-off questions) for user confirmation:
  1. **3-Flow Function & Torque Margin Check**: Energy/drive path, payload/material path, and signal/homing path (e.g., mandatory origin sensor for open-loop steppers, plus `size_drive` load vs. rated torque margin).
  2. **Kinematic, Belt & Bearing Chain**: How torque locks at each driven hub (`double_d`, `keyway`, `set_screw_flat`), exact standard belt/pulley center distance and 2:1 bearing span from `solve_mechanism`, and which bearing is `locating` vs. `non_locating`.
  3. **Service & Assembly Strategy**: Which cover/panel opens last for assembly, USB/firmware access, and jam clearing.
  Once confirmed, record choices and rationale in `docs/decisions.md` and `design/spec_v01.json`.

### Step 3: Scaffold Project & Write Top-Down `build123d` Model
```bash
<python> scripts/scaffold.py --dest "<abs-path>" --title "<title>" --tier <1|2|3> --processes <csv> [--lang <en|ja>] [--expertise <standard|expert>] [--suppliers <csv>] [--slug <slug>] [--git] [--overwrite] [--json]
```
Creates `project.json`, `params/v01.json` (process `fab` entries with `"status": "initial"`), `design/spec_v01.json`, a minimal `model.py` that already builds with `0` blockers, `refs/sources.md`, `docs/decisions.md`, and `measurements/coupons.csv` (header row only). A non-empty `--dest` is refused unless `--overwrite`; an existing `measurements/coupons.csv` is never overwritten. Runs on the host Python (no CAD packages needed).

Read `references/build123d-patterns.md` and `references/dfm-rules.md`, then author `params/v01.json` and `model.py`. Import KiCad / vendor `STEP` files from `refs/` with `import_cots_step` (`build123d-patterns.md` §3-8) so a multi-solid board becomes one part plus a `cots_max` keepout:
- **Parameters DAG (`params/v01.json`)**: Store COTS max envelopes and `fab` process variables as root nodes; express derived dimensions (`boss_od`, `slot_w`, axial spacers) using `"expr"` formulas (their dependencies come from the expression, so they never carry `depends`). A value picked from a standard series stays a fixed `value` with `depends` and `verified_with`, e.g. `"screw_len": {"value": 12.0, "depends": ["body_d", "wall_t"], "verified_with": {"body_d": 24.0, "wall_t": 4.0}, "status": "standard", ...}`, so `K7-stale` flags it when an upstream value changes. Every item carries `unit`, `status`, `basis`, and `label` (`label_ja` when `ja`).
- **4-Section `model.py` Rule**:
  1. `Skeleton`: Compute master datums, axes, and Key Characteristics (KCs) from `P`. Zero magic coordinate offsets buried inside parts.
  2. `COTS & Keepouts`: Instantiate built-in catalog hardware (`catalog_part`, `extrusion_frame`) and COTS solids using **datasheet maximum dimensions**, plus plug insertion prisms (extending outside the enclosure), wire-bend + `wire_slack_bay` keepouts, and wrench/driver cylinders.
  3. `Parts & Paired Interfaces`: Build real B-rep geometry with industrial-grade finish (flush counterbores/countersinks, concentric outer/inner fillets, functional chamfers) and apply **paired interface helpers** (`fastener_pair` with JIS tap pilot holes + `hole_callouts`, `shaft_hub_pair`, `bearing_seat_pair`, `io_cutout_pair`, `tab_slot_pair`, `lip_groove_pair` on split enclosures, `sheet_metal_part`) so mating features never drift apart.
  4. `Assembly & Joints`: Connect parts via `RigidJoint`, `RevoluteJoint`, or `LinearJoint` and attach process/inspection metadata.

### Step 4: Build, Verify (`K0`–`K12`), and Pair-Resolve Blockers
Run the unified version builder:
```bash
<python> scripts/build_version.py "<project-dir>" v01 [--tier <auto|free|pro>] [--kerf-mode <slicer_lightburn|precompensated>] [--no-chromium] [--lang <en|ja>] [--json]
```
This single command evaluates `params/v01.json` (`K7` first), runs `model.py`, and writes into `out/v01/`:
- `mfg/print/*.3mf|stl` (rotated by `print_up`, grounded at $Z=0$), `mfg/cut2d/*.svg`, `model.glb`, `model_snapshot.py`, and with `--tier pro` (or `auto` when `mnx_pro` is installed) `mfg/step/assembly_v01.step`, per-part `mfg/step/*.step`, `mfg/cut2d/*.dxf` for flat patterns, and `mfg/hole_callouts.json`.
- `audit_manifest.json`: the merged audit input (`project.json` + `params` + `design/spec_v01.json` + the metadata returned by the paired helpers). A later standalone `run_audit.py <project-dir> --version v01` reads it and reproduces the same summary.
- `checks_report.json` (`K7` plus the registered `K0`–`K10` checks; Free tier runs `K1`, `K8`, `K9-graph`, `K10-hole` on the in-memory B-rep and reports the Pro checks as `unverified`), `scene.json`, `manifest.json`, and `views/`: `preview.png` (isometric), `plan.png` (third-angle top / front / right), `section_kc_<id>.png` for every declared KC, and `section_<check>_<NNN>.png` for findings (`.svg` instead when Chromium is missing or `--no-chromium`).
- `docs/bom.csv` and `docs/assembly.md` in the project.

Exit codes: `0` gate passed, `3` at least one blocker (the report is still written; a `params` cycle gives `K7-cycle` and skips the model), `1` input / `model.py` / geometry / environment error (no partial `mfg/` is left), `2` bad arguments. Parts or referenced library materials with `laser_safe: false` stop the build before any laser cut file is written.

- **Two-Track Blocker Resolution (`0 Blockers` before release)**:
  1. **Implementation Bugs (Auto-Repair in Background)**: Non-watertight meshes, invalid B-rep topology (`K8`), missing paired cuts, stale derived expressions (`K7`), or trivial screw length/tip clearance mismatches (`K3`) — fix `model.py` / `params/v01.json` and re-run until resolved.
  2. **Design Decisions (Consult User with Evidence)**: Coupling loops, drive-lock or bearing-role changes, interference requiring outer-envelope growth, part splitting across FDM/CNC/sheet-metal boundaries, or DFM geometry trade-offs (`K1`, `K2-io`, `K5`, `K9-rot`, `K10-sweep`, `K11`, `K12`) — inspect the auto-generated `section_*.png` and present 2–3 clear options explaining the mechanical cause and trade-off via `ask_question`.
- **Two-Strike Premise Check (`attack-the-premise`)**: If two consecutive auto-repair edits fail on the same check or trigger an alternating blocker, **stop tweaking numeric parameters**. Identify the flawed layout/kinematic assumption and resolve the structural topology with the user.
- **Lean Code Hygiene**: Keep `model.py` readable and maintainable for the user; strip dead branches (`if False`), unused helpers, and magic numbers. Put dimensional rationale in `params` `basis` and design rationale in `docs/decisions.md`.
- Visually inspect `out/v01/views/preview.png` and relevant `section_*.png` once with your file-reading tool to confirm visual sanity.

### Step 5: Calibration or Supplier Spec Verification
- **Hybrid / Local-Machine Route**: When self-owned machines are used and critical fits exist, run:
  ```bash
  <python> scripts/coupons.py "<project-dir>" v01 [--kinds <csv|none>] [--insert-sizes <csv>] [--slice "<part_keys>:<xmin>,<ymin>,<zmin>:<xmax>,<ymax>,<zmax>[:<slice_id>]"]... [--lang <en|ja>] [--json]
  ```
  All files go to `out/coupons/`:
  - `fdm_insert` (`coupon_fdm_insert_<size>.3mf|stl`, e.g. `m3`, `m2_5`): 5 blind pilot holes at `insert_hole_<size>` $-0.20 \ldots +0.20$ mm, each in a boss with the catalog minimum wall, depth `insert_len_<size>` $+ 1.5$ mm, notch next to hole 1.
  - `fdm_fit` (`coupon_fdm_fit.3mf|stl`): 5 slots at `clr_fit` $-0.10 \ldots +0.10$ mm per side with a break-off peg, an M3 nut pocket, and a lip / groove step.
  - `laser_kerf` (`coupon_laser_kerf.svg`, uncompensated mm): comb slots at `sheet_t` $\pm 0.20$ mm in $0.05$ mm steps and a $20 \times 20$ mm kerf square. Refused when a part, flat pattern, or referenced library material has `laser_safe: false`.
  - `--slice` cuts the given box out of the named parts of `model.py` for a quick partial print (`slice_<slice_id>_<part>.3mf|stl`, rotated by the part's `print_up`, grounded at $Z=0$). Slices without `:<slice_id>` are numbered `sub01`, `sub02`, ...; a box that splits a part writes `__1`, `__2`, ... in descending volume and a warning. An empty box, a span below $1$ mm, or an unknown part key is an error.
  - Without `--kinds`, the kinds follow `project.json` `processes` (`fdm` / `sla` / `sls` → `fdm_insert`, `fdm_fit`; `laser` → `laser_kerf`), but a run with `--slice` writes only the slices; `--kinds none` skips the standard coupons.

  `out/coupons/coupons_manifest.json` lists the step values (hole / slot number → mm) and `csv_row_templates` (`coupon_id`, `target_kind`, `target_id_hint`, `param_key`, `unit`). `measurements/coupons.csv` is created with the header row only when it is missing and is never rewritten. Have the user fill one row per parameter with three samples in `m1`, `m2`, `m3` (`adopted_value` may stay blank: the mean is used), then run `library.py record --coupons-csv measurements/coupons.csv`, `library.py snapshot-fab --machine <id> [--material <id>] --out <file>`, copy the entries into `fab` of the next `params/vNN.json` (keep `critical_fit`), and rebuild. Exit codes: `0` done, `1` error, `2` bad arguments.
- **Full-Fabless Route**: Skip local coupons; verify that every critical clearance and minimum feature uses the target supplier's published table (`"status": "supplier"`, e.g., MISUMI meviy / JLCCNC / JLC3DP / SendCutSend) or `JIS`/`ISO` standards (`"status": "standard"`), and document worst-case tolerance stack-ups in `docs/decisions.md`.

### Step 6: Hand Off to Review Skill
Open or serve the interactive review page via `monozukuri-next-review` and report concisely (2–4 sentences: what was built, confirmed `0 blockers` across `K0`–`K12`, key design rationale/questions, and any provisional or supplier-bound dimensions to verify).
