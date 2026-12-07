---
id: sheet_metal_bend_allowance
domain: manufacturing_dfm
title: Sheet metal bend allowance, setback and flat length with a K-factor
topics: ["sheet_metal", "bend_allowance", "k_factor", "flat_pattern"]
processes: ["sheet_metal"]
source: Neutral-axis arc-length geometry; US Navy training manual Aviation Structural Mechanic (H&S) 3&2, p. 13-20 (bend allowance for any bend from 1 to 180 degrees; setback SB = R + T for a 90-degree bend)
provenance: physics
units: SI-mm
---

# Sheet metal bend allowance, setback and flat length

During bending the neutral axis keeps its length. It lies at `K * T` from the inside surface, where `K` is the
K-factor (0 <= K <= 0.5) and `T` the sheet thickness. For a bend angle `A` (degrees, measured as the change of
direction, 90 for an L-bracket) and inside radius `R`:

- Bend allowance (neutral-axis arc length): `BA = A * pi / 180 * (R + K * T)`
- Outside setback (bend tangent line to the mold point of the outside surfaces): `OSSB = tan(A / 2) * (R + T)`
- Bend deduction: `BD = 2 * OSSB - BA`
- Flat length of one bend from the two outside flange dimensions (each measured to the mold point):
  `flat = flange_a_outer + flange_b_outer - BD`

## Limits

- K is not a material constant. It depends on R/T, the material and the press brake tooling. Take it from the
  supplier's table (`"status": "supplier"`) or from a test bend (`"status": "measured"`) before ordering parts.
- The bend angle range stops short of 180 degrees because the outside setback grows without bound there
  (hems and closed folds need the supplier's hem table).

## Worked examples

The first case is the 90-degree bend, where the source states SB = R + T and the bend allowance is a quarter of the
neutral-axis circle. The second case checks a 60-degree bend with tan(30 deg) = 1/sqrt(3).

```json mnx-theory
{
  "variables": {
    "thickness": {"desc": "Sheet thickness T", "unit": "mm", "min": 0.1, "max": 25.0},
    "inner_radius": {"desc": "Inside bend radius R", "unit": "mm", "min": 0.0, "max": 200.0},
    "k_factor": {"desc": "Neutral axis position as a fraction of T from the inside surface", "unit": "ratio", "min": 0.0, "max": 0.5},
    "bend_angle": {"desc": "Bend angle A (change of direction, 90 for an L-bracket)", "unit": "deg", "min": 1.0, "max": 175.0},
    "flange_a_outer": {"desc": "Outside dimension of flange A to the mold point", "unit": "mm", "min": 0.0, "max": 5000.0},
    "flange_b_outer": {"desc": "Outside dimension of flange B to the mold point", "unit": "mm", "min": 0.0, "max": 5000.0}
  },
  "formulas": {
    "bend_allowance": "radians(bend_angle) * (inner_radius + k_factor * thickness)",
    "outside_setback": "tand(bend_angle / 2) * (inner_radius + thickness)",
    "bend_deduction": "2 * outside_setback - bend_allowance",
    "flat_length": "flange_a_outer + flange_b_outer - bend_deduction"
  },
  "outputs": {
    "bend_allowance": "mm",
    "outside_setback": "mm",
    "bend_deduction": "mm",
    "flat_length": "mm"
  },
  "test_cases": [
    {
      "name": "right_angle_setback_equals_r_plus_t",
      "source_ref": "Aviation Structural Mechanic (H&S) 3&2 p. 13-20: SB = R + T for a 90-degree bend; BA = quarter circle 2 * pi * (R + K * T) / 4 = 5 * pi for R + K * T = 10 mm",
      "inputs": {"thickness": 4.0, "inner_radius": 8.0, "k_factor": 0.5, "bend_angle": 90.0, "flange_a_outer": 40.0, "flange_b_outer": 30.0},
      "expected": {"outside_setback": 12.0, "bend_allowance": 15.70796, "bend_deduction": 8.29204, "flat_length": 61.70796},
      "rel_tol": 0.0001
    },
    {
      "name": "sixty_degree_bend_geometry",
      "source_ref": "Neutral-axis geometry at A = 60 deg: BA = (pi / 3) * (2 + 0.44 * 2) = 3.01593 mm; OSSB = tan(30 deg) * 4 = 2.30940 mm",
      "inputs": {"thickness": 2.0, "inner_radius": 2.0, "k_factor": 0.44, "bend_angle": 60.0, "flange_a_outer": 50.0, "flange_b_outer": 30.0},
      "expected": {"bend_allowance": 3.01593, "outside_setback": 2.3094, "bend_deduction": 1.60287, "flat_length": 78.39713},
      "rel_tol": 0.0001
    }
  ]
}
```
