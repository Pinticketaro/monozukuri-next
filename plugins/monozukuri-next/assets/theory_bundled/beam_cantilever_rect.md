---
id: beam_cantilever_rect
domain: strength_materials
title: Cantilever beam with a rectangular section and an end load (linear theory)
topics: ["beam", "cantilever", "bending_stress", "deflection"]
processes: ["all"]
source: NASA TM-108454 (L. D. Craig, NASA Marshall Space Flight Center, May 1994), Case I example, pp. 3-4: I = b t^3 / 12, linear-theory tip deflection delta_v = P L^3 / (3 E I), sigma_max = M c / I
provenance: physics
units: SI-mm
---

# Cantilever beam with a rectangular section and an end load

Classical small-deflection (Euler-Bernoulli) results for a straight cantilever of uniform rectangular section,
fixed at one end and loaded by a force perpendicular to the beam at the free end.

- Second moment of area: `I = b h^3 / 12`
- Section modulus: `Z = b h^2 / 6`
- Bending moment at the fixed end: `M = F L`
- Maximum bending stress at the fixed end: `sigma = M / Z = 6 F L / (b h^2)`
- Tip deflection: `delta = F L^3 / (3 E I)`

`h` is the section depth in the load direction and `b` the width across it.

## Limits

- Linear elastic material, small deflection. When the tip deflection is no longer small against the length,
  the linear result overestimates it: in the source example the linear theory gives 57.6 in while the
  large-deflection solution gives 51.3 in (p. 4). Use a large-deflection analysis for slender springs.
- No stress concentration at the fixed end. Apply a stress-concentration factor for a sharp root corner.
- For FDM parts, use the modulus and strength for the layer direction that carries the bending stress.

## Worked examples

Both test cases use the source example (150 in long, 2.5 in by 0.25 in section, P = 5 lb, E = 30e6 lb/in^2),
converted to SI-mm with 1 in = 25.4 mm, 1 lbf = 4.4482216 N and 1 lb/in^2 = 0.0068947573 MPa.
The second case sets the length input to the lever arm of the deflected beam, L1 - delta_h = 139.756 in,
which the source uses for M_max = 698.78 in-lb and sigma_max = 26,833 lb/in^2 (p. 4).

```json mnx-theory
{
  "variables": {
    "tip_force": {"desc": "Force at the free end, perpendicular to the beam", "unit": "N", "min": 0.0, "max": 100000.0},
    "beam_length": {"desc": "Length from the fixed end to the load (lever arm)", "unit": "mm", "min": 0.1, "max": 10000.0},
    "section_width": {"desc": "Section width b, across the load direction", "unit": "mm", "min": 0.01, "max": 5000.0},
    "section_height": {"desc": "Section depth h, in the load direction", "unit": "mm", "min": 0.01, "max": 5000.0},
    "elastic_modulus": {"desc": "Young's modulus E of the beam material", "unit": "MPa", "min": 1.0, "max": 1000000.0}
  },
  "formulas": {
    "second_moment_of_area": "section_width * section_height ** 3 / 12",
    "section_modulus": "section_width * section_height ** 2 / 6",
    "root_bending_moment": "tip_force * beam_length",
    "max_bending_stress": "root_bending_moment / section_modulus",
    "tip_deflection": "tip_force * beam_length ** 3 / (3 * elastic_modulus * second_moment_of_area)"
  },
  "outputs": {
    "second_moment_of_area": "mm4",
    "root_bending_moment": "N_mm",
    "max_bending_stress": "MPa",
    "tip_deflection": "mm"
  },
  "test_cases": [
    {
      "name": "nasa_tm108454_case1_linear_deflection",
      "source_ref": "NASA TM-108454 p. 3: I = (2.5)(0.25)^3/12 = 3.2552e-3 in^4; p. 4: linear theory delta_v = P L^3 / (3 E I) = 57.6 in",
      "inputs": {"tip_force": 22.2411, "beam_length": 3810.0, "section_width": 63.5, "section_height": 6.35, "elastic_modulus": 206842.7},
      "expected": {"second_moment_of_area": 1354.917, "tip_deflection": 1463.04},
      "rel_tol": 0.001
    },
    {
      "name": "nasa_tm108454_case1_root_stress",
      "source_ref": "NASA TM-108454 p. 4: M_max = P (L1 - delta_h) = 5 (150 - 10.244) = 698.78 in-lb; sigma_max = M_max c / I = 26,833 lb/in^2",
      "inputs": {"tip_force": 22.2411, "beam_length": 3549.8024, "section_width": 63.5, "section_height": 6.35, "elastic_modulus": 206842.7},
      "expected": {"root_bending_moment": 78951.54, "max_bending_stress": 185.007},
      "rel_tol": 0.001
    }
  ]
}
```
