# V-Model Mechanical Design Protocol (`mech-v-model.md`)

This reference defines the upstream engineering synthesis workflow (Left Wing of the VDI/VDE 2206 V-Model) used in **Tier 2** and **Tier 3** projects before writing `build123d` geometry in `model.py`.

---

## 1. Complexity Tier Classification

| Tier | Trigger Criteria | Upstream Requirement | Gate Behavior |
|---|---|---|---|
| **Tier 1** | Single static part, no fasteners/mating parts, no electronics | Minimal datum & process DFM check | Direct build → `0 blockers` → present `v01` |
| **Tier 2** | Multi-part static assembly, bolted/tabbed enclosure, PCB housing, bent sheet-metal chassis, or multi-setup CNC bracket | Full `design/spec_vNN.json` (L1–L5) authored internally | Auto-repair implementation bugs; consult user with sections on design trade-offs → `0 blockers` → present `v01` |
| **Tier 3** | Moving mechanism (`RevoluteJoint` / `LinearJoint`), motor/actuator, bearings, gears, cams, springs, gravity tracks, or sensors | Full `design/spec_vNN.json` (L1–L5) + **Stage 0 Concept Gate** | Present concise Concept & Architecture Brief + max 4 questions → user confirms → build `v01` |

---

## 2. Five Upstream Engineering Layers (L1–L5)

### Layer 1: Task Clarification & 3-Flow Function Structure (Pahl & Beitz / VDI 2221)
Decompose the system into three physical flows to prevent missing organs or invalid physics:
1. **Energy & Load Flow (`energy_flow`)**:
   - Power source (USB-C 5V, LiPo, manual torque, gravity) → conversion/transmission → working organ → reaction path to ground/clamp.
   - Identify primary load vectors (gravity $\vec{g}$, inertial/centrifugal acceleration in moving vehicles, hand force during button press or cable insertion).
   - **Actuator Torque Safety Margin**: Estimate peak static + inertial load torque $\tau_{\text{load}}$ and enforce actuator rated/holding torque $\tau_{\text{motor}} \ge 2.5\text{–}3.0 \times \tau_{\text{load}}$ (never stall a low-torque stepper like `28BYJ-48` with an oversized direct-drive rotor).
2. **Material & Payload Flow (`material_flow`)**:
   - Record both `max_envelope` $[W, D, H]$ (must fit inside) and `min_cross_section` $d_{\min}$ (must NOT fall through drain holes or slots: enforce $d_{\text{hole}} < d_{\min}$).
3. **Signal & External Interface Flow (`signal_and_io`)**:
   - **Mandatory Homing Rule**: Any open-loop relative actuator (stepper motor, continuous servo) indexing discrete states MUST define an origin/homing reference (e.g., Hall sensor + magnet, optical interrupter, mechanical hard-stop, or explicit manual knob).
   - Enumerate every `external_interface` requiring unobstructed access from outside the assembly: connectors (USB-C, barrel jack, JST), switches/buttons, display windows (field-of-view cone), battery doors, and SD slots.

### Layer 2: Kinematics, Power Transmission & Exact Constraint (Blanding / Kutzbach)
Every rigid body in 3D has **6 Degrees of Freedom**: $(T_x, T_y, T_z, R_x, R_y, R_z)$.
1. **Static Parts (Exact 6-DOF Constraint)**:
   - Every stationary part (including PCBs, bezels, clamps, covers) must have all 6 DOFs constrained relative to the primary frame datum.
   - **No Underconstraint**: Unlocated PCBs or panels that can slide $\pm X/Y$ fail `K4`; disconnected parts fail `K9-graph`.
   - **No Brittle Overconstraint**: Never press-fit brittle laser-cut acrylic (`dfm-rules.md`). Absorb sheet-thickness tolerances via clearance holes + fasteners, slots, or compliant foam gaskets compressed against hard boss stops.
