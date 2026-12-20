# Automated Verification Specification: `K0`–`K12` (`checks-k0-k12.md`)

All check scripts are **deterministic, fact-only measurement engines**: they compute exact geometric quantities (volumes, distances, angles, radii, graph components) and emit `checks_report.json`. Rule evaluation maps facts against project `fab` values or cited supplier/standard limits into three severities:

- **`blocker`**: Physically invalid, un-assemblable, non-functional, or unmanufacturable. In `monozukuri-next-design`, `0 blockers` is required before releasing a version: AI auto-repairs implementation bugs in the background and consults the user with auto-section evidence and options on structural/kinematic/DFM design decisions.
- **`advisory`**: Manufacturable/functional with risk or tight margin (e.g., support needed on non-critical face, tight wrench swing). Shown on the review board with auto-cross-section.
- **`unverified`**: Required input metadata or B-rep geometry unavailable (e.g., auditing raw STL without STEP for CNC radius analysis). Never report `pass` when `unverified`.

---

## 1. Upstream, Interface & Assembly Checks (`K0`–`K10`)

### `K0` — Functional & Interface Completeness (Tier 2 / Tier 3)
- **Input**: `design/spec_vNN.json` + `parts` list.
- **Checks**:
  1. If any actuator is open-loop incremental (`stepper`, `continuous_servo`) and drives indexed positions, `flows.signal_and_io.homing.method` must be non-empty (`blocker` if missing).
  2. Every entry in `flows.signal_and_io.external_interfaces` must map to an existing `Keepout(kind="io_plug")` (`blocker` if missing).
  3. Every bearing sharing a shaft with $\ge 2$ bearings must declare `bearing_role` with at most one `"locating"` bearing per shaft (`blocker` if two `"locating"` bearings fight axially without compliant preload).
  4. Driven rotary/linear joints must declare commercial bearing/bushing/metal-shaft support (`blocker` if continuous/motorized motion relies on bare plastic-on-plastic rubbing). Torque safety factor $SF = \tau_{\text{rated}} / \tau_{\text{peak}}$: $SF < 1.5$ → **`blocker`**, $1.5 \le SF < 2.5$ → **`advisory`**, $SF \ge 2.5$ → pass; either torque missing → **`unverified`**.
  5. **`K0-kc`** (key characteristics in `kcs`):
     - `kind: "window_aperture"` (`parts: [window_part, occluder_part]`): project `window_part` along `view_axis` and take its inner openings; measure how far the projected `occluder_part` reaches into an opening along `measure_axis`. Protrusion > `max_mm` → **`blocker`**; without `max_mm`, protrusion $> 0.05\text{ mm}$ → **`advisory`**. `min_mm` / `target_mm` on a window KC → **`unverified`** (declare a separate `clearance_range` KC instead). The auto section is cut through the plane that holds both axes. `section_plane` (`"X"`, `"Y"` or `"Z"`) overrides it with the plane across that axis, at `section_coord_mm` when given.
     - `kind: "clearance_range"`: the gap along `measure_axis` (or the minimum surface distance without it) outside `min_mm` / `max_mm` → **`blocker`**; outside `target_mm: [lo, hi]` only → **`advisory`**.
     - A KC part that is not loaded, marked `is_reference`, or has an invalid mesh → **`unverified`**.

### `K1` — All-Pairs Static Interference & Minimum Clearance
- **Input**: Manufactured + COTS solids; `overlap_ok` pair whitelist (e.g., compressed foam gasket).
- **Algorithm**:
  1. Broad-phase 3D AABB overlap filter (expanded by `clr_fit`).
  2. Exact boolean intersection volume $V_{ij} = \text{vol}(A_i \cap A_j)$ via `manifold3d` (and B-rep `common` check on STEP).
  3. Minimum surface distance $d_{ij}$ on non-mating proximate pairs.
- **Thresholds**: $V_{ij} > 10^{-3}\text{ mm}^3$ (not in `overlap_ok`) → **`blocker`**. $0 < d_{ij} < C_{\text{min}}$ on non-contacting parts → **`advisory`**.

### `K2` & `K2-io` — COTS Max Envelope, Tool Access & External I/O Reach
- **Input**: `keepouts` list (`kind`: `"cots_max"`, `"wire_bend"`, `"wire_slack_bay"`, `"tool_access"` → `K2`; `"io_plug"` → `K2-io`).
- **Algorithm**:
  - For `"io_plug"`, build a stepped prism starting at the receptacle mating face on the PCB/module:
    - Tongue insertion segment + **overmold plug body** (e.g., USB-C `12.4 × 6.6 mm`) extending along insertion direction $\hat{u}$ beyond the assembly's outer bounding box.
  - Intersect every keepout solid against all non-parent enclosure/frame solids.
