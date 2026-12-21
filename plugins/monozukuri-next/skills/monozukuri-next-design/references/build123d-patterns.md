# `build123d` Top-Down Modeling & Paired Interface Patterns (`build123d-patterns.md`)

All native `monozukuri-next` projects express geometry in `model.py` using **build123d** (Algebra mode preferred for clean functional composition; Builder mode allowed for localized complex sketches).

---

## 1. Mandatory 4-Section Structure of `model.py`

Never scatter hardcoded numeric offsets (`+ 8.0`, `- 3.2`) across individual parts. Structure every `model.py` into four explicit sections:

```python
from types import SimpleNamespace
from build123d import *
from mnx_cad import (
    PartEntry, Keepout, catalog_part, extrusion_frame, gt2_pulley,
    fastener_pair, shaft_hub_pair, bearing_seat_pair, io_cutout_pair,
    tab_slot_pair, lip_groove_pair,
)

def build_project(prm) -> dict:
    P = prm.P  # Evaluated parameter namespace (roots + fab + evaluated DAG exprs)

    # =========================================================================
    # 1. MASTER SKELETON & DATUMS (No solids yet — pure coordinate & KC math)
    # =========================================================================
    skel = SimpleNamespace(
        in_x0=-P.inner_w / 2,
        in_x1=+P.inner_w / 2,
        shaft_axis=Axis((0, P.rotor_y, P.rotor_z), (1, 0, 0)),
        rear_wall_inner_y=+P.inner_d / 2,
    )
    # Place PCB directly from the rear wall datum so USB-C reach is guaranteed by construction:
    skel.usb_face_y = skel.rear_wall_inner_y + P.t_rear - P.usb_recess

    # =========================================================================
    # 2. COTS PARTS & KEEPOUT ENVELOPES (Max datasheet dims + plug/tool space)
    # =========================================================================
    # ...

    # =========================================================================
    # 3. CUSTOM PARTS & PAIRED INTERFACES (Simultaneous mating operations)
    # =========================================================================
    # ...

    # =========================================================================
    # 4. ASSEMBLY JOINTS & PART METADATA
    # =========================================================================
    return {
        "skeleton": skel,
        "parts": [...],       # List[PartEntry]
        "keepouts": [...],    # List[Keepout] (evaluated in K2 / K10, toggleable in viewer)
        "flat_patterns": {},  # part_key -> 2D Sketch/Compound for laser / sheet-metal DXF/SVG
    }
```

---

## 2. Algebra Mode Idioms & Topological Selection (`build123d`)

Prefer Algebra mode (`Part() + Box(...) - Cylinder(...)`) over deeply nested `with BuildPart():` blocks when combining mating features across multiple parts:

- **Alignment**: Always pass explicit `align=(Align.CENTER, Align.CENTER, Align.MIN)` instead of relying on implicit center alignment when building from datum planes ($Z=0$).
- **Topological Fillets & Chamfers**:
  - Apply fillets and chamfers **last**, after structural booleans and paired interface cuts.
  - Filter edges deterministically (`part.edges().filter_by(Axis.Z)` or `part.faces().sort_by(Axis.Z).first.edges()`) rather than fragile index slicing (`edges()[7]`).
  - For FDM bed-contact faces, add a `0.4–0.8 mm × 45°` chamfer on the bottom outer perimeter to suppress elephant's foot (`dfm-rules.md`).
  - For CNC pockets, fillet all vertical internal corners to `radius >= P.cnc_min_tool_r` (e.g., `1.6 mm` for a $\phi 3\text{ mm}$ endmill so tool engagement stays smooth without $90^\circ$ dwell chatter).
- **Industrial Design & Enclosure Aesthetics Hygiene**:
  - **Flush or Hidden Fasteners**: Sink visible screw heads flush using `recess="counterbore"` / `"countersink"`, or fasten from the bottom/rear face so bare pan/socket heads do not protrude awkwardly on primary front/top faces.
  - **Concentric Uniform Wall Fillets**: When rounding outer corners of hollow boxes, keep inner fillet radius consistent with wall thickness ($R_{\text{outer}} = R_{\text{inner}} + t_{\text{wall}}$) rather than thinning corners.
  - **Functional Chamfer vs. Exterior Fillet Separation**: Reserve small chamfers ($0.4\text{–}0.8\text{ mm} \times 45^\circ$) for assembly lead-ins and FDM bed contact, and reserve smooth fillets ($R \ge 1.5\text{–}3.0\text{ mm}$) for gripped/exterior edges and stress-relief transitions.