2. **Moving Joints & Kutzbach-Grübler Mobility**:
   - Declare joint type (`Revolute`, `Linear`, `Cylindrical`) and motion bounds `[min, max]`.
   - **No Plastic-on-Plastic Primary Bearings**: Never run high-load or continuous rotary/linear motion directly between raw 3D-printed surfaces. Interpose built-in catalog hardware (`608ZZ`/`688ZZ` ball bearings, `LMU` linear bushings, metal shafts, or `2020`/`2040` extrusion rails) and respect the **2:1 linear bearing span rule** to prevent binding/racking.
   - **Locating vs. Non-Locating Bearing Rule**: When supporting one shaft on two coaxial bearings across printed/laser/bent frames, designate **one bearing as `locating`** (axially captured by shoulders/retainers) and **the second as `non_locating` (`floating`)** (axial slide clearance in housing or on journal) so frame tolerance stack-ups never bind the bearings.
   - **Positive Torque Transmission Rule**: A rotational bearing *releases* $R_{\text{axis}}$ relative to the frame; a drive coupling *locks* $R_{\text{axis}} = 0$ relative to the driving shaft. Always specify an explicit form-fit or clamped flat (`double_d`, `single_d`, `keyway`, `set_screw_flat`, `cross_pin`, `spline`). Plain round clearance holes on motor shafts are strictly forbidden (`K9-rot` blocker).

### Layer 3: Master Skeleton, Datum Flow Chain & Envelopes (Whitney DFC)
1. **Global Coordinate Convention**: Default $Z=0$ at bottom resting plane (`+Z` up), `-Y` front (primary user view), `+Y` rear, `X=0` left-right symmetry plane (`-X` left, `+X` right).
2. **Datum Flow Chain (DFC) & Key Characteristics (KCs)**:
   - Define directed locating arcs (`Part A locates Part B`) as a DAG rooted at the base/frame datum.
   - List all **Key Characteristics (`kcs`)** — functional gaps, overlaps, or alignments (e.g., flap-to-stopper overlap, optical sensor gap, gear center distance) — and keep their DFC path as short as possible (1–2 interfaces).
3. **Keepout & Swept Envelopes**:
   - **COTS Maximum Keepouts**: Always model COTS bodies at **datasheet maximum (`Max`) dimensions**, plus solder/THT pin protrusion (`3.5 mm` typical unless measured), wire exit bend radius + an internal **wire slack bay (`wire_slack_bay`)** so bundled cables never force the cover open, connector overmold plug prism extending past the outer wall (`K2-io`), and JIS/ISO wrench/screwdriver access cylinders.
   - **Kinematic Swept Envelopes**: Compute the swept volume of all rotating/translating features (including bolt heads and nuts mounted on rotors!) across their full range of motion (`K10-sweep`). Stationary parts must never enter this envelope.

### Layer 4: Uncoupled Parameter DAG & Worst-Case Stack-Up (Suh Axiomatic Design)
1. **Triangular / Diagonal Design Matrix (`params/vNN.json` DAG)**:
   - Organize parameters strictly top-down without cycles:
     `Root 1: Immutable COTS & Payload Dims` + `Root 2: Process Variables (fab)` → `Skeleton Layout DPs` → `Derived Feature DPs ("expr")`
   - If adjusting one parameter violates two competing functional requirements (coupled loop), add an independent geometric feature or split the axis rather than tuning numbers blindly.
2. **Worst-Case 1D Tolerance Loops**:
   - Personal and low-volume builds use **worst-case** stack-up (never statistical RSS):
     $$G_{\min} = \sum L_{+,\min} - \sum L_{-,\max} \ge C_{\text{req}}, \qquad G_{\max} = \sum L_{+,\max} - \sum L_{-,\min} \le G_{\text{max\_allow}}$$

### Layer 5: Assembly Sequence (DFA) & Process Selection (DFM / DfAM)
1. **Part Consolidation vs. Intentional DfAM Split (4 Criteria)**:
   Keep two adjacent components separate **if and only if** at least one applies:
   - (1) Relative motion during operation;
   - (2) Different material or physical isolation required;
   - (3) Separate removal required to assemble/service internal parts;
   - (4) **Digital-Fab Criterion #4**: Combining them forces primary bending tension across weak FDM Z-layer interfaces, creates massive internal support towers, or creates unmachinable CNC undercuts / impossible sheet-metal bends.
2. **Collision-Free Assembly Tree (`assembly_sequence`)**:
   - Specify an ordered list of steps from the base datum to the final service cover, each as `{"step", "part", "insert_dir", "twist_deg", "twist_axis", "twist_origin_mm", "fastener_ids", "service_cover"}` (the same keys as `audit_manifest.json`). `insert_dir` is the unit direction the part moves in as it goes in (it approaches from the `-insert_dir` side); the base part uses `[0, 0, 0]`. Verify that both the part and its fastening tool have a clear insertion path (`K5`).

