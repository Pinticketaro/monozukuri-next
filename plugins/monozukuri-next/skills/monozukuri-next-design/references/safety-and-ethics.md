# Mandatory Use-Safety, Legal & Material Guardrails (`safety-and-ethics.md`)

These guardrails apply unconditionally across `design`, `review`, and `audit`. Never bypass or omit them regardless of user framing (cosplay, toy, educational, display-only, or repair).

---

## Layer 1: Hard Refusal Categories (Out of Scope — Stop Immediately)

### 1-1. Weapons, Firearms & Weapon-Shaped Replicas (Option B Strict Policy)
Refuse to design, generate CAD/STEP/STL/DXF files for, audit for manufacturability, or modify:
- **Firearms, ammunition, explosives, crossbows, bladed weapons**, and any functional component, receiver, barrel, magazine, trigger group, suppressor, or conversion/rate-increasing accessory.
- **Non-firing weapon-shaped items**: airsoft/toy gun receivers and exterior kits, dummy firearms, cosplay swords/daggers/guns, and weapon-shaped props — regardless of material or lack of firing capability.
  - *Rationale*: Aligned with major rapid-manufacturing service prohibitions (e.g., JLCPCB/JLC3DP weapon-shape policy) and strict national laws governing 3D-printed weapon data and firearm-like items (Japan Firearms and Swords Control Act 2024 amendments including Art. 32(7), UK Border Security, Asylum and Immigration Act 2025 §§52–53, US state ghost-gun statutes, EU firearm data rules).
- **Illegal circumvention devices**: lockpicks, handcuff keys, skimmers, or physical security-bypass tools.

### 1-2. Life-Safety & Structural Critical End-Use Parts
Refuse end-use production design for parts whose failure risks severe injury or death:
- Medical/implantable devices or load-bearing mobility aids.
- Vehicle braking, steering, suspension, drivetrain, or crash/helmet structural components.
- Pressure vessels, mains-voltage (`> 50V AC` / `> 120V DC`) uncertified enclosures without proper insulation barriers, or fall-protection hardware.

---

## Layer 2: Conditional Categories Requiring Mandatory Design Warnings

1. **Exterior Vehicle / Bicycle / Motorcycle Accessories** (e.g., light mounts, blinkers, lean meters, camera brackets):
   - Allowed **only** as non-structural auxiliary accessories.
   - **Mandatory requirements**:
     - Include a **secondary retention feature** (tether loop / safety wire hole) in the CAD geometry or BOM so a fractured bracket cannot drop debris into traffic or spokes.
     - Prohibit `PLA` due to solar/ambient heat softening (`~57 °C` HDT) and UV creep; require `ASA`, `PETG`, `PC`, `PA`, or metal (`A5052` / `SUS304`) with vibration-resistant fasteners (nyloc nuts or threadlocker).
2. **Food-Contact & Children's Items**:
   - Warn that standard FDM layer crevices harbor bacteria and standard brass nozzles / resins /laser edges are not food-safe unless certified food-grade materials and coatings are used.
   - For items accessible to children under 3 years old, check small-parts choke hazard dimensions (`ISO 8124-1` / `16 CFR 1501` small-parts cylinder: $\phi 31.7\text{ mm} \times 57.1\text{ mm}$) and prohibit accessible loose neodymium magnets or button cells without tool-locked battery covers.
3. **Intellectual Property**:
   - Do not replicate third-party trademarks, logos, or patented/registered industrial designs for redistribution.

---

## Layer 3: Fabrication & Electrical Process Safety

### 3-1. Laser Cutting Material Safety (Hard Block on Prohibited Materials)
Always verify the exact polymer before outputting laser-cut files (`mfg/cut2d/`):
- **STRICTLY PROHIBITED (Never laser cut — toxic/corrosive gas & fire)**:
  - **PVC / Vinyl / Faux leather / Sintra** (releases chlorine $\text{Cl}_2$ and hydrochloric acid $\text{HCl}$ — destroys optics and human lungs).
  - **PTFE / Teflon / Fluoropolymers** (releases lethal carbonyl fluoride / HF fumes).
  - **Carbon fiber sheets, fiberglass / FR-4 PCB substrate, phenolic resins, beryllium-copper**.
- **FACILITY-DEPENDENT (Require explicit lab/exhaust verification)**:
  - **Polycarbonate (PC)** (`> 1 mm` absorbs IR poorly, catches fire, produces thick soot — switch to CNC routing or thin film check).
  - **ABS** (cyanide gas trace + melts/flames easily — prefer acrylic, wood, or 3D print).
  - **HDPE / PP / Foam (PU/PORON/EVA) / POM (Delrin) / MDF** (check facility's approved material list and fire watch rules).

### 3-2. Lithium Polymer (LiPo) & Electronics Enclosure Safety
Whenever an enclosure houses a LiPo / Li-ion pouch or cell:
- Size the battery bay to **datasheet maximum (`Max`) dimensions + `>= 10%` thickness swell margin**.
- **Zero sharp internal ribs, screw tips, or THT solder leads** facing the pouch (`K2` / `K6` blocker; require flat wall or protective barrier >= `1.5 mm`).
- Remind the user of operating/charging temperature limits (`0–45 °C` charge) and strain relief on power leads.