- **Thresholds**: Any intersection volume $> 10^{-3}\text{ mm}^3$ → **`blocker`** (directly catches ports recessed behind walls, blocked wrench sockets, or screwdriver shafts hitting adjacent drums).

### `K3` — Fastener Engagement, Blind Bottom-Out & Base Plane Protrusion
- **Input**: Fastener metadata from `fastener_pair` (or screw solids + pilot holes).
- **Measurements**:
  1. Tip clearance to blind hole bottom: $c_{\text{tip}} = L_{\text{hole}} - L_{\text{engagement}}$ (`blocker` if $c_{\text{tip}} < 0.3\text{ mm}$ → screw bottoms out before clamping).
  2. Thread engagement length $L_{\text{eng}}$:
     - Tapped directly (`target_kind: "tapped"`), by `target_material_category` (all 10 categories): `steel` / `stainless_steel` $1.0d$, `copper_alloy` $1.2d$, `thermoplastic` / `thermoset_resin` / `elastomer` / `wood_engineered` / `aluminum` / `acrylic` / `other` $1.5d$; shorter → **`blocker`**. A direct tap into `acrylic` also gets an **`advisory`** (it cracks).
     - Heat-set insert (`target_kind: "insert"`): $L_{\text{eng}} < L_{\text{insert}} - 0.5\text{ mm}$ → **`blocker`**; $L_{\text{insert}} - 0.5\text{ mm} \le L_{\text{eng}} < L_{\text{insert}}$ → **`advisory`**.
  3. Resting-plane protrusion: if assembly rests on $Z=0$ without feet, any screw head/nut with $z_{\min} < -0.05\text{ mm}$ → **`blocker`** (scratches desk / rocks housing).
  4. Hole-to-edge distance on acrylic/sheet plates (`blocker` if $< 1.5 d_{\text{hole}}$ on brittle acrylic).

### `K4` — Unconstrained Translational Play (Rattle Check)
- **Input**: Parts held by enclosure capture rather than rigid fasteners/adhesives. A part in a fastener group of 2 or more parts (`target_part` + `through_parts`), the child or a `moving_parts` entry of any joint (including `kind: "rigid"`), and the datum part are skipped.
- **Algorithm**: Binary-search translate part along $+X, -X, +Y, -Y, +Z, -Z$ in `[0, 20.0 mm]` until `K1` collision $> 0$.
- **Thresholds**: Free play $> 1.0\text{ mm}$ on functional alignment parts (PCBs, optical windows, sensors) → **`blocker`**; on loose trays/covers → **`advisory`**.

### `K5` — Assembly Sequence & Insertion / Service Path
- **Input**: `assembly_sequence` entries `{"step", "part", "insert_dir", "twist_deg", "twist_axis", "twist_origin_mm", "fastener_ids", "service_cover"}`. `insert_dir` is the unit direction the part moves in as it goes in.
- **Algorithm**:
  1. Incrementally accumulate assembled set $S_{k-1} = \{P_1, \dots, P_{k-1}\}$.
  2. Sweep $P_k$ along `+insert_dir` from outside $S_{k-1}$'s bounding box (on the `-insert_dir` side) to its final pose in $N$ steps (plus twist steps for bayonet locks), checking intersection against $S_{k-1}$.
  3. Verify at least one panel/cover marked `service_cover: true` can be removed last without colliding with internal subassemblies.
- **Thresholds**: Path collision $> 10^{-2}\text{ mm}^3$ → **`blocker`**.

### `K6` — PCB & Solder-Lead 3D Clearance
- **Input**: Imported KiCad `.step` board or parametric PCB + THT lead keepout (`3.5 mm` below board unless clipped/measured) + conductive chassis flag.
- **Thresholds**: Collision `> 0` → **`blocker`**; clearance to metal sheet/chassis `< 1.5 mm` without insulating sheet → **`blocker`**.