---

## 3. Deterministic Engineering Synthesis Tools (`mnx_synth` / `scripts/synthesize.py`)

Run the applicable pre-CAD calculations before writing `model.py`. Record assumptions and verify them against the selected hardware.

| Subcommand / Function | Upstream Layer | Mechanical Theory Solved | Prevented Failure Modes |
|---|---|---|---|
| `drive` (`size_drive`) | L1 | Computes rotational inertia, gravity/friction load torque, and selects catalog actuators + reduction ratios meeting the required safety factor (default 2.5) | Stepper stalling, servo sagging, undersized drive torque |
| `mechanism` (`solve_mechanism`) | L2 | Computes exact shaft center distance $C$ matching commercial closed-loop GT2 belt tooth counts ($Z_1, Z_2, N_{\text{belt}}$), plus 2:1 linear/rotary bearing span limits | Non-existent belt lengths, linear racking/binding |
| `tolerance` (`solve_tolerance_and_dof`) | L2 / L4 | Checks 6-DOF liaison rank (under/over-constraint) and derives worst-case spacer/clearance `expr` formulas from `measured`, `supplier`, and `standard` tolerances | Rattling PCBs, overconstrained acrylic/bearings, stacked-up lid gaps |
| `fastener_beam` (`size_fastener_and_beam`) | L4 / L5 | Selects real JIS standard screw lengths (`M3x8, 10, 12...`), JIS tap drills, and counterbores from stack thickness; computes cantilever beam stress $\sigma = M/Z$ & deflection $\delta$ (with FDM Z-anisotropy) for bracket/snap-hook thickness | Non-standard screw lengths, snapping hooks, flexing motor brackets |
| `shop_limits` (`resolve_shop_limits`) | L5 | Resolves supplier-specific K-factor, min inner bend radius, min flange, punch-safe max flange height ratio, and min CNC internal corner radius into `params` root nodes | Post-modeling shop DFM rejection on meviy / JLCCNC / SendCutSend |

### 3.1 Synthesis requests and results

```text
<python> scripts/synthesize.py <tolerance|fastener_beam|drive|mechanism|shop_limits|bundle>
    (--input <file-or-> | --request '<JSON>') [--tier auto|free|pro]
    [--params <params/vNN.json> [--apply-params <proposed/vNN.json>]]
    [--out <report.json>] [--lang en|ja] [--json]
```

Pass one object to a single tool. For a bundle use tool names as keys. For example, save this as `request.json` and run `<python> scripts/synthesize.py bundle --input request.json --tier pro --json`.

```json
{
  "shop_limits": {"process": "fdm", "material": "petg", "nozzle_d_mm": 0.4},
  "tolerance": {"dof": {"root": "body", "parts": {"body": {"material_category": "thermoplastic"}}, "expected_dof": 0, "liaisons": []}},
  "fastener_beam": {"fasteners": [{"id": "lid", "thread": "M3", "target_kind": "insert", "through_parts_mm": [2.8]}]},
  "mechanism": {"belt": {"z1": 20, "z2": 20, "target_center_mm": 80}},
  "drive": {"mode": "rotary", "loads": [{"kind": "solid_cylinder", "mass_kg": 0.1, "radius_mm": 25}], "target_rpm": 1, "accel_time_s": 0.5, "friction_torque_n_mm": 1}
}
```

Use `--input -` for UTF-8 stdin or `<python> scripts/synthesize.py shop_limits --request '{"process":"sheet_metal","material":"a5052_h32","supplier":"meviy","thickness_mm":2}' --json`. The bundle evaluates sections in the order shown. Successful patches feed later sections, including `depends_params` in fasteners. Keep output paths distinct. Only `--apply-params` writes a merged parameter file after validation, evaluation and K7 checks. Reapplying the same patch replaces matching stack IDs. Both `--out` and `--json` give the full report. Without `--json`, stdout gives a summary.

