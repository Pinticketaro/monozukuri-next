---
name: monozukuri-next-design
description: >
  Use this skill when the user wants to design, model, or manufacture a multi-part product, enclosure, bracket,
  sheet-metal chassis, CNC-machined part, laser-cut structure, or moving mechanism / mechatronic device:
  "可動機構を作りたい", "モーターとベアリングで動く装置を設計して", "板金ブラケットを作りたい", "CNC切削部品を設計して",
  "複数部品の筐体を設計したい", "テストピースを作って", "実測値を反映して", "製造データをエクスポートして",
  "design a mechanism", "build an enclosure with PCB and USB-C", "design a sheet metal bracket",
  "create a CNC part", "generate test coupons", "export STEP / 3MF / kerf-compensated DXF".
  Executes a systematic V-Model mechanical design workflow on build123d, auto-verifies K0-K12 kinematic and
  DFM checks until 0 blockers remain, and outputs production-ready STEP, 3MF/STL, kerf-compensated SVG/DXF,
  and unfolded sheet-metal DXF files.
license: MIT
compatibility: >
  macOS, Linux, Windows (PowerShell, Git Bash, WSL). Requires ~/.monozukuri-next/venv (provisioned by
  monozukuri-next-setup). Works across Antigravity, Claude Code, and Codex.
metadata:
  version: "0.1.0"
  phase: "Phase 1 (Spec Review — scripts implemented in Phase 2-3)"
---

# Systematic Mechanical & Multi-Process CAD Design (`monozukuri-next-design`)

Designs production-ready parts, multi-part enclosures, and moving mechanisms in **build123d** by pairing upstream engineering design synthesis (VDI 2221 / VDI 2206 V-Model, Axiomatic Design DAG, Exact Constraint 6-DOF, Datum Flow Chains, DFMA) with closed-loop geometric and B-rep DFM verification (`K0`–`K12`).

## Mandatory Guardrails & References
1. **Safety & Legal Filter (ALWAYS check first)**: Read `references/safety-and-ethics.md` whenever an item could relate to weapons/weapon-shaped replicas, safety-critical load/brake/medical parts, vehicle mounts, food/child items, laser-cut plastics, or LiPo batteries. Refuse prohibited categories immediately before creating files.
2. **Canonical English Core + User Display Language**:
   - Keep ALL file paths (`model.py`, `params/v01.json`, `design/spec_v01.json`, `docs/decisions.md`), JSON keys, enum values, and CAD part keys in **English**.
   - Converse with the user and write human-facing summaries/questions/docs in the user's language (`ja` or `en`).
   - **Japanese Terminology**: Whenever writing Japanese text, strictly obey `references/ai-words-ja.md`.
3. **Load Detailed References on Demand (Progressive Disclosure)**:
   - Tier 2 & Tier 3 upstream workflow: read `references/mech-v-model.md`.
   - `build123d` skeleton, `Joint`, paired interface helpers, and sheet-metal unfold: read `references/build123d-patterns.md`.
   - Process limits (FDM/SLA/SLS, Laser, CNC Mill/Turn, Sheet Metal) & supplier rules: read `references/dfm-rules.md`.
   - Detailed `K0`–`K12` check specifications: read `../monozukuri-next-audit/references/checks-k0-k12.md`.
4. **File Encoding**: Always write JSON, Python, and Markdown files via native file-writing tools in UTF-8 (never PowerShell `>` / `Set-Content`).

## Core Philosophy: Human Joy vs. AI Engineering
- **Keep for the human**: What to build, creative or unconventional concepts, choosing mechanism styles (e.g., gears vs. belt, magnetic Hall homing vs. optical slot), visual proportions, measuring physical test coupons, and final review decisions.
- **Owned by the AI**: 6-DOF constraint completeness, locating vs. non-locating bearing pairs, positive torque transmission (never a plain round bore on a D-shaft), master skeleton & keepout envelopes, DAG parameter formulas, assembly sequence & tool access, process-specific DFM, and fixing blocker defects before presenting a version.
- **Published values are initial**: Kerf, real sheet thickness, press/slide clearances, insert holes, and K-factors start as `"status": "initial"` or `"supplier"` with cited sources, and promote to `"measured"` after physical coupons.

---

## Workflow

### Step 1: Classify Complexity Tier & Gather Missing Inputs
1. Inspect `~/.monozukuri/shelf/` via `<python> scripts/shelf_bridge.py list` to surface the user's registered printers, lasers, CNC/suppliers (e.g., MISUMI meviy, JLCCNC, SendCutSend), materials, and COTS parts as top choices.
2. Classify the request into one Complexity Tier:
   - **Tier 1 (Single Static Part)**: 1 manufactured part, no moving joints, no PCB/COTS subassembly.
   - **Tier 2 (Multi-Part Static Assembly / Precision CNC or Sheet Metal)**: Multiple mated parts, fasteners/tabs, enclosures with PCBs/connectors, bent sheet metal, or multi-setup CNC parts.
   - **Tier 3 (Moving Mechanism / Mechatronics)**: Revolute/linear motion, motors, shafts, bearings, gears, linkages, springs, or sensors.
3. Ask only missing decisions using structured multiple-choice questions (`ask_question` / `AskUserQuestion` when available; max 4 questions per round, 2–4 options each, recommended option first with `(Recommended)` / `（おすすめ）`):
   - **Manufacturing route & processes**: Self-owned machine(s), online rapid manufacturing (meviy / JLCCNC / JLC3DP / SendCutSend), or hybrid (`fdm`, `sla`, `sls`, `laser`, `cnc_mill`, `cnc_turn`, `sheet_metal`).
   - **Mating COTS parts / payload dimensions**: Offer shelf parts first; otherwise propose standard sizes and mark unverified dimensions `"status": "provisional"` for user caliper confirmation.
   - **Material & workspace folder**.

