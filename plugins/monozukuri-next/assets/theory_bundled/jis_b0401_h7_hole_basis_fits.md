---
id: jis_b0401_h7_hole_basis_fits
domain: tolerances_dfa
title: JIS B 0401-2 hole-basis fits of an H7 hole with g6, h6, js6, k6, m6, n6 and p6 shafts up to 120 mm
topics: ["jis_b0401", "iso_286", "hole_basis_fit", "h7", "limit_deviation", "clearance", "interference"]
processes: ["cnc_mill", "cnc_turn"]
source: MISUMI Technical Data, Dimensional tolerances of common fits (excerpt of JIS B 0401-2:1998), p. 1-2496, Table of shaft limit deviations (g6, h6, js6, k6, m6, n6, p6) and Table of hole limit deviations (H7), size ranges up to 120 mm
provenance: standard
units: SI-mm
---

# JIS B 0401-2 hole-basis fits with an H7 hole

Limit deviations of an H7 hole (lower deviation 0) and seven common IT6 shaft classes, and the
worst-case clearances of the fit, for basic sizes up to and including 120 mm.

- Shaft class code: `1 = g6`, `2 = h6`, `3 = js6`, `4 = k6`, `5 = m6`, `6 = n6`, `7 = p6`
- Size ranges ("over ... up to and including"): `<= 3`, `3 to 6`, `6 to 10`, `10 to 18`, `18 to 30`,
  `30 to 50`, `50 to 80`, `80 to 120` mm. A basic size on a boundary belongs to the lower range
  (10.0 mm uses the 6 to 10 mm row).
- Minimum clearance: `C_min = EI_hole - es_shaft = -es_shaft` (negative means interference)
- Maximum clearance: `C_max = ES_hole - ei_shaft` (negative means interference)
- Clearance fit when `C_min >= 0`, interference fit when `C_max <= 0`, transition fit otherwise.

## Limits

- Basic sizes over 0 mm up to and including 120 mm (the first range of the source has no lower limit).
  The source table continues to 500 mm; the card rejects larger sizes even with
  `--allow-out-of-bounds`, because the 80 to 120 mm row would be returned for them. Extend the tables
  before using larger sizes.
- Only the H7 hole. Other hole classes (H6, H8, ...) change the hole deviation.
- These are size limits at 20 deg C. They do not include form errors or thermal expansion in use.
- For FDM, SLA or SLS parts, IT6 and IT7 are not reachable without machining after printing.

## Worked examples

Each case reads one row of the source tables (values in micrometres there, millimetres here). The
cases cover all eight size ranges at their upper boundary and just above their lower boundary, and
all seven shaft classes.

