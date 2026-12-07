# Multi-Process DFM Rules & Provenance Standards (`dfm-rules.md`)

## 0. Evidence & Provenance Hierarchy

Every manufacturing limit or clearance stored in `params/vNN.json` (`fab`) or cited in an audit report MUST carry an explicit provenance status:

1. **`measured`** — Measured by the user on the exact target machine, material lot, and settings using `coupons.py` (highest authority for self-owned machines).
2. **`supplier`** — Published capability table of the chosen rapid-manufacturing supplier (e.g., MISUMI meviy, JLCCNC, JLC3DP, SendCutSend) with URL/doc version and access date.
3. **`standard`** — National/international engineering standard (`JIS B 1001`, `JIS B 0401`, `ISO 2768-mK`, `ISO 4762`).
4. **`guideline`** — Machine/material vendor design guide (Ultimaker, Formlabs, Trotec, Prusa, ACRYLITE).
5. **`initial`** — Conservative starting value (a rule of thumb) used only until coupons or supplier specs are locked. Never present an `initial` value as a universal physical law. `rule_of_thumb` is not a valid status value.

---

## 1. FDM 3D Printing (`fdm`)

| Feature | Starting Baseline | Status | Notes & Coupon / Redesign Rule |
|---|---|---|---|
| Fit clearance (per side) | Press `0.05–0.10 mm`, Snug/Locating `0.20 mm`, Sliding/Revolute `0.35–0.40 mm` | `guideline` | Measure with 3-step fit coupon (`coupons.py`) on actual printer + filament |
| Vertical hole shrinkage | `+0.15 to +0.20 mm` on diameter (or slicer X-Y hole compensation — **never both**) | `initial` | Verify sign and magnitude once per printer |
| Overhang angle | `>= 45°` from horizontal without support | `guideline` | Use 45° roof/teardrop top on horizontal holes & slots (`> 3 mm`) |
| Bridge span | `<= 5.0 mm` conservative (`<= 10 mm` tuned) | `guideline` | Above limit, add 45° arch/roof or local sacrificial rib |
| Min wall / pin | Wall `>= 2 × nozzle_d` (`0.8 mm` min, `1.6 mm` structural); vertical pin `>= 5.0 mm` | `guideline` | Replace thin printed pins `< 4 mm` with steel dowel pins or M2/M3 screws |
| Heat-set insert (M2 / M2.5 / M3 / M4) | Pilot `3.2 / 4.0 / 4.0–4.3 / 5.6 mm`; min wall `1.3 / 1.6 / 1.6 / 2.1 mm`; depth `L + 1.0 mm` | `guideline` (CNC Kitchen / ruthex) | Measure 4.0–4.4 mm coupon for M3 |
| Anisotropy & thermal | Z-interlayer tensile strength is weakest; PLA softens near `55–60 °C` (HDT `~57 °C`) | `measured` / `guideline` | Align bending tension in XY plane (split & print flat if needed). Use PETG/ASA/PC/metal for outdoor, vehicle, or motor-heat (`> 50 °C`) parts |

---

## 2. SLA / DLP & SLS / MJF Additive (`sla`, `sls`)

| Feature | SLA / DLP Resin Baseline | SLS / MJF Nylon (PA12) Baseline | Notes |
|---|---|---|---|
| Min supported / unsupported wall | `0.6 mm` / `1.0 mm` | `0.8 mm` (`1.5 mm` structural) | Check JLC3DP / Formlabs resin sheet |
| Moving / assembly clearance (per side) | `0.15–0.25 mm` | `0.30–0.50 mm` (unfused powder escape) | Captive joints in SLS need `>= 0.5 mm` gap |
| Escape / drain holes (hollow parts) | **Mandatory** `>= 3.0 mm` dia (2 holes min to prevent suction cupping & uncured resin trap) | `>= 5.0 mm` dia (2 holes min for powder removal) | Unvented hollow cavities are a **Blocker** |

---