### Step 2: Upstream Engineering Gate (Tier-Dependent)
- **Tier 1**: Proceed directly to Step 3.
- **Tier 2**: Read `references/mech-v-model.md` and construct `design/spec_v01.json` internally (L1–L5: external I/O keepouts, 6-DOF liaison graph, datum skeleton, DAG formulas, assembly sequence) without pausing for an extra approval turn.
- **Tier 3 (Mandatory 2-Stage Concept & Architecture Gate)**:
  Before writing `model.py`, read `references/mech-v-model.md` and present a concise **Concept & Architecture Brief** (1 short table + max 4 multiple-choice trade-off questions) for user confirmation:
  1. **3-Flow Function Check**: Energy/drive path, payload/material path, and signal/homing path (e.g., mandatory origin sensor for open-loop steppers).
  2. **Kinematic & Power Chain**: How torque locks at each driven hub (`double_d`, `keyway`, `set_screw_flat`), and which bearing is `locating` vs. `non_locating`.
  3. **Service & Assembly Strategy**: Which cover/panel opens last for assembly, USB/firmware access, and jam clearing.
  Once confirmed, record choices in `docs/decisions.md` and `design/spec_v01.json`.

### Step 3: Scaffold Project & Write Top-Down `build123d` Model
```bash
<python> scripts/scaffold.py --dest "<abs-path>" --title "<title>" --tier <1|2|3> --processes <csv> --lang <ja|en> [--git]
```
Read `references/build123d-patterns.md` and `references/dfm-rules.md`, then author `params/v01.json` and `model.py`:
- **Parameters DAG (`params/v01.json`)**: Store COTS max envelopes and `fab` process variables as root nodes; express derived dimensions (`screw_len`, `boss_od`, `slot_w`, axial spacers) using `"expr"` formulas so `K7` guarantees zero stale values. Every item carries `unit`, `status`, `basis`, and `label` (`label_ja` when `ja`).
- **4-Section `model.py` Rule**:
  1. `Skeleton`: Compute master datums, axes, and Key Characteristics (KCs) from `P`. Zero magic coordinate offsets buried inside parts.
  2. `COTS & Keepouts`: Instantiate COTS solids using **datasheet maximum dimensions**, plus plug insertion prisms (extending outside the enclosure), wire-bend keepouts, and wrench/driver cylinders.
  3. `Parts & Paired Interfaces`: Build real B-rep geometry (fillets, chamfers, reliefs) and apply **paired interface helpers** (`fastener_pair`, `shaft_hub_pair`, `bearing_seat_pair`, `io_cutout_pair`, `tab_slot_pair`, `sheet_metal_flange`) so mating features never drift apart.
  4. `Assembly & Joints`: Connect parts via `RigidJoint`, `RevoluteJoint`, or `LinearJoint` and attach process/inspection metadata.

### Step 4: Build, Verify (`K0`–`K12`), and Self-Repair Blockers
Run the unified version builder:
```bash
<python> scripts/build_version.py "<project-dir>" v01
```
This single command executes `model.py`, exports `STEP` / `3MF` / `STL` / `SVG` / `DXF` / `GLB`, renders orthographic + auto-KC cross-sections, runs `K0`–`K12` checks into `out/v01/checks_report.json`, and builds the review page.

- **Zero-Blocker Rule**: If `checks_report.json` reports any **Blocker** (`K1` collision, `K2-io` blocked port/tool, `K3` screw bottom-out or base protrusion, `K5` blocked assembly path, `K7` cycle/stale param, `K8` invalid B-rep or build-volume overflow, `K9-graph` floating part, `K9-rot` unkeyed spinning shaft, `K10-sweep` dynamic motion collision, `K11/K12` impossible sharp internal CNC corner or invalid sheet-metal bend), **fix `model.py` / `params/v01.json` and re-run before showing the user**.
- **Two-Strike Premise Check (`attack-the-premise`)**: If two consecutive self-repair edits fail on the same check or trigger an alternating blocker, **stop tweaking numeric parameters**. Explicitly identify the flawed layout/kinematic assumption, redesign the skeleton topology, or escalate the coupled trade-off to the user via `ask_question`.
- **Lean Code Hygiene**: Strip dead branches (`if False`), unused helpers, and magic numbers from `model.py`; never write explanatory filler comments in `model.py` (put dimensional rationale in `params` `basis` and design rationale in `docs/decisions.md`).
- Visually inspect `out/v01/views/preview.png` and auto-generated `section_*.png` once with your file-reading tool to confirm visual sanity.

### Step 5: Physical Coupons & Sub-Assembly Slices
When self-owned machines are used or critical fits exist:
```bash
<python> scripts/coupons.py "<project-dir>" v01
```
- Generates kerf/comb SVGs (laser), fit/insert/overhang STLs (FDM/SLA), or critical **mechanism sub-slices** (e.g., D-shaft hub + 608ZZ pocket test block) before full production.
- Record user measurements in `measurements/coupons.csv`, update `fab` to `"status": "measured"`, and persist to `~/.monozukuri/shelf/` via `shelf_bridge.py record`.

### Step 6: Hand Off to Review Skill
Open or serve the interactive review page via `monozukuri-next-review` and report concisely (2–4 sentences: what was built, confirmed `0 blockers` across `K0`–`K12`, key review questions, and any provisional dimensions needing measurement).