---

## 3. Paired Interface Helpers (`mnx_cad` Standard Signatures)

To prevent alignment drift between mating parts, never cut a hole on Part A and independently compute a boss or shaft on Part B. Always call a paired helper that mutates/returns both sides from a single `Location` or `Axis`:

### 3-1. `fastener_pair`
```python
res = fastener_pair(
    part_through=side_left,
    part_target=motor_bracket,
    loc=Location((-58.0, y, z), (0, 90, 0)),
    size="M3",
    length=10.0,
    head="socket",            # "socket" (ISO 4762) | "pan" | "countersunk" | "hex"
    recess="counterbore",     # "none" | "counterbore" | "bridge_counterbore" | "countersink"
    target_kind="insert",     # "insert" | "tapped" | "nut_trap" | "through_nut"
    fab=P,                    # Supplies hole_xy_comp, insert_hole_<size>, insert_len_<size>
)
# Returns FastenerPairResult(part_through, part_target, hw_solid, tool_keepout, hole_callouts, fastener_meta)
```
- Automatically prevents bottoming out (`K3`), checks recess wall thickness, checks $Z < 0$ base protrusion, and emits an outward driver/wrench access cylinder (`res.tool_keepout`) plus `K3` metadata (`res.fastener_meta`).
- **CNC / Sheet-Metal Tap Drill & Callout Generation**: When `target_kind="tapped"` on CNC or sheet-metal parts, cut the B-rep solid at the exact **JIS tap pilot drill diameter** (e.g., `2.5 mm` for M3, `3.3 mm` for M4) rather than nominal thread diameter so automatic supplier recognition (e.g., MISUMI meviy) succeeds, and auto-record `HoleCallout` entries in `res.hole_callouts` for `hole_callouts.json` and tolerance `PDF` sheets.

### 3-2. `shaft_hub_pair`
```python
hub_part, drive_joint, hole_callouts = shaft_hub_pair(
    hub_part=rotor_left,
    axis=skel.shaft_axis,
    hub_span=(-31.0, -19.0),
    shaft_d=5.0,
    drive="double_d",         # "double_d" | "single_d" | "keyway" | "set_screw_flat" | "cross_pin" | "spline"
    flat_across=3.0,          # 28BYJ-48 standard: phi 5mm shaft, 3.0mm across double-D flats
    fit_clr=P.clr_fit,
)
# Returns Tuple[Any, JointEntry, Tuple[HoleCallout, ...]]
```
- Cuts an exact double-D (or single-D / keyway / set-screw / cross-pin / spline) bore oriented to match the shaft's rotation angle and emits a `driven_rigid` `JointEntry` (and tap `HoleCallout` for `set_screw_flat`), guaranteeing `K9-rot` passes on the first build. Bare round bores (`drive="none"` / `"round"`) and clearance-swallowed flats are rejected at generation time.

### 3-3. `bearing_seat_pair`
```python
res = bearing_seat_pair(
    housing_part=bearing_holder,
    shaft_part=rotor_right,
    axis=skel.shaft_axis,
    pos_along_axis=32.0,
    designation="608zz",      # ID=8, OD=22, W=7
    role="non_locating",      # "locating" (captured) | "non_locating" (axial float)
    fab=P,
)
# Returns BearingSeatResult(housing_part, shaft_part, brg_solid, joint_entry, hole_callouts)
```
- Automatically adds inner-ring vs. outer-ring step reliefs (`inner_shoulder_od_mm` / `outer_shoulder_id_mm`) so the stationary housing never rubs the rotating inner ring (and vice versa).
- For CNC housings, records `H7` / `g6` fit specifications and bore location into `res.hole_callouts` so supplier ordering and tolerance `PDF` sheets specify exact bearing fits without ambiguity.

### 3-4. `io_cutout_pair`
```python
res = io_cutout_pair(
    panel_part=rear_plate,
    port_face_loc=pcb_usb_face_loc,   # Exact Location of receptacle mouth on PCB (+Z outward, +Y up)
    port_kind="usb_c",                # Overmold keepout 12.4 x 6.6 mm + tongue insertion depth
    panel_clr=0.8,
)
# Returns IoCutoutResult(panel_part, plug_keepout, measured_wall_recess_mm, reach_ok, interface_meta)
```
- Cuts the panel opening directly from the projected connector axis, verifies that the receptacle face is close enough to the outer surface of `rear_plate` for the cable plug shoulder to seat fully (`K2-io`), and returns `res.plug_keepout` (`stepped_prism`) and `res.interface_meta` (`K0` external interface).

