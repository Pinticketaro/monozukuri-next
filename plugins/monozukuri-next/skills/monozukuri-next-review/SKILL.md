---
name: monozukuri-next-review
description: >
  Use this skill when the user asks to "確認ページを開いて", "レビュー画面を見せて", "分解図で見せて",
  "動きを確認したい", "前の版と比べて", "フィードバックを反映して", "製造データをまとめて出して",
  "確認ページを止めて", "〇〇の続き", "open the review page", "show the exploded view",
  "compare versions", "read review feedback", "export the manufacturing ZIP", "continue the project".
  Serves the interactive local review board (3D GLB with per-part toggles, exploded-view and joint-angle
  sliders, K0-K12 verification badges with auto-sliced cross-sections, EN/JA switch, version diff, and
  one-click STEP/3MF/DXF/SVG manufacturing package download) and drives iterative version updates.
license: UNLICENSED
compatibility: >
  Local Coding Agents (Claude Code, Antigravity, Codex) on macOS, Linux, and Windows (PowerShell, Git Bash, WSL2),
  including SSH / Dev Container environments (supports port-forwarding and 2D PNG fallback). Requires ~/.monozukuri-next/venv.
metadata:
  version: "0.1.0"
  phase: "Phase 1 (Spec Review — scripts implemented in Phase 3)"
---

# Interactive Review, Iteration & Manufacturing Export (`monozukuri-next-review`)

Manages the local review server (`serve_review.py`), reads viewer feedback (`review/feedback_local.json`), iterates new versions (`v02`, `v03a`/`v03b` branches), and packages verified production files alongside readable code and design rationale.

## Language & Safety Rules
- Converse in the user's language (`ja` or `en`) using a concise, practical engineering tone; keep all file paths and JSON keys in canonical English.
- For Japanese output, strictly follow `../monozukuri-next-design/references/ai-words-ja.md`.
- Enforce `../monozukuri-next-design/references/safety-and-ethics.md` on every requested modification.

---

## Core Capabilities of the Review Board (`review/index.html`)
1. **Interactive 3D Assembly & Mechanism Viewer**:
   - Per-part visibility and translucency toggles (including optional toggle to inspect hidden `keepout` and `swept_envelope` volumes).
   - **Exploded-View Slider**: Separates parts along their declared `assembly_sequence` insertion vectors (`K5`).
   - **Joint Motion Preview**: Previews `RevoluteJoint` / `LinearJoint` poses across `[min, max]` limits.
2. **`K0`–`K12` Verification Badge & Auto-Section Panel**:
   - Displays `0 Blockers` confirmation plus factual measurements and cited rules for all `Advisory` items.
   - Auto-generated cross-sections (`section_kc_*.png`, `section_warn_*.png`) sliced directly through critical interfaces and narrowest clearances.
3. **Version Comparison & Parameter DAG Diff**:
   - Side-by-side visual comparison (`compare.png`), parameter changes, and impact trace along the `expr` DAG.
4. **Structured Questions & Local Feedback**:
   - Interactive choice/yes-no cards and freeform per-part comments saved to `review/feedback_local.json`.
5. **One-Click `EN / JA` Toggle & Tiered Manufacturing Package Export**:
   - Downloads a version-tagged ZIP partitioned by export tier:
     - **`free` tier** (local desktop machines & inspection): `mfg/print/` (`3MF`/`STL`), `mfg/cut2d/` (`SVG`), preview `GLB`/`PNG`, `docs/bom.csv`, and `docs/assembly.md`.
     - **`pro` tier** (external suppliers, metal fabrication & CAD hand-off): `mfg/step/` (`STEP`), `mfg/cut2d/` (`DXF`), `mfg/sheet_metal/` (3D `STEP` + flat-pattern `DXF`), tolerance drawing `PDF`, procurement `BOM` with supplier links, and clean `model.py` source bundle.

---

## Workflow

### 1. Resume or Check Project Status
When continuing an existing project ("〇〇の続き" / "continue X"), run:
```bash
<python> scripts/status.py "<project-dir>"
```
`status.py` prints a compact summary (latest version, tier, blocker/advisory counts, unanswered questions, new entries in `review/feedback_local.json`, and unmeasured `"initial"` / `"provisional"` parameters) so you do not need to re-read old logs.

### 2. Start or Stop the Local Review Server
```bash
<python> scripts/serve_review.py "<project-dir>" [--host 127.0.0.1] [--port <port>]
<python> scripts/serve_review.py "<project-dir>" --stop
```
- **SSH / Dev Container / WSL2**: Bind `--host 127.0.0.1` with a fixed `--port` for editor/SSH port forwarding (or `--host 0.0.0.0` only on an explicit trusted container network).
- **Headless / No-Browser Fallback**: If the user cannot open a local browser, present `out/vNN/views/preview.png`, key `section_*.png`, and `checks_report.json` findings directly in chat.
- Never re-ask in chat any question that the user has already answered in `review/feedback_local.json`.

### 3. Apply Feedback & Create the Next Version (`vNN`)
1. Read `review/feedback_local.json` and confirm interpretation only if a freeform comment is ambiguous.
2. Copy `params/v01.json` → `params/v02.json` (or branch `v02a.json` / `v02b.json` with `"parents": ["v01"]` when comparing alternatives).
3. Update `design/spec_v02.json` and `model.py` if topology, joints, or interfaces changed; keep `out/v01/` untouched (plus `out/vNN/model_snapshot.py` is archived automatically by `build_version.py`).
4. Author `out/v02/manifest.json` (`stage`, `summary`, `changes`, `questions`) in the user's display language.
5. Run `<python> ../monozukuri-next-design/scripts/build_version.py "<project-dir>" v02`.
6. Resolve any `checks_report.json` findings following the pair-engineering rule (auto-repair implementation bugs; consult user with cross-section evidence on design trade-offs), inspect `compare.png` once, record rationale in `docs/decisions.md`, and mark addressed feedback items resolved.

### 4. Pre-Production Hand-Off Check
Before the user sends files to a printer, laser cutter, or external supplier (meviy / JLCCNC / JLC3DP / SendCutSend):
- Warn clearly if any critical fit parameter still has `"status": "initial"` or `"provisional"` instead of `"measured"`, verified `"supplier"`, or `"standard"`.
- Run `<python> scripts/export_pkg.py "<project-dir>" vNN [--tier free|pro]` to verify unit scale (`mm`), closed 2D contours, sheet-metal flat-pattern validity, package the requested extension tier (`free`: `STL`/`3MF`/`SVG`; `pro`: `STEP`/`DXF`/`PDF`/`model.py` + procurement `BOM`), and generate supplier/slicer 3-step quickstart notes.