```json mnx-theory
{
  "variables": {
    "basic_size": {"desc": "Basic size of the hole and shaft (over 0 up to 120 mm)", "unit": "mm", "min": 0.0, "max": 120.0},
    "shaft_class": {"desc": "Shaft tolerance class code: 1=g6, 2=h6, 3=js6, 4=k6, 5=m6, 6=n6, 7=p6", "unit": "count", "min": 1, "max": 7, "integer": true}
  },
  "constraints": [
    "basic_size > 0.0",
    "basic_size <= 120.0"
  ],
  "tables": {
    "h7_upper_um": {
      "kind": "exact",
      "entries": [[1, 10], [2, 12], [3, 15], [4, 18], [5, 21], [6, 25], [7, 30], [8, 35]]
    },
    "shaft_upper_um": {
      "kind": "exact",
      "entries": [
        [11, -2], [12, -4], [13, -5], [14, -6], [15, -7], [16, -9], [17, -10], [18, -12],
        [21, 0], [22, 0], [23, 0], [24, 0], [25, 0], [26, 0], [27, 0], [28, 0],
        [31, 3], [32, 4], [33, 4.5], [34, 5.5], [35, 6.5], [36, 8], [37, 9.5], [38, 11],
        [41, 6], [42, 9], [43, 10], [44, 12], [45, 15], [46, 18], [47, 21], [48, 25],
        [51, 8], [52, 12], [53, 15], [54, 18], [55, 21], [56, 25], [57, 30], [58, 35],
        [61, 10], [62, 16], [63, 19], [64, 23], [65, 28], [66, 33], [67, 39], [68, 45],
        [71, 12], [72, 20], [73, 24], [74, 29], [75, 35], [76, 42], [77, 51], [78, 59]
      ]
    },
    "shaft_lower_um": {
      "kind": "exact",
      "entries": [
        [11, -8], [12, -12], [13, -14], [14, -17], [15, -20], [16, -25], [17, -29], [18, -34],
        [21, -6], [22, -8], [23, -9], [24, -11], [25, -13], [26, -16], [27, -19], [28, -22],
        [31, -3], [32, -4], [33, -4.5], [34, -5.5], [35, -6.5], [36, -8], [37, -9.5], [38, -11],
        [41, 0], [42, 1], [43, 1], [44, 1], [45, 2], [46, 2], [47, 2], [48, 3],
        [51, 2], [52, 4], [53, 6], [54, 7], [55, 8], [56, 9], [57, 11], [58, 13],
        [61, 4], [62, 8], [63, 10], [64, 12], [65, 15], [66, 17], [67, 20], [68, 23],
        [71, 6], [72, 12], [73, 15], [74, 18], [75, 22], [76, 26], [77, 32], [78, 37]
      ]
    }
  },
  "formulas": {
    "size_range": "1 if basic_size <= 3.0 else (2 if basic_size <= 6.0 else (3 if basic_size <= 10.0 else (4 if basic_size <= 18.0 else (5 if basic_size <= 30.0 else (6 if basic_size <= 50.0 else (7 if basic_size <= 80.0 else 8))))))",
    "row_key": "shaft_class * 10 + size_range",
    "hole_upper_deviation": "lookup(\"h7_upper_um\", size_range) / 1000.0",
    "shaft_upper_deviation": "lookup(\"shaft_upper_um\", row_key) / 1000.0",
    "shaft_lower_deviation": "lookup(\"shaft_lower_um\", row_key) / 1000.0",
    "min_clearance": "0.0 - shaft_upper_deviation",
    "max_clearance": "hole_upper_deviation - shaft_lower_deviation"
  },
  "outputs": {
    "hole_upper_deviation": "mm",
    "shaft_upper_deviation": "mm",
    "shaft_lower_deviation": "mm",
    "min_clearance": "mm",
    "max_clearance": "mm"
  },
  "test_cases": [
    {
      "name": "range_up_to_3_h7_g6",
      "source_ref": "p. 1-2496, row up to 3 mm: H7 +10/0 um, g6 -2/-8 um",
      "inputs": {"basic_size": 3.0, "shaft_class": 1},
      "expected": {"hole_upper_deviation": 0.010, "shaft_upper_deviation": -0.002, "shaft_lower_deviation": -0.008, "min_clearance": 0.002, "max_clearance": 0.018},
      "abs_tol": 1e-6
    },
    {
      "name": "range_3_to_6_h7_h6",
      "source_ref": "p. 1-2496, row over 3 up to 6 mm: H7 +12/0 um, h6 0/-8 um",
      "inputs": {"basic_size": 6.0, "shaft_class": 2},
      "expected": {"hole_upper_deviation": 0.012, "shaft_upper_deviation": 0.0, "shaft_lower_deviation": -0.008, "min_clearance": 0.0, "max_clearance": 0.020},
      "abs_tol": 1e-6
    },
    {
      "name": "range_6_to_10_h7_js6",
      "source_ref": "p. 1-2496, row over 6 up to 10 mm: H7 +15/0 um, js6 +/-4.5 um",
      "inputs": {"basic_size": 10.0, "shaft_class": 3},
      "expected": {"hole_upper_deviation": 0.015, "shaft_upper_deviation": 0.0045, "shaft_lower_deviation": -0.0045, "min_clearance": -0.0045, "max_clearance": 0.0195},
      "abs_tol": 1e-6
    },
    {
      "name": "range_10_to_18_h7_k6",
      "source_ref": "p. 1-2496, row over 10 up to 18 mm (10-14 and 14-18 share the values): H7 +18/0 um, k6 +12/+1 um",
      "inputs": {"basic_size": 18.0, "shaft_class": 4},
      "expected": {"hole_upper_deviation": 0.018, "shaft_upper_deviation": 0.012, "shaft_lower_deviation": 0.001, "min_clearance": -0.012, "max_clearance": 0.017},
      "abs_tol": 1e-6
    },
    {
      "name": "range_18_to_30_h7_m6",
      "source_ref": "p. 1-2496, row over 18 up to 30 mm: H7 +21/0 um, m6 +21/+8 um",
      "inputs": {"basic_size": 30.0, "shaft_class": 5},
      "expected": {"hole_upper_deviation": 0.021, "shaft_upper_deviation": 0.021, "shaft_lower_deviation": 0.008, "min_clearance": -0.021, "max_clearance": 0.013},
      "abs_tol": 1e-6
    },
    {
      "name": "range_30_to_50_h7_n6",
      "source_ref": "p. 1-2496, row over 30 up to 50 mm: H7 +25/0 um, n6 +33/+17 um",
      "inputs": {"basic_size": 50.0, "shaft_class": 6},
      "expected": {"hole_upper_deviation": 0.025, "shaft_upper_deviation": 0.033, "shaft_lower_deviation": 0.017, "min_clearance": -0.033, "max_clearance": 0.008},
      "abs_tol": 1e-6
    },
    {
      "name": "range_50_to_80_h7_p6",
      "source_ref": "p. 1-2496, row over 50 up to 80 mm: H7 +30/0 um, p6 +51/+32 um",
      "inputs": {"basic_size": 80.0, "shaft_class": 7},
      "expected": {"hole_upper_deviation": 0.030, "shaft_upper_deviation": 0.051, "shaft_lower_deviation": 0.032, "min_clearance": -0.051, "max_clearance": -0.002},
      "abs_tol": 1e-6
    },
    {
      "name": "range_80_to_120_h7_g6",
      "source_ref": "p. 1-2496, row over 80 up to 120 mm: H7 +35/0 um, g6 -12/-34 um",
      "inputs": {"basic_size": 120.0, "shaft_class": 1},
      "expected": {"hole_upper_deviation": 0.035, "shaft_upper_deviation": -0.012, "shaft_lower_deviation": -0.034, "min_clearance": 0.012, "max_clearance": 0.069},
      "abs_tol": 1e-6
    },
    {
      "name": "just_over_3_h7_p6",
      "source_ref": "p. 1-2496, row over 3 up to 6 mm: H7 +12/0 um, p6 +20/+12 um",
      "inputs": {"basic_size": 3.001, "shaft_class": 7},
      "expected": {"hole_upper_deviation": 0.012, "shaft_upper_deviation": 0.020, "shaft_lower_deviation": 0.012, "min_clearance": -0.020, "max_clearance": 0.0},
      "abs_tol": 1e-6
    },
    {
      "name": "just_over_6_h7_n6",
      "source_ref": "p. 1-2496, row over 6 up to 10 mm: H7 +15/0 um, n6 +19/+10 um",
      "inputs": {"basic_size": 6.001, "shaft_class": 6},
      "expected": {"hole_upper_deviation": 0.015, "shaft_upper_deviation": 0.019, "shaft_lower_deviation": 0.010, "min_clearance": -0.019, "max_clearance": 0.005},
      "abs_tol": 1e-6
    },
    {
      "name": "just_over_10_h7_m6",
      "source_ref": "p. 1-2496, row over 10 up to 18 mm: H7 +18/0 um, m6 +18/+7 um",
      "inputs": {"basic_size": 10.001, "shaft_class": 5},
      "expected": {"hole_upper_deviation": 0.018, "shaft_upper_deviation": 0.018, "shaft_lower_deviation": 0.007, "min_clearance": -0.018, "max_clearance": 0.011},
      "abs_tol": 1e-6
    },
    {
      "name": "just_over_18_h7_js6",
      "source_ref": "p. 1-2496, row over 18 up to 30 mm: H7 +21/0 um, js6 +/-6.5 um",
      "inputs": {"basic_size": 18.001, "shaft_class": 3},
      "expected": {"hole_upper_deviation": 0.021, "shaft_upper_deviation": 0.0065, "shaft_lower_deviation": -0.0065, "min_clearance": -0.0065, "max_clearance": 0.0275},
      "abs_tol": 1e-6
    },
    {
      "name": "just_over_30_h7_h6",
      "source_ref": "p. 1-2496, row over 30 up to 50 mm: H7 +25/0 um, h6 0/-16 um",
      "inputs": {"basic_size": 30.001, "shaft_class": 2},
      "expected": {"hole_upper_deviation": 0.025, "shaft_upper_deviation": 0.0, "shaft_lower_deviation": -0.016, "min_clearance": 0.0, "max_clearance": 0.041},
      "abs_tol": 1e-6
    },
    {
      "name": "just_over_50_h7_k6",
      "source_ref": "p. 1-2496, row over 50 up to 80 mm: H7 +30/0 um, k6 +21/+2 um",
      "inputs": {"basic_size": 50.001, "shaft_class": 4},
      "expected": {"hole_upper_deviation": 0.030, "shaft_upper_deviation": 0.021, "shaft_lower_deviation": 0.002, "min_clearance": -0.021, "max_clearance": 0.028},
      "abs_tol": 1e-6
    },
    {
      "name": "just_over_80_h7_g6",
      "source_ref": "p. 1-2496, row over 80 up to 120 mm: H7 +35/0 um, g6 -12/-34 um",
      "inputs": {"basic_size": 80.001, "shaft_class": 1},
      "expected": {"hole_upper_deviation": 0.035, "shaft_upper_deviation": -0.012, "shaft_lower_deviation": -0.034, "min_clearance": 0.012, "max_clearance": 0.069},
      "abs_tol": 1e-6
    },
    {
      "name": "range_80_to_120_h7_p6",
      "source_ref": "p. 1-2496, row over 80 up to 120 mm: H7 +35/0 um, p6 +59/+37 um",
      "inputs": {"basic_size": 100.0, "shaft_class": 7},
      "expected": {"shaft_upper_deviation": 0.059, "shaft_lower_deviation": 0.037, "min_clearance": -0.059, "max_clearance": -0.002},
      "abs_tol": 1e-6
    }
  ]
}
```