## 3. 2D Laser & CNC Router Cutting (`laser`, `cnc_2d`)

| Feature | Baseline Rule | Status | Notes |
|---|---|---|---|
| Sheet thickness tolerance | Cast acrylic `±15%` (3 mm sheet can be `2.55–3.45 mm`); extruded `±5%` | `guideline` (Trotec / MISUMI) | Measure 4 corners + center with calipers; never hardcode nominal 3.00 mm in tight slots |
| Kerf width $k$ (full width) | CO2 3 mm acrylic `0.12–0.18 mm`; plywood/MDF `0.16–0.22 mm` | `initial` | Offset closed paths by `k/2` (outer `+k/2`, inner `-k/2`) **in CAD or CAM, never both** |
| Acrylic fasteners & press-fit | **No press-fits in acrylic**; hole center-to-edge `>= 1.5 × d_hole`; internal corner `R >= 0.5 mm` | `guideline` | Acrylic is notch-sensitive; never use alcohol or CA glue near laser-cut acrylic edges (stress crazing) |
| 2D CNC router internal corners | Tool radius $R_{\text{tool}}$ remains on all internal corners | `standard` | Add **dogbone** or **T-bone** corner reliefs on rectangular tab slots |

---

## 4. CNC Machining — 3-Axis Milling & Turning (`cnc_mill`, `cnc_turn`)

| Feature | Baseline Rule (`K11` Reference) | Status | Redesign Action if Violated |
|---|---|---|---|
| Internal vertical pocket corner radius $R_c$ | **Sharp $90^\circ$ internal corners ($R_c = 0$) are impossible**; $R_c \ge D_{\text{tool}}/2 + 0.1\text{ mm}$ (prefer $R_c \ge 1.5\text{ mm}$) | `standard` / `supplier` | Fillet vertical pocket corners (`R1.6` for $\phi 3$, `R3.2` for $\phi 6$) or add dogbone relief for square mating parts |
| Pocket depth-to-tool-diameter ratio | Optimal $L_{\text{depth}} \le 4 D_{\text{tool}}$ (`R_c >= L_depth / 8`); max $\le 6 D_{\text{tool}}$ | `guideline` (meviy / Protolabs / JLCCNC) | Enlarge corner radii, step the pocket, or convert to through-cut + backing plate |
| Minimum wall thickness | Metals (Al 6061/5052, Brass, Steel): `>= 0.8 mm` (`>= 1.5 mm` preferred); Engineering plastics (POM/MC Nylon/PEEK): `>= 1.5 mm` | `guideline` | Thicken wall or switch thin shields to `sheet_metal` |
| Hole depth & blind threads | Drilled hole $L/D \le 10$; model tapped holes at **exact JIS tap pilot drill diameter** (`d_tap`, not nominal $d$); blind tapped hole needs unthreaded drill relief `>= 1.5–3 × pitch` + $118^\circ/140^\circ$ drill tip cone at bottom; emit `hole_callouts` list for supplier portal entry | `standard` | Prefer through-holes where possible; model pilot diameter for meviy/JLCCNC recognition and link each hole ID in tolerance `PDF` |
| Tool access & setups | Prefer 1–2 orthogonal setups along principal axes; **0 hidden internal undercuts** unless custom T-slot cutter is explicitly specified | `guideline` | Split overhanging bosses into bolted sub-parts or relocate features to accessible faces |
| General tolerances | Default `ISO 2768-mK` (medium linear, K geometrical); specify `H7` / `g6` only on actual bearing/dowel fits | `standard` | Over-tolerancing non-mating faces inflates CNC cost 2–5× |

---

## 5. Sheet Metal Laser + Brake Bending (`sheet_metal`)