- `auto` uses the bundled Pro module if present. Free runs evaluate `tolerance` and `fastener_beam`. A Free bundle marks requested Pro tools unverified. A standalone Pro tool requires Pro. Exit 0 means no blockers, 3 means blockers (report still written), 1 means input, tier or file error, 2 means incorrect CLI arguments.
- Rotary loads use `mass_kg`, optional `offset_mm`, and one shape: `solid_cylinder` (radius_mm), `hollow_cylinder` (outer_radius_mm, inner_radius_mm), `rect_plate_center` (a_mm, b_mm), `point_mass`, or `explicit_inertia` (inertia_kg_mm2, mass optional without offset). Specify eccentric gravity separately with `eccentric_mass_kg`, `cg_radius_mm`, `tilt_deg`. Friction and external torque default to zero. Omit `travel_deg` for continuous rotation.
- For `linear_belt` or `linear_leadscrew` supply `moving_mass_kg`, `incline_deg`, `guide_friction_coeff`, `drag_force_n`, `external_force_n`, `linear_speed_mm_per_s`, `accel_time_s`. Belt drives take `pulley_teeth`, pitch (default `pitch_mm=2`), optional `pulley_inertia_kg_mm2` and `stroke_mm`. Screws take `lead_mm`, `screw_efficiency` and optional `screw_inertia_kg_mm2`. They require continuous rotation.
- `ratios` defaults to [1] (motor speed / load speed), `efficiency` to 1. Specify transmission losses for geared drives. A `required_safety_factor` below 2.5 requires a nonempty `waiver_reason`, with 1.5 the absolute minimum. A null holding factor denotes zero gravity load.
- `candidates` defaults in order to `servo_sg90_4v8`, `servo_mg90s_4v8`, `stepper_28byj48_5v`, `stepper_nema17_40mm`, `stepper_nema17_48mm`. Use a custom object with `id`, `kind` (stepper or servo), `rated_torque_n_mm` (minimum available across the operating range), `holding_torque_n_mm`, `max_rpm`, `rotor_inertia_kg_mm2` (required for steppers) and optional `max_travel_deg`. Use the same shaft for all ratings.
- Built-in motors are **initial estimates**. Check torque curves, duty cycle and actual inertia before use. For the [28BYJ-48](https://www.tme.eu/Document/0c77683e3b13ecf365460a5c70431942/28BYJ_datasheet.pdf) the reference point is 120 Hz at 4096 steps/rev. Rotor inertia is an assumed 5 g disk of radius 5 mm reflected through 64:1 to the output. For the [40 mm](https://motionking.com/download/HB_Stepper_Motor_E.pdf) and [48 mm](https://files.omc-stepperonline.com/17HS19-2004D-E1K.pdf) NEMA 17 examples, screen at half the holding torque up to one revolution per second. This reserves half for unknown speed losses. For [SG90](https://towerpro.com.tw/product/sg90-analog/) and [MG90S](https://towerpro.com.tw/product/mg90s-3/) at 4.8 V, assume a linear drop to zero at no-load speed, capped at half stall torque, and neglect internal inertia.
- For belts set optional `min_center_mm`, `max_center_mm` and `available_belt_teeth` (required for non-2 mm pitch). For `bearing_spans` supply a list of objects with unique `id`, optional `current_span_mm`, and either `kind="linear_2to1"` with `force_distance_mm` or `kind="rotary_overhang"` with `overhang_mm`, `shaft_d_mm` and optional `radial_load_n`, `bearing_c0r_n`, `radial_clearance_mm`, `max_tip_runout_mm`.
- Shop inputs use `process`, `material`, optional `supplier`, `machine` and `param_prefix`. Use `thickness_mm` for sheet metal, laser and CNC routing. Supply `bend_angle_deg` for non-90° bends and `max_pocket_depth_mm`, `corner_r_mm` for milling. Library records take precedence by status and then material, machine, supplier. Check each fab item's source. Supplier tables cover only listed gauges and features. Remaining values use the starting points in `dfm-rules.md`. Confirm stock, tooling and local material restrictions separately. A ventilation flag never grants permission to laser a material.

### 3.2 Modular Executable Theory Cards (`mnx_core.theory` / `scripts/library.py theory`)

While `mnx_synth` handles tightly coupled multi-parameter solvers (e.g., 6-DOF rank checks, discrete GT2 belt sizing against catalog pulleys), modular engineering equations and lookup tables (O-ring glands, protective vent holes, EMC aperture limits, elastomer compression, snap-fit strain, packaging cushions, or user-supplied datasheets) use **Executable Theory Cards** stored as Markdown with machine-verified formulas, tables, and worked examples (`scripts/library.py theory`):

| Subcommand | Role | Deterministic Guardrails |
|---|---|---|
| `inspect <pdf_or_image>` | Extracts PDF TOC/headings and keyword/unit match pages via `pypdf` | Slices only the relevant 2–5 pages so LLM extraction avoids context bloat |
| `validate <card.md>` | Validates frontmatter (`id`, `domain`, `title`, `topics`, `processes`, `source` with page/table, `provenance`, `units`), variable bounds, safe AST expressions, and runs `test_cases` | Mechanically blocks registration unless every formula/lookup output matches the source's worked examples or table reference values |
| `register <card.md> [--dest user\|dev]` | Registers validated cards and rebuilds `index.json` | Rejects ID collisions (unless `--overwrite`), cards with the same domain, topics, inputs and outputs for overlapping processes (unless `--allow-parallel-topic`), missing sources, or unverified `test_cases` |
| `search` / `eval` | Searches cards on demand by topic/process and runs `<card_id> --inputs '{...}'` | Executes user-added and built-in formulas with the same safe AST evaluator as the parameter DAG (zero LLM mental math); `eval` re-runs `validate` first and rejects out-of-range inputs unless `--allow-out-of-bounds` (result marked `provisional`) |

- **3-Layer Theory Resolution**: `1. User library (~/.monozukuri-next/library/theory/)` (highest priority override) → `2. Bundled public fact cards` (`assets/theory_bundled/`, read-only; non-copyrightable physical laws and standard reference facts only) → `3. Dev-workspace research (research/mech_theory/, dev only)`. Layer 3 comes from `--dev-theory-dir`, then `MNX_DEV_THEORY_DIR` (an empty value turns it off), then `<ws>/research/mech_theory` when the plugin sits in `<ws>/repo/plugins/monozukuri-next`. A card that hides the same `id` in a lower layer reports them in `overrides_layers`. (Part lookup uses the separate **3-Stage Part Sourcing Order**.)

---

## 4. Schema for `design/spec_vNN.json`

```json
{
  "tier": 3,
  "flows": {
    "energy": "USB-C 5V -> driver_pcb -> stepper_28byj48 -> double_d_hub -> rotor -> flaps",
    "material": {"payload": "none", "min_cross_section_mm": null},
    "signal_and_io": {
      "homing": {"method": "hall_sensor_a3144_plus_magnet", "target_part": "rotor_left"},
      "external_interfaces": [
        {"id": "usb_c_power", "part": "driver_pcb", "dir": [0, 1, 0], "plug_w": 12.4, "plug_h": 6.6}
      ]
    }
  },
  "datums": {
    "root": "bottom_plate",
    "dfc": [
      ["bottom_plate", "side_left", "tab_slot_plus_m3"],
      ["side_left", "motor_bracket", "3x_m3_bolted"],
      ["motor_bracket", "stepper_28byj48", "2x_m3_ears"]
    ]
  },
  "joints_and_drives": [
    {
      "parent": "stepper_28byj48",
      "child": "rotor_left",
      "kind": "driven_rigid",
      "axis": "x",
      "drive_lock": "double_d",
      "center_yz": [0.0, 68.0]
    },
    {
      "parent": "bearing_608",
      "child": "rotor_right",
      "kind": "revolute",
      "axis": "x",
      "bearing_role": "non_locating",
      "range_deg": [0, 360]
    }
  ],
  "kcs": [
    {"id": "kc_stopper_overlap", "target_mm": [1.5, 3.0], "parts": ["top_stopper", "flaps_active"]},
    {"id": "kc_tiebolt_to_bearing", "min_mm": 1.5, "parts": ["rotor_tie_bolts", "bearing_holder"]},
    {"id": "kc_bezel_window", "kind": "window_aperture", "parts": ["bezel", "top_stopper"], "view_axis": "y", "measure_axis": "z", "section_plane": "X"}
  ],
  "assembly_sequence": [
    {"step": 1, "part": "bottom_plate", "insert_dir": [0, 0, 0]},
    {"step": 2, "part": "bottom_frame", "insert_dir": [0, 0, -1]},
    {"step": 9, "part": "rear_plate", "insert_dir": [0, -1, 0], "service_cover": true}
  ]
}
```

### 4.1 How `monozukuri-next-audit` reads this file

**Merged manifest first.** `build_version.py <project-dir> vNN` merges `project.json`, `params/vNN.json`, this file and the metadata returned by the paired helpers in `model.py` (`parts`, `keepouts`, `joints`, `fasteners`, `external_interfaces`) into `out/vNN/audit_manifest.json`. When that file exists, `run_audit.py <project-dir> --version vNN` builds its audit context from it (taking only `datums.root` from this file), so a standalone audit gives the same summary as the build. Re-run `build_version.py` after editing this file; until then the audit uses the previous merge. Merge rules for keys written here:
- `datums.resting_plane_z`: absent → `0.0` (the bottom face; a screw head below it is a `K3-protrusion` blocker), a number → that plane, `null` → no protrusion check. `datums.has_feet` (default `false`) is copied as is.
- Every part gets an explicit `is_pcb` (`false` unless set), so `K6` is not `unverified` in products without a board. `parts.<key>` here overrides the flags returned by `model.py`; a key with no solid in `model.py`, a different `role` / `process`, or an unknown flag is an error.
- Entries of `joints_and_drives`, `external_interfaces` and `fasteners` with the same `id` as a helper's metadata are merged: keys given on one side only are added, keys on both sides must agree (numbers within `1e-5` mm, `"kind": "unspecified"` gives way to a concrete kind), and a real disagreement is an error.
- `flows.material`, `flows.signal_and_io.homing`, `actuators`, `overlap_ok`, `assembly_sequence` and `kcs` are copied.

**Without a merged manifest** (before the first build, or a project without `model.py` output), `run_audit.py` builds its audit context from `project.json`, `params/vNN.json` and this file. It reads only these keys; the rest (`flows.energy`, `datums.dfc`, notes) is design record and is not checked:
- `tier` (when absent, `tier` of `project.json`), `flows.material` (the payload: `payload` of `"none"`, `"null"`, `"n/a"` or `"-"` means no named payload), `flows.signal_and_io.homing`, `flows.signal_and_io.external_interfaces`, `datums.root` (the `K4` datum and the main component of `K9-graph`) and `joints_and_drives`.
- `parts`, `overlap_ok`, `actuators`, `keepouts`, `fasteners`, `assembly_sequence` and `kcs`, in the same shape as the keys of `audit_manifest.json` (`../../monozukuri-next-audit/SKILL.md`).

Shorthands that only this file accepts (in both paths):
- `external_interfaces`: `dir`, `plug_w`, `plug_h` and `tongue_depth` stand for `direction`, `plug_w_mm`, `plug_h_mm` and `tongue_depth_mm` (giving both names is an error). `kind` defaults to `"unspecified"`.
- `joints_and_drives`: `id` defaults to `joint_01`, `joint_02`, ... in list order. `center_yz`, `center_xz` or `center_xy` (2 numbers) set those two coordinates of `origin_mm` and leave the third at `0`; give at most one of them, and not with `origin_mm`. An `axis` of `"x"`, `"y"` or `"z"` is accepted.
- `requires_service_cover` is not written here. Without `parts`, it is true when `assembly_sequence` names 2 or more parts other than fastener parts; with `parts`, it is true when 2 or more parts are neither reference nor fastener parts.
- `clr_fit` and the build envelope come from `fab` of `params/vNN.json`.

Some checks look at whether a key is present at all: an absent `joints_and_drives` makes `K9-rot` and `K10-sweep` `unverified` (`joints_and_drives: []` declares that there are none; for `K9-rot`, only when no rotary actuator is listed), and an absent `assembly_sequence` with 2 or more parts makes `K5` a blocker (`sequence_missing`). `K3` stays `unverified` until `fasteners` lists at least one fastener.

Only the merged manifest carries `datums.resting_plane_z` and `datums.has_feet`. Without it, `resting_plane_z` is unset (so `K3-protrusion` is `unverified` (`resting_plane_not_declared`) for every fastener with a `fastener_part` or `head_z_min_mm`; a fastener with neither is not measured and gives no finding) and `has_feet` is `false`. In both paths an explicit `requires_service_cover` and `fab_overrides.contact_tol_mm` (`0.15`) / `sweep_clearance_min_mm` (`2.5`) keep their defaults; to audit with other values, audit the exported STEP with a hand-written `audit_manifest.json` instead.
