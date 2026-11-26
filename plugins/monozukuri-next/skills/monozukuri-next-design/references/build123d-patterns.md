# `build123d` Top-Down Modeling & Paired Interface Patterns (`build123d-patterns.md`)

All native `monozukuri-next` projects express geometry in `model.py` using **build123d** (Algebra mode preferred for clean functional composition; Builder mode allowed for localized complex sketches).

---

## 1. Mandatory 4-Section Structure of `model.py`

Never scatter hardcoded numeric offsets (`+ 8.0`, `- 3.2`) across individual parts. Structure every `model.py` into four explicit sections:

```python
from types import SimpleNamespace
from build123d import *
from mnx_cad import (
    PartEntry, Keepout, fastener_pair, shaft_hub_pair,
    bearing_seat_pair, io_cutout_pair, tab_slot_pair, sheet_metal_part,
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
  - For FDM bed-contact faces, add a `0.4–0.8 mm × 45°` chamfer on the bottom outer perimeter to suppress elephant's foot (`fab-requirements`).
  - For CNC pockets, fillet all vertical internal corners to `radius >= P.cnc_min_tool_r` (e.g., `1.6 mm` for a $\phi 3\text{ mm}$ endmill so tool engagement stays smooth without $90^\circ$ dwell chatter).

---

## 3. Paired Interface Helpers (`mnx_cad` Standard Signatures)

To prevent alignment drift between mating parts, never cut a hole on Part A and independently compute a boss or shaft on Part B. Always call a paired helper that mutates/returns both sides from a single `Location` or `Axis`:

### 3-1. `fastener_pair`
```python
part_through, part_target, hw_solid, tool_keepout = fastener_pair(
    part_through=side_left,
    part_target=motor_bracket,
    loc=Location((-58.0, y, z), (0, 90, 0)),
    size="M3",
    length=10.0,
    head="socket",            # "socket" (ISO 4762) | "pan" | "countersunk" | "hex"
    recess="counterbore",     # "none" | "counterbore" | "countersink"
    target_kind="insert",     # "insert" | "tapped" | "nut_trap" | "clearance_nut"
    fab=P,                    # Supplies screw_clear, insert_hole, insert_len
)
```
- Automatically prevents bottoming out (`K3`), checks edge distance (`>= 1.5 * d` on acrylic), checks $Z < 0$ base protrusion, and emits a driver/wrench access cylinder (`tool_keepout`).

### 3-2. `shaft_hub_pair`
```python
hub_part = shaft_hub_pair(
    hub_part=rotor_left,
    axis=skel.shaft_axis,
    hub_span=(-31.0, -19.0),
    shaft_d=5.0,
    drive="double_d",         # "double_d" | "single_d" | "keyway" | "set_screw_flat" | "cross_pin"
    flat_across=3.0,          # 28BYJ-48 standard: phi 5mm shaft, 3.0mm across double-D flats
    fit_clr=P.clr_fit,
)
```
- Cuts an exact double-D (or keyed/set-screw) bore oriented to match the shaft's rotation angle, guaranteeing `K9-rot` passes on the first build.

### 3-3. `bearing_seat_pair`
```python
housing_part, shaft_part, brg_solid = bearing_seat_pair(
    housing_part=bearing_holder,
    shaft_part=rotor_right,
    axis=skel.shaft_axis,
    x_pos=32.0,
    designation="608ZZ",      # ID=8, OD=22, W=7
    role="non_locating",      # "locating" (captured) | "non_locating" (axial float)
    fab=P,
)
```
- Automatically adds inner-ring vs. outer-ring step reliefs (`shoulder_od` / `bore_relief_id`) so the stationary housing never rubs the rotating inner ring (and vice versa).

### 3-4. `io_cutout_pair`
```python
rear_plate, plug_keepout = io_cutout_pair(
    panel_part=rear_plate,
    port_face_loc=pcb_usb_face_loc,   # Exact Location of receptacle mouth on PCB
    port_kind="usb_c",                # Overmold keepout 12.4 x 6.6 mm + tongue insertion depth
    panel_clr=0.8,
)
```
- Cuts the panel opening directly from the projected connector axis and verifies that the receptacle face is close enough to the outer surface of `rear_plate` for the cable plug shoulder to seat fully (`K2-io`).

### 3-5. `tab_slot_pair` & 2D Kerf Compensation
- Model 3D plates at **real measured thickness** (`P.t_sheet`) and nominal geometry in 3D `STEP`.
- When exporting `mfg/cut2d/*.svg` and `*.dxf`, `export_cut2d()` projects planar faces, applies `slot_fit` adjustment to mating slots, offsets outer contours outward by $+k/2$ and inner holes inward by $-k/2$ (when `kerf_mode="precompensated"`, or leaves `0` with explicit note when `kerf_mode="slicer_lightburn"` — never both!), and separates `CUT_INNER`, `CUT_OUTER`, and `ENGRAVE` by layer/color.

### 3-6. Sheet Metal Modeling & Unfolding (`sheet_metal_part`)
- Construct bent brackets from constant-thickness `t` planar flanges joined by cylindrical bends of inner radius $R_i \ge R_{i,\min}(t, \text{material}, \text{supplier})$.
- Always construct **bend reliefs** (rectangular or obround notches of width $\ge t$ and depth $\ge R_i + t$) wherever a bend terminates inside an edge.
- Compute flat-pattern bend allowance using neutral-axis K-factor:
  $$BA = \theta_{\text{rad}} \cdot (R_i + K \cdot t)$$
  Emit both the 3D bent `STEP` (`mfg/sheet_metal/<key>.step`) and the unfolded 2D `DXF` (`mfg/sheet_metal/<key>_flat.dxf` with `OUTER_CUT`, `INNER_CUT`, `BEND_UP`, `BEND_DOWN` layers).

---

## 4. Assembly Joints (`RigidJoint` / `RevoluteJoint` / `LinearJoint`)

Attach `build123d` joints directly to parts so static positioning, exploded views, and `K10-sweep` dynamic checks share one source of truth:

```python
RigidJoint("mount_a", to_part=side_left, joint_location=Location((-55, 0, 68)))
RigidJoint("mount_b", to_part=motor_bracket, joint_location=Location((0, 0, 0)))
side_left.joints["mount_a"].connect_to(motor_bracket.joints["mount_b"])

RevoluteJoint("drum_axis", to_part=bearing_608, axis=skel.shaft_axis, angular_range=(0, 360))
```