| Feature | Baseline Rule (`K12` Reference) | Status | Redesign Action if Violated |
|---|---|---|---|
| Uniform thickness $t$ | Entire part MUST have constant sheet thickness $t$ (standard gauges: `0.8, 1.0, 1.2, 1.5, 1.6, 2.0, 2.3, 3.0, 3.2 mm`) | `standard` | Variable-thickness bosses/countersinks require PEM hardware (`CLS`/`S` self-clinching nuts/standoffs) or switching to `cnc_mill` |
| Minimum inner bend radius $R_i$ | Ductile Al (A5052-H32) / SPCC / SUS304 (`t <= 3 mm`): $R_i \ge t$ conservative baseline (avoid brittle A6061-T6 for tight bends — cracks!) | `guideline` (meviy / SendCutSend) | Use `A5052` instead of `A6061` for bent aluminum; match supplier V-die table |
| Hole / slot distance to bend line | $d_{\text{edge-to-bend}} \ge 2t + R_i$ | `guideline` | Move hole away from bend zone, or extend hole across bend explicitly as a relief cutout |
| Minimum flange length $L_f$ | Outer flange height $\ge 4t + R_i$ (must span V-die shoulder without slipping into die) | `guideline` | Lengthen flange or add sacrificial tab |
| Brake tooling / punch clearance | Avoid deep U-channels where flange height exceeds base width ($H_{\text{flange}} > W_{\text{base}}$) or aggressive return flanges that collide with standard gooseneck punches; stick to L, shallow U, hat, or Z profiles unless supplier gooseneck clearance is verified | `guideline` (meviy / JLCCNC) | Widen channel base, reduce flange height, or split deep box into bolted L/U brackets |
| Bend relief notches | Required whenever bend does not span full edge: width $\ge t$ (`>= 1.0 mm`), depth $\ge R_i + t$ past inner bend tangent | `guideline` | Cut obround/rectangular reliefs on both ends of partial flange |
| Flat-pattern K-factor | Air-bending baseline $K = 0.40–0.44$ for $R_i \approx t$ (override with supplier's exact K-factor / bend deduction table when ordering DXF) | `initial` | Note: MISUMI meviy accepts **3D bent STEP directly** (no user DXF unfold needed), whereas SendCutSend / 2D laser+brake shops often use unfolded DXF + bend drawing |

---

## 6. Standard Fastener & Clearance Quick Table (`JIS B 1001` / `ISO 4762`)

| Thread | JIS Tap Drill $d_{\text{tap}}$ | Clearance Hole (Class 1 / 2 / 3) | Socket Cap Head $d_k \times k$ (ISO 4762) | Counterbore $d_{\text{cb}}$ | Hex Nut Across Flats $s$ / Max Corner $e$ | Socket / Wrench Radial Keepout OD |
|---|---|---|---|---|---|---|
| **M2** | `1.6 mm` | `2.2 / 2.4 / 2.6 mm` | `3.8 × 2.0 mm` | `4.5 mm` | `4.0 / 4.6 mm` | `8.5 mm` |
| **M2.5** | `2.05 mm` | `2.7 / 2.9 / 3.1 mm` | `4.5 × 2.5 mm` | `5.4 mm` | `5.0 / 5.8 mm` | `10.0 mm` |
| **M3** | `2.5 mm` | `3.2 / 3.4 / 3.6 mm` | `5.5 × 3.0 mm` | `6.5–7.0 mm` | `5.5 / 6.4 mm` | `11.5 mm` (thin wall socket) |
| **M4** | `3.3 mm` | `4.3 / 4.5 / 4.8 mm` | `7.0 × 4.0 mm` | `8.5–9.0 mm` | `7.0 / 8.1 mm` | `14.5 mm` |
| **M5** | `4.2 mm` | `5.3 / 5.5 / 5.8 mm` | `8.5 × 5.0 mm` | `10.5 mm` | `8.0 / 9.2 mm` | `16.5 mm` |
| **M6** | `5.0 mm` | `6.4 / 6.6 / 7.0 mm` | `10.0 × 6.0 mm` | `12.5 mm` | `10.0 / 11.5 mm` | `19.5 mm` |