### 3-5. `tab_slot_pair` & 2D Kerf Compensation
- Model 3D plates at **real measured thickness** (`P.t_sheet`) and nominal geometry in 3D `STEP`, applying `slot_fit_mm` directly inside `tab_slot_pair` (plus `cnc_2d` dogbone reliefs and `acrylic` corner fillets).
- `FlatPatternEntry.slot_fit_mm` is **metadata-only** (recording the fit already applied to the geometry); 2D exporters never re-offset `slot_fit_mm` to prevent double compensation.
- When exporting `mfg/cut2d/*.svg` (`export_free_formats`) or `mfg/cut2d/*.dxf` (`export_pro_formats`), apply outer $+k/2$ and inner $-k/2$ kerf compensation only when `kerf_mode="precompensated"` (or leave `0` when `kerf_mode="slicer_lightburn"` — never both!), reject collapsed or escaping holes, block `laser_safe=False` materials, and separate `CUT_OUTER`, `CUT_INNER`, and `ENGRAVE` by layer/color.

### 3-6. Sheet Metal Modeling & Unfolding (`sheet_metal_part`)
- Construct bent brackets from constant-thickness `t` planar flanges joined by cylindrical bends of inner radius $R_i \ge R_{i,\min}(t, \text{material}, \text{supplier})$.
- Always construct **bend reliefs** (rectangular or obround notches of width $\ge t$ and depth $\ge R_i + t$) wherever a bend terminates inside an edge.
- Compute flat-pattern bend allowance using neutral-axis K-factor:
  $$BA = \theta_{\text{rad}} \cdot (R_i + K \cdot t)$$
  Emit both the 3D bent `STEP` (`mfg/sheet_metal/<key>.step`) and the unfolded 2D `DXF` (`mfg/sheet_metal/<key>_flat.dxf` with `OUTER_CUT`, `INNER_CUT`, `BEND_UP`, `BEND_DOWN` layers).

### 3-7. `lip_groove_pair` (Split-Enclosure Stepped Lip & Groove)
```python
lower_shell, upper_shell = lip_groove_pair(
    lower_part=case_bottom,
    upper_part=case_top,
    split_plane=Plane.XY.offset(P.split_z),
    lip_h=1.5,
    lip_w=1.2,
    reveal_gap=0.4,           # Exterior shadow reveal seam so split misalignment never looks sloppy
    clr_fit=P.clr_fit,
)
```
- Eliminates plain flat-butt split seams that show unsightly gaps or lateral shift on enclosures.

---

## 4. Assembly Joints (`RigidJoint` / `RevoluteJoint` / `LinearJoint`)

Attach `build123d` joints directly to parts so static positioning, exploded views, and `K10-sweep` dynamic checks share one source of truth:

```python
RigidJoint("mount_a", to_part=side_left, joint_location=Location((-55, 0, 68)))
RigidJoint("mount_b", to_part=motor_bracket, joint_location=Location((0, 0, 0)))
side_left.joints["mount_a"].connect_to(motor_bracket.joints["mount_b"])

RevoluteJoint("drum_axis", to_part=bearing_608, axis=skel.shaft_axis, angular_range=(0, 360))
```

---

## 5. Built-in Standard Hardware Catalog (`mnx_core.catalog`)

Always pull standard mechanical elements from the offline built-in `mnx_core.catalog` before hand-coding placeholder shapes or relying on external STEP files:
- **Fasteners & Positioning (`JIS` / `ISO`)**: M2–M6 socket cap (`ISO 4762` / `JIS B 1176`), pan/countersunk screws, hex nuts, washers, heat-set inserts, hex standoffs, dowel pins, C/E retaining rings (bundled with tap drill, clearance, counterbore, and wrench keepout metadata).
- **Rotary & Linear Motion**: 600 / 680 / 690 series deep-groove ball bearings (`608ZZ`, `623ZZ`, `688ZZ`, `693ZZ`), `LMU` linear bushings, precision round / single-D / double-D shafts.
- **Structural Frame & Drive**: `2020` / `2040` aluminum extrusion profiles (5 mm / 6 mm T-slots) with drop-in T-nuts and corner brackets; `GT2` (2 mm pitch) timing pulleys and belt reference dimensions.
- **Common Actuators & Standard I/O**: `NEMA17`, `28BYJ-48`, `SG90`/`MG90S` servos, and standard `USB-C` / DC barrel / tactile switch cutouts with overmold plug keepouts.