### `K7` — Parameter DAG Acyclicity & Stale Dependency Detection
- **Input**: `params/vNN.json` (`expr` AST references + fixed values' `depends` / `verified_with` / `decoupled_from`) and, when the file declares `"parents": ["<pver>"]`, the parent version `params/<pver>.json`.
- **Checks** (`mnx_core.params_dag.check_k7`; each finding has `parts` like `"param:<key>"` and `location_mm: null`):
  1. **`K7-cycle`** → **`blocker`**: a cycle in the parameter dependency graph (coupled loop); `measured.cycle_path` holds the shortest cycle, rotated to start at its smallest key.
  2. **`K7-stale`** → **`blocker`**: a fixed value whose `verified_with[u]` no longer matches the current upstream value (`|P[u] - verified_with[u]| > max(1e-6, 1e-6·|P[u]|)`), or, against the parent version, a value that kept its number after an upstream it used to depend on changed and the dependency was dropped. An intended cut passes only with `decoupled_from` naming that upstream and an updated `basis`. `sync_verified_with` refreshes `verified_with` after re-checking.
  3. **`K7-parent`**: the declared parent file is missing (**`blocker`** when the parent is required, otherwise **`unverified`**), invalid, or has a different `version` (**`blocker`**).

### `K8` — Solid Validity, Mesh Watertightness & Real Bounding-Box Envelope
- **Input**: Per-part B-rep solids + STL meshes + `print_up` / stock orientation + machine/supplier build limits.
- **Checks**:
  1. OpenCascade `BRepCheck_Analyzer(solid).IsValid()` and `trimesh.is_watertight` → **`blocker`** if false.
  2. Rotate manufactured parts (`print != False`) into fabrication orientation and compare `extents` against `bed_x/y/z`, `laser_x/y`, or supplier max envelope → **`blocker`** if exceeded.

### `K9-graph` — Liaison Connectivity (Floating Part Check)
- **Input**: All assembly parts.
- **Algorithm**: Build an undirected `networkx.Graph` where an edge $(i, j)$ exists iff surface distance $d_{ij} \le 0.15\text{ mm}$ or a `Joint` / fastener connects $i$ and $j$.
- **Thresholds**: Number of connected components $> 1$ (excluding explicit external reference objects) → **`blocker`** (catches unfastened bezels, floating clamps, detached covers).

### `K9-rot` — Positive Torque Transmission (Spinning Shaft Check)
- **Input**: Every joint declared with `kind: "driven_rigid"` (`parent` = driver, `child` = follower, `axis`, `drive_lock`).
- **Algorithm**: Hold `driver` fixed and rotate `follower` around `axis` by $\Delta\theta \in \{\pm 3^\circ, \pm 10^\circ, \pm 25^\circ, \pm 45^\circ\}$. Compute boolean intersection volume $V(\Delta\theta) = \text{vol}(\text{driver} \cap \text{rot}(\text{follower}, \Delta\theta))$ and subtract the initial overlap $V_0 = V(0^\circ)$.
- **Thresholds**:
  - `drive_lock` missing, `""` or `"none"` (a round bore) → **`blocker`**.
  - Form-fit lock (`double_d`, `single_d`, `keyway`, `spline`, `cross_pin`): if $\max_{\Delta\theta > 0}(V - V_0)$ or $\max_{\Delta\theta < 0}(V - V_0)$ is $< 10^{-2}\text{ mm}^3$ → **`blocker`** (the shaft spins in a round bore, or a round shaft is only press-fitted).
  - If `drive_lock == "set_screw_flat"`, verify set-screw pilot hole intersects the shaft's flat normal.

### `K10-sweep` & `K10-hole` — Dynamic Motion Sweep & Payload Retention
- **`K10-sweep`**:
  - For each moving subassembly (including attached fasteners like rotor tie-bolts!), union poses sampled across `[min, max]` (e.g., every $10^\circ$ + analytic `revolve` outer torus of protruding features) and intersect against all stationary parts.
  - Intersection $> 10^{-2}\text{ mm}^3$ → **`blocker`** (catches tie-bolt heads hitting bearing holders, flaps hitting top plates, bayonet corners jamming).
- **`K10-hole`**:
  - Project drain/ventilation openings onto 2D and compute maximum inscribed circle diameter $d_{\text{insc}}$ via polygon medial-axis / distance transform. If $d_{\text{insc}} \ge d_{\text{min\_payload}}$ → **`blocker`**.

---

## 2. Multi-Process B-rep DFM Analyzers (`K11`–`K12`)

### `K11` — CNC Machining B-rep Analyzer (`process in ("cnc_mill", "cnc_turn")`)
Inspects exact OpenCascade B-rep faces/edges:
1. **Sharp Internal Pocket Corners**: Identify concave interior edges shared by two non-coplanar faces with dihedral angle $< 180^\circ$ that are NOT relieved by a cylindrical fillet along the tool approach axis → **`blocker`**.
2. **Small Concave Fillet Radius & Pocket Aspect Ratio**: Measure radius $R_c$ and axial length $L$ of all concave `GeomAbs_Cylinder` faces. Report $D_{\text{max\_tool}} = 2 R_c$ and $L / (2 R_c)$ (`blocker` if $R_c < R_{\text{min\_supplier}}$; `advisory` if $L / (2 R_c) > 4$, `blocker` if $> 6$).
3. **6-Direction Tool Visibility (Undercuts)**: Ray-sample non-planar/machined faces along $\pm X, \pm Y, \pm Z$. Faces occluded from all declared setup directions → **`blocker`** (3-axis undercut).
4. **Minimum Wall Thickness**: Opposing parallel/cylindrical face pair distance `< min_wall(material)` → **`blocker`**.
5. **Tap Pilot Diameter & Hole Callout Alignment**: Every hole declared `"tapped"` in `hole_callouts` must match the exact **JIS tap pilot drill diameter** (`d_tap`, not nominal thread diameter) in the B-rep geometry (`blocker` if modeled at nominal major diameter).

### `K12` — Sheet Metal B-rep & Flat-Pattern Analyzer (`process == "sheet_metal"`)
1. **Thickness Uniformity**: Verify primary opposing sheet faces share uniform thickness $t \pm 0.01\text{ mm}$ → **`blocker`** if variable thickness is modeled without PEM hardware separation.
2. **Minimum Bend Radius**: Extract inner cylindrical bend faces and verify $R_i \ge R_{i,\min}(t, \text{alloy})$ → **`blocker`** if violated.
3. **Hole-to-Bend Distance**: For every inner loop (hole/slot) on a planar flange, compute minimum distance $d_{\text{bend}}$ to adjacent cylindrical bend tangent edges. If $0 < d_{\text{bend}} < 2t + R_i$ (and loop is not an intentional bend relief) → **`advisory`** (`blocker` if $< t + R_i$).
4. **Minimum Flange Length**: Distance from outer free edge to bend tangent $< 4t$ → **`advisory` / `blocker`** (per supplier table).
5. **Unfold Self-Intersection**: Unfold planar + cylindrical face tree into 2D `shapely` polygons using K-factor bend allowance; if unfolded flanges overlap ($\text{area}(F_a \cap F_b) > 10^{-3}\text{ mm}^2$) → **`blocker`**.
6. **Brake Tooling / Punch Collision Ratio**: Check U-channel flange height vs. base width ($H_{\text{flange}} > W_{\text{base}}$) and aggressive return flanges against standard brake punch clearance (`blocker` / `advisory` per supplier profile).

---

## 3. Output Format (`out/vNN/checks_report.json`)

```json
{
  "version": "v01",
  "summary": {"blocker": 0, "advisory": 1, "pass": 14, "unverified": 0},
  "findings": [
    {
      "id": "K11",
      "severity": "advisory",
      "parts": ["motor_mount_cnc"],
      "location_mm": [-32.0, 14.0, 68.0],
      "measured": {"concave_radius_mm": 1.6, "pocket_depth_mm": 14.0, "ld_ratio": 4.38},
      "rule": {"source": "MISUMI meviy CNC Guideline (2026)", "limit": "L/D <= 4.0 recommended, <= 6.0 max"},
      "suggested_action": "Increase pocket corner radius from R1.6 to R2.0 (phi 4mm endmill, L/D = 3.5) if mating clearance permits.",
      "auto_section": "views/section_K11_001.png",
      "finding_key": "K11:motor_mount_cnc:001",
      "resolution_mode": "design_decision"
    }
  ]
}
```

`location_mm` and `auto_section` are `null` for checks that have no place in the model (`K7`, and `K0` except `K0-kc`); `parts` may be empty for findings about the whole project. `auto_section` is `views/section_<finding_id>_<NNN>.png` (`.svg` without Chromium), relative to the report folder.

`finding_key` (`<id>:<sorted parts joined by +, or project>:<NNN>`) and `resolution_mode` (`missing_context`, `auto_repair` or `design_decision`) are added at the top level of each finding by `assemble_checks_report`; they are not repeated inside `measured`.
