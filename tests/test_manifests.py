#!/usr/bin/env python3
from __future__ import annotations

import ast
import io
import json
import os
import re
import tempfile
import tokenize
import unittest
from pathlib import Path
from typing import Collection, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_NAME = "monozukuri-next"
EXPECTED_LICENSE = "UNLICENSED"
# 理由: プラグインのスクリプトはシステムの Python 3.9 以上から呼ばれ、mnx_core・mnx_pro も CAD ライブラリ以外はそこで読み込まれる（v0.1.0_setup_env.md、run_audit.py）ので、全ファイルを 3.9 の構文にする。3.12 以降の ast.parse の feature_version は PEP 701 の f-string を通すので、正確な判定は 3.9 で動かしたとき（CI の test-host-floor と dev_check.py の 1b）
HOST_PYTHON_FLOOR = (3, 9)
EXPECTED_SKILLS = (
    "monozukuri-next-setup",
    "monozukuri-next-design",
    "monozukuri-next-review",
    "monozukuri-next-audit",
)
AI_WORDS_DICT_PATH = (
    REPO_ROOT
    / "plugins"
    / PLUGIN_NAME
    / "skills"
    / "monozukuri-next-design"
    / "references"
    / "ai-words-ja.md"
)

# 理由: 通常の機械設計用語の一部として現れるため文字列一致では判定できない
AMBIGUOUS_TERMS = frozenset(
    {
        "切る",
        "切断",
        "橋",
        "機械",
        "出力",
        "速度",
        "耳",
        "足す",
        "引く",
        "重なり",
        "余裕",
        "核",
        "棚",
        "描画",
        "描く",
        "作り方",
        "つなぎ",
        "つなぐ",
        "控え",
        "配る",
        "器",
        "効く",
    }
)

_SKILL_REF_PATH_RE = re.compile(
    r"`((?:\.\./monozukuri-next-[a-z0-9-]+/)?references/[A-Za-z0-9_.-]+\.md)`"
)
_REF_DEF_RE = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*(?:<([^>\n]+)>|(\S+))")
_REF_LINK_RE = re.compile(r"\[([^\]]+)\]\[([^\]]*)\]")
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_CODING_RE = re.compile(r"^#\s*(?:-\*-\s*)?coding[:=]\s*[-\w.]+")
_REASON_COMMENT_RE = re.compile(r"^#\s*理由[:：]\s*\S")
_BLOCK_SCALAR_RE = re.compile(r"^[>|][+-]?[1-9]?$")
_PAREN_NOTE_RE = re.compile(r"（[^）]*）|\([^)]*\)")
_QUOTED_PHRASE_RE = re.compile(r'"([^"]+)"')
_JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_ENGLISH_PHRASE_RE = re.compile(r"[A-Za-z].*\s+.*[A-Za-z]")


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def extract_all_ai_dict_terms(dict_path: Path = AI_WORDS_DICT_PATH) -> Set[str]:
    """Extract all section-1 target terms from ai-words-ja.md."""
    terms: Set[str] = set()
    in_section_1 = False
    for line in dict_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("## 1."):
            in_section_1 = True
            continue
        if in_section_1 and stripped.startswith("## "):
            break
        if not in_section_1 or not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.split("|")]
        if len(cells) < 3:
            continue
        col1 = cells[1]
        if not col1 or col1.startswith("使わない言い方") or set(col1) <= {"-", ":"}:
            continue
        cleaned = _PAREN_NOTE_RE.sub("", col1.replace("`", ""))
        for part in re.split(r"[・／/]", cleaned):
            term = part.strip()
            if term:
                terms.add(term)
    return terms


def load_banned_ai_words(dict_path: Path = AI_WORDS_DICT_PATH) -> List[Tuple[str, str]]:
    """Build deterministic (banned, preferred) list from ai-words-ja.md."""
    pairs: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    in_section_1 = False
    for line in dict_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("## 1."):
            in_section_1 = True
            continue
        if in_section_1 and stripped.startswith("## "):
            break
        if not in_section_1 or not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.split("|")]
        if len(cells) < 3:
            continue
        col1, col2 = cells[1], cells[2]
        if not col1 or col1.startswith("使わない言い方") or set(col1) <= {"-", ":"}:
            continue
        cleaned = _PAREN_NOTE_RE.sub("", col1.replace("`", ""))
        for part in re.split(r"[・／/]", cleaned):
            term = part.strip()
            if not term or term in AMBIGUOUS_TERMS or term in seen:
                continue
            seen.add(term)
            pairs.append((term, col2))
    return pairs


def _strip_yaml_quotes(value: str) -> str:
    if len(value) < 2 or value[0] != value[-1] or value[0] not in ("'", '"'):
        return value
    quote = value[0]
    inner = value[1:-1]
    if quote == '"':
        i = 0
        while i < len(inner):
            if inner[i] == "\\":
                i += 2
                continue
            if inner[i] == '"':
                return value
            i += 1
        return inner
    i = 0
    while i < len(inner):
        if inner[i] == "'":
            if i + 1 < len(inner) and inner[i + 1] == "'":
                i += 2
                continue
            return value
        i += 1
    return inner.replace("''", "'")


def parse_frontmatter(text: str) -> Dict[str, object]:
    """Parse minimal YAML frontmatter without external dependencies."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("missing opening '---' frontmatter delimiter")

    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError("missing closing '---' frontmatter delimiter")

    data: Dict[str, object] = {}
    i = 1
    while i < end_idx:
        raw = lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        if raw.startswith(" ") or raw.startswith("\t"):
            raise ValueError(f"unexpected indentation at frontmatter line {i + 1}")
        if ":" not in raw:
            raise ValueError(f"invalid frontmatter line {i + 1}: {raw}")

        key, rest = raw.split(":", 1)
        key = key.strip()
        val = rest.strip()
        i += 1

        if _BLOCK_SCALAR_RE.match(val):
            block_lines: List[str] = []
            while i < end_idx and (lines[i].startswith(" ") or not lines[i].strip()):
                block_lines.append(lines[i].strip())
                i += 1
            joiner = "\n" if val.startswith("|") else " "
            data[key] = joiner.join(part for part in block_lines if part).strip()
        elif val == "":
            nested: Dict[str, str] = {}
            while i < end_idx and (lines[i].startswith(" ") or not lines[i].strip()):
                sub = lines[i].strip()
                if sub and not sub.startswith("#"):
                    if ":" not in sub:
                        raise ValueError(f"invalid nested frontmatter line {i + 1}: {sub}")
                    sub_k, sub_v = sub.split(":", 1)
                    nested[sub_k.strip()] = _strip_yaml_quotes(sub_v.strip())
                i += 1
            data[key] = nested
        else:
            data[key] = _strip_yaml_quotes(val)
    return data


def _load_json(path: Path, errors: List[str]) -> Dict[str, object]:
    if not path.is_file():
        errors.append(f"missing required JSON file: {path}")
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        errors.append(f"invalid JSON in {path}: {exc}")
        return {}
    if not isinstance(loaded, dict):
        errors.append(f"JSON root must be an object in {path}")
        return {}
    return loaded


def _extract_named_owner(container: object, label: str, errors: List[str]) -> Optional[str]:
    if not isinstance(container, dict):
        errors.append(f"{label} must be an object with non-empty 'name'")
        return None
    name = container.get("name")
    if not _is_nonempty_str(name):
        errors.append(f"{label}.name must be a non-empty string")
        return None
    return str(name).strip()


def check_manifests(repo_root: Path) -> Tuple[List[str], str]:
    """Validate Claude, Antigravity, and Marketplace manifests and return (errors, version)."""
    errors: List[str] = []
    marketplace_path = repo_root / ".claude-plugin" / "marketplace.json"
    plugin_dir = repo_root / "plugins" / PLUGIN_NAME
    claude_path = plugin_dir / ".claude-plugin" / "plugin.json"
    agy_path = plugin_dir / ".antigravity-plugin" / "plugin.json"

    marketplace = _load_json(marketplace_path, errors)
    claude_manifest = _load_json(claude_path, errors)
    agy_manifest = _load_json(agy_path, errors)
    if errors:
        return errors, ""

    for top_key in ("name", "description"):
        if not _is_nonempty_str(marketplace.get(top_key)):
            errors.append(f"{marketplace_path}: missing non-empty string '{top_key}'")

    plugins = marketplace.get("plugins")
    entry: Optional[Dict[str, object]] = None
    if not isinstance(plugins, list) or not plugins:
        errors.append(f"{marketplace_path}: 'plugins' must be a non-empty list")
    else:
        matches = [
            item for item in plugins if isinstance(item, dict) and item.get("name") == PLUGIN_NAME
        ]
        if not matches:
            errors.append(f"{marketplace_path}: missing plugin entry '{PLUGIN_NAME}'")
        elif len(matches) > 1:
            errors.append(f"{marketplace_path}: duplicate plugin entry '{PLUGIN_NAME}'")
        else:
            entry = matches[0]

    if entry is not None:
        if not _is_nonempty_str(entry.get("description")):
            errors.append(f"{marketplace_path}: plugin '{PLUGIN_NAME}' missing 'description'")
        if not _is_nonempty_str(entry.get("version")):
            errors.append(f"{marketplace_path}: plugin '{PLUGIN_NAME}' missing 'version'")
        source = entry.get("source")
        if not _is_nonempty_str(source):
            errors.append(f"{marketplace_path}: plugin '{PLUGIN_NAME}' missing 'source'")
        else:
            source_str = str(source).strip()
            if Path(source_str).is_absolute():
                errors.append(
                    f"{marketplace_path}: source must be a relative path, got {source_str!r}"
                )
            else:
                resolved = (repo_root / source_str).resolve()
                if not resolved.is_dir():
                    errors.append(
                        f"{marketplace_path}: source directory does not exist: {source_str}"
                    )
                elif resolved != plugin_dir.resolve():
                    errors.append(
                        f"{marketplace_path}: source '{source_str}' does not point to {plugin_dir}"
                    )

    for label, manifest, required_keys in (
        ("claude", claude_manifest, ("name", "version", "description", "license")),
        ("antigravity", agy_manifest, ("name", "displayName", "version", "description")),
    ):
        for key in required_keys:
            if not _is_nonempty_str(manifest.get(key)):
                errors.append(f"{label} plugin.json '{key}' must be a non-empty string")
        if manifest.get("name") != PLUGIN_NAME:
            errors.append(
                f"{label} plugin.json name '{manifest.get('name')}' != '{PLUGIN_NAME}'"
            )

    if claude_manifest.get("license") != EXPECTED_LICENSE:
        errors.append(
            f"claude plugin.json license must be {EXPECTED_LICENSE!r}, got {claude_manifest.get('license')!r}"
        )

    license_path = repo_root / "LICENSE"
    if not license_path.is_file():
        errors.append(f"missing required LICENSE file: {license_path}")
    else:
        license_text = license_path.read_text(encoding="utf-8")
        if not license_text.strip():
            errors.append(f"LICENSE file must not be empty: {license_path}")
        elif "MIT License" in license_text or EXPECTED_LICENSE not in license_text:
            errors.append(
                f"{license_path}: LICENSE must declare {EXPECTED_LICENSE} (not MIT)"
            )

    mkt_ver = entry.get("version") if isinstance(entry, dict) else None
    claude_ver = claude_manifest.get("version")
    agy_ver = agy_manifest.get("version")
    versions = {"marketplace": mkt_ver, "claude": claude_ver, "antigravity": agy_ver}
    valid_versions = [
        str(v).strip() for v in versions.values() if _is_nonempty_str(v)
    ]
    expected_version = ""
    if len(valid_versions) != 3 or len(set(valid_versions)) != 1:
        errors.append(f"manifest version mismatch: {versions}")
    else:
        expected_version = valid_versions[0]

    owner_mkt = _extract_named_owner(marketplace.get("owner"), "marketplace.owner", errors)
    owner_claude = _extract_named_owner(claude_manifest.get("author"), "claude.author", errors)
    owner_agy = _extract_named_owner(agy_manifest.get("author"), "antigravity.author", errors)
    if owner_mkt and owner_claude and owner_agy and len({owner_mkt, owner_claude, owner_agy}) != 1:
        errors.append(
            f"manifest author/owner name mismatch: "
            f"{{'marketplace': {owner_mkt!r}, 'claude': {owner_claude!r}, 'antigravity': {owner_agy!r}}}"
        )

    return errors, expected_version


def _has_bilingual_triggers(description: str) -> bool:
    quoted = _QUOTED_PHRASE_RE.findall(description)
    has_ja = any(_JAPANESE_CHAR_RE.search(q) for q in quoted)
    has_en = any(
        not _JAPANESE_CHAR_RE.search(q) and _ENGLISH_PHRASE_RE.search(q)
        for q in quoted
    )
    return has_ja and has_en


def check_skills(repo_root: Path, expected_version: str) -> List[str]:
    """Validate skill directories, SKILL.md frontmatter, and version alignment."""
    errors: List[str] = []
    skills_dir = repo_root / "plugins" / PLUGIN_NAME / "skills"
    if not skills_dir.is_dir():
        return [f"missing skills directory: {skills_dir}"]

    actual_dirs = sorted(p.name for p in skills_dir.iterdir() if p.is_dir())
    if actual_dirs != sorted(EXPECTED_SKILLS):
        errors.append(
            f"skill directories mismatch: expected {sorted(EXPECTED_SKILLS)}, got {actual_dirs}"
        )

    for skill_name in EXPECTED_SKILLS:
        skill_md = skills_dir / skill_name / "SKILL.md"
        if not skill_md.is_file():
            errors.append(f"missing SKILL.md: {skill_md}")
            continue
        text = skill_md.read_text(encoding="utf-8")
        try:
            fm = parse_frontmatter(text)
        except ValueError as exc:
            errors.append(f"{skill_md}: {exc}")
            continue

        if fm.get("name") != skill_name:
            errors.append(f"{skill_md}: frontmatter name {fm.get('name')!r} != {skill_name!r}")
        desc = fm.get("description")
        if not _is_nonempty_str(desc):
            errors.append(f"{skill_md}: missing frontmatter 'description'")
        elif not _has_bilingual_triggers(str(desc)):
            errors.append(
                f"{skill_md}: frontmatter 'description' must include quoted bilingual (ja/en) triggers"
            )
        if fm.get("license") != EXPECTED_LICENSE:
            errors.append(
                f"{skill_md}: frontmatter license must be {EXPECTED_LICENSE!r}, got {fm.get('license')!r}"
            )
        if not _is_nonempty_str(fm.get("compatibility")):
            errors.append(f"{skill_md}: missing frontmatter 'compatibility'")

        metadata = fm.get("metadata")
        if not isinstance(metadata, dict):
            errors.append(f"{skill_md}: missing frontmatter 'metadata' mapping")
        else:
            skill_ver = metadata.get("version")
            if not _is_nonempty_str(skill_ver):
                errors.append(f"{skill_md}: missing non-empty metadata.version")
            elif expected_version and str(skill_ver).strip() != expected_version:
                errors.append(
                    f"{skill_md}: metadata.version {skill_ver!r} != manifest version {expected_version!r}"
                )
    return errors


def _iter_non_code_lines(text: str) -> List[Tuple[int, str]]:
    result: List[Tuple[int, str]] = []
    fence_char = ""
    fence_len = 0
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not fence_char:
            open_match = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", line)
            if open_match:
                marker, info = open_match.group(1), open_match.group(2)
                if not (marker[0] == "`" and "`" in info):
                    fence_char = marker[0]
                    fence_len = len(marker)
                    continue
            result.append((lineno, line))
        else:
            close_match = re.match(r"^\s{0,3}(`{3,}|~{3,})\s*$", line)
            if (
                close_match
                and close_match.group(1)[0] == fence_char
                and len(close_match.group(1)) >= fence_len
            ):
                fence_char = ""
                fence_len = 0
    return result


def _mask_inline_code_block(block: str) -> str:
    out: List[str] = []
    i = 0
    n_len = len(block)
    while i < n_len:
        if block[i] == "\\" and i + 1 < n_len and block[i + 1] in ("`", "\\"):
            out.append(block[i : i + 2])
            i += 2
            continue
        if block[i] != "`":
            out.append(block[i])
            i += 1
            continue
        tick_end = i
        while tick_end < n_len and block[tick_end] == "`":
            tick_end += 1
        tick_count = tick_end - i

        search = tick_end
        close_end: Optional[int] = None
        while search < n_len:
            if block[search] == "`":
                run_end = search
                while run_end < n_len and block[run_end] == "`":
                    run_end += 1
                if run_end - search == tick_count:
                    close_end = run_end
                    break
                search = run_end
            else:
                search += 1

        if close_end is not None:
            out.extend("\n" if ch == "\n" else " " for ch in block[i:close_end])
            i = close_end
        else:
            out.append(block[i:tick_end])
            i = tick_end
    return "".join(out)


def _iter_masked_non_code_lines(text: str) -> List[Tuple[int, str, str]]:
    """Return (lineno, raw_line, masked_line) tuples outside fenced code blocks."""
    raw_lines = _iter_non_code_lines(text)
    if not raw_lines:
        return []

    paragraphs: List[List[Tuple[int, str]]] = []
    current: List[Tuple[int, str]] = []
    prev_lineno = -2
    for lineno, line in raw_lines:
        if not line.strip():
            if current:
                paragraphs.append(current)
                current = []
            paragraphs.append([(lineno, line)])
            prev_lineno = lineno
            continue
        if current and lineno != prev_lineno + 1:
            paragraphs.append(current)
            current = []
        current.append((lineno, line))
        prev_lineno = lineno
    if current:
        paragraphs.append(current)

    result: List[Tuple[int, str, str]] = []
    for para in paragraphs:
        joined = "\n".join(line for _, line in para)
        masked_lines = _mask_inline_code_block(joined).split("\n")
        for (lineno, raw_line), masked_line in zip(para, masked_lines):
            result.append((lineno, raw_line, masked_line))
    return result


def _extract_inline_link_targets(masked_line: str) -> List[str]:
    targets: List[str] = []
    pos = 0
    length = len(masked_line)
    while True:
        idx = masked_line.find("](", pos)
        if idx == -1:
            break
        cur = idx + 2
        while cur < length and masked_line[cur] in (" ", "\t"):
            cur += 1
        if cur >= length:
            break

        dest = ""
        valid = False
        if masked_line[cur] == "<":
            cur += 1
            dest_start = cur
            while cur < length and masked_line[cur] != ">":
                if masked_line[cur] == "\\" and cur + 1 < length:
                    cur += 2
                    continue
                cur += 1
            if cur < length and masked_line[cur] == ">":
                dest = masked_line[dest_start:cur]
                cur += 1
                while cur < length and masked_line[cur] in (" ", "\t"):
                    cur += 1
                if cur < length and masked_line[cur] == ")":
                    valid = True
                elif cur < length and masked_line[cur] in ('"', "'", "("):
                    cur = _skip_link_title(masked_line, cur)
                    if cur != -1:
                        while cur < length and masked_line[cur] in (" ", "\t"):
                            cur += 1
                        valid = cur < length and masked_line[cur] == ")"
        else:
            dest_start = cur
            paren_depth = 0
            while cur < length:
                ch = masked_line[cur]
                if ch in (" ", "\t"):
                    break
                if ch == "(":
                    paren_depth += 1
                elif ch == ")":
                    if paren_depth == 0:
                        break
                    paren_depth -= 1
                cur += 1
            if paren_depth == 0:
                dest = masked_line[dest_start:cur]
                if cur < length and masked_line[cur] == ")":
                    valid = True
                elif cur < length and masked_line[cur] in (" ", "\t"):
                    while cur < length and masked_line[cur] in (" ", "\t"):
                        cur += 1
                    if cur < length and masked_line[cur] == ")":
                        valid = True
                    elif cur < length and masked_line[cur] in ('"', "'", "("):
                        cur = _skip_link_title(masked_line, cur)
                        if cur != -1:
                            while cur < length and masked_line[cur] in (" ", "\t"):
                                cur += 1
                            valid = cur < length and masked_line[cur] == ")"

        if valid and dest:
            targets.append(dest)
            pos = cur + 1
        else:
            pos = idx + 2
    return targets


def _skip_link_title(line: str, start: int) -> int:
    quote = line[start]
    close_ch = ")" if quote == "(" else quote
    cur = start + 1
    while cur < len(line):
        if line[cur] == "\\" and cur + 1 < len(line):
            cur += 2
            continue
        if line[cur] == close_ch:
            return cur + 1
        cur += 1
    return -1


def _validate_link_target(
    md_path: Path,
    lineno: int,
    raw_target: str,
    errors: List[str],
    boundary_root: Optional[Path] = None,
) -> None:
    target = raw_target.strip()
    if not target or target.startswith("#") or _URL_SCHEME_RE.match(target):
        return
    rel_part = unquote(target.split("#", 1)[0].split("?", 1)[0])
    if not rel_part:
        return
    if rel_part.startswith("/") or Path(rel_part).is_absolute():
        errors.append(
            f"{md_path}:{lineno}: absolute filesystem path not allowed '{raw_target}'"
        )
        return
    resolved = (md_path.parent / rel_part).resolve()
    if boundary_root is not None:
        b_resolved = boundary_root.resolve()
        if resolved != b_resolved and b_resolved not in resolved.parents:
            errors.append(
                f"{md_path}:{lineno}: relative link escapes root boundary '{raw_target}'"
            )
            return
    if not resolved.exists():
        errors.append(f"{md_path}:{lineno}: broken relative link '{raw_target}'")


def check_markdown_links(
    md_files: Sequence[Path], boundary_root: Optional[Path] = None
) -> List[str]:
    """Verify relative Markdown links and SKILL.md reference paths exist."""
    errors: List[str] = []
    for md_path in md_files:
        text = md_path.read_text(encoding="utf-8")
        lines = _iter_masked_non_code_lines(text)
        ref_defs: Dict[str, Tuple[int, str]] = {}

        for lineno, raw_line, _ in lines:
            ref_match = _REF_DEF_RE.match(raw_line)
            if ref_match:
                label = ref_match.group(1).strip().lower()
                dest = (ref_match.group(2) or ref_match.group(3) or "").strip()
                ref_defs[label] = (lineno, dest)
                _validate_link_target(
                    md_path, lineno, dest, errors, boundary_root=boundary_root
                )

        for lineno, raw_line, masked in lines:
            if md_path.name == "SKILL.md":
                for ref_match in _SKILL_REF_PATH_RE.finditer(raw_line):
                    ref_target = ref_match.group(1)
                    resolved = (md_path.parent / ref_target).resolve()
                    if not resolved.exists():
                        errors.append(
                            f"{md_path}:{lineno}: broken reference path '{ref_target}'"
                        )

            for raw_target in _extract_inline_link_targets(masked):
                _validate_link_target(
                    md_path, lineno, raw_target, errors, boundary_root=boundary_root
                )
            for ref_use in _REF_LINK_RE.finditer(masked):
                raw_label = raw_line[ref_use.start(2) : ref_use.end(2)]
                if not raw_label:
                    raw_label = raw_line[ref_use.start(1) : ref_use.end(1)]
                label = raw_label.strip().lower()
                if label not in ref_defs:
                    errors.append(
                        f"{md_path}:{lineno}: undefined reference link label '[{label}]'"
                    )
    return errors


def check_ai_words(
    files: Sequence[Path],
    exclude_names: Collection[str] = ("ai-words-ja.md",),
    banned_words: Optional[Sequence[Tuple[str, str]]] = None,
) -> List[str]:
    """Scan Markdown and JSON files for banned Japanese AI words."""
    pairs = list(banned_words) if banned_words is not None else load_banned_ai_words()
    errors: List[str] = []
    for file_path in files:
        if file_path.name in exclude_names:
            continue
        text = file_path.read_text(encoding="utf-8")
        if file_path.suffix.lower() == ".md":
            lines = [
                (lineno, masked)
                for lineno, _, masked in _iter_masked_non_code_lines(text)
            ]
        else:
            lines = list(enumerate(text.splitlines(), start=1))
        for lineno, line in lines:
            for banned, preferred in pairs:
                if banned in line:
                    errors.append(
                        f"{file_path}:{lineno}: banned AI word '{banned}' (use: {preferred})"
                    )
    return errors


def check_python_comments(py_files: Sequence[Path]) -> List[str]:
    """Enforce '# 理由:' comment convention across Python files via ast and tokenize."""
    errors: List[str] = []
    non_code_tokens = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    for py_path in py_files:
        try:
            text = py_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            errors.append(f"{py_path}: read/decode error: {exc}")
            continue
        try:
            ast.parse(text, filename=str(py_path))
            tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        except (tokenize.TokenError, IndentationError, SyntaxError, ValueError) as exc:
            errors.append(f"{py_path}: syntax/tokenize error: {exc}")
            continue

        code_lines: Set[int] = set()
        for tok in tokens:
            if tok.type not in non_code_tokens:
                for line_no in range(tok.start[0], tok.end[0] + 1):
                    code_lines.add(line_no)

        reason_block_col = -1
        reason_block_last_line = -1
        for tok in tokens:
            if tok.type != tokenize.COMMENT:
                continue
            lineno, col = tok.start
            comment = tok.string
            is_standalone = lineno not in code_lines

            if lineno == 1 and col == 0 and comment.startswith("#!"):
                reason_block_col = -1
                reason_block_last_line = -1
                continue
            if (
                (lineno == 1 or (lineno == 2 and 1 not in code_lines))
                and col == 0
                and is_standalone
                and _CODING_RE.match(comment)
            ):
                reason_block_col = -1
                reason_block_last_line = -1
                continue
            if _REASON_COMMENT_RE.match(comment):
                if is_standalone:
                    reason_block_col = col
                    reason_block_last_line = lineno
                else:
                    reason_block_col = -1
                    reason_block_last_line = -1
                continue
            if (
                is_standalone
                and reason_block_col == col
                and lineno == reason_block_last_line + 1
            ):
                reason_block_last_line = lineno
                continue

            reason_block_col = -1
            reason_block_last_line = -1
            errors.append(
                f"{py_path}:{lineno}: disallowed comment (only '# 理由:' is permitted): {comment}"
            )
    return errors


def check_python_syntax_floor(py_files: Sequence[Path], floor: Tuple[int, int] = HOST_PYTHON_FLOOR) -> List[str]:
    errors: List[str] = []
    for py_path in py_files:
        try:
            text = py_path.read_text(encoding="utf-8")
            ast.parse(text, filename=str(py_path), feature_version=floor)
        except (UnicodeDecodeError, OSError) as exc:
            errors.append(f"{py_path}: read/decode error: {exc}")
        except SyntaxError as exc:
            errors.append(f"{py_path}:{exc.lineno}: not valid Python {floor[0]}.{floor[1]} syntax: {exc.msg}")
        except ValueError as exc:
            errors.append(f"{py_path}: not valid Python {floor[0]}.{floor[1]} source: {exc}")
    return errors


def collect_repo_files(repo_root: Path) -> Tuple[List[Path], List[Path], List[Path]]:
    md_files: List[Path] = []
    json_files: List[Path] = []
    py_files: List[Path] = []
    skip_dirs = {".git", "__pycache__", ".venv"}

    for dirpath, dirnames, filenames in os.walk(repo_root):
        dir_p = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in skip_dirs and not (dir_p / d).is_symlink()
        )
        for fname in sorted(filenames):
            path = dir_p / fname
            if path.is_symlink():
                continue
            suffix = path.suffix.lower()
            if suffix == ".md":
                md_files.append(path)
            elif suffix == ".json":
                json_files.append(path)
            elif suffix == ".py":
                py_files.append(path)
    return md_files, json_files, py_files


class TestRepositoryGate(unittest.TestCase):
    def test_manifests_and_versions(self) -> None:
        errors, version = check_manifests(REPO_ROOT)
        self.assertEqual(errors, [], "\n".join(errors))
        self.assertTrue(version)

    def test_skills_frontmatter_and_versions(self) -> None:
        _, version = check_manifests(REPO_ROOT)
        errors = check_skills(REPO_ROOT, version)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_markdown_relative_links(self) -> None:
        md_files, _, _ = collect_repo_files(REPO_ROOT)
        errors = check_markdown_links(md_files, boundary_root=REPO_ROOT)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_ai_words_dictionary_sync(self) -> None:
        all_terms = extract_all_ai_dict_terms()
        banned_terms = {term for term, _ in load_banned_ai_words()}
        self.assertEqual(banned_terms | AMBIGUOUS_TERMS, all_terms)

    def test_no_banned_ai_words(self) -> None:
        md_files, json_files, _ = collect_repo_files(REPO_ROOT)
        errors = check_ai_words(md_files + json_files)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_python_comment_convention(self) -> None:
        _, _, py_files = collect_repo_files(REPO_ROOT)
        errors = check_python_comments(py_files)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_python_syntax_host_floor(self) -> None:
        _, _, py_files = collect_repo_files(REPO_ROOT)
        errors = check_python_syntax_floor(py_files)
        self.assertEqual(errors, [], "\n".join(errors))


class TestGateLogic(unittest.TestCase):
    def _write_manifests(
        self,
        root: Path,
        mkt_data: Dict[str, object],
        claude_data: Dict[str, object],
        agy_data: Dict[str, object],
    ) -> None:
        plugin_dir = root / "plugins" / PLUGIN_NAME
        (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (plugin_dir / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (plugin_dir / ".antigravity-plugin").mkdir(parents=True, exist_ok=True)
        (root / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps(mkt_data), encoding="utf-8"
        )
        (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
            json.dumps(claude_data), encoding="utf-8"
        )
        (plugin_dir / ".antigravity-plugin" / "plugin.json").write_text(
            json.dumps(agy_data), encoding="utf-8"
        )
        (root / "LICENSE").write_text(f"{EXPECTED_LICENSE}\n", encoding="utf-8")

    def test_m1_manifest_empty_and_wrong_types_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_manifests(
                root,
                {
                    "name": "mkt",
                    "description": "d",
                    "owner": {"name": ""},
                    "plugins": [
                        {
                            "name": PLUGIN_NAME,
                            "source": f"./plugins/{PLUGIN_NAME}",
                            "description": "d",
                            "version": "   ",
                        }
                    ],
                },
                {
                    "name": PLUGIN_NAME,
                    "version": "   ",
                    "description": 123,
                    "author": {"name": ["bad"]},
                    "license": EXPECTED_LICENSE,
                },
                {
                    "name": PLUGIN_NAME,
                    "displayName": "   ",
                    "version": "   ",
                    "description": ["bad"],
                    "author": {"name": ""},
                },
            )
            errors, version = check_manifests(root)
            self.assertEqual(version, "")
            self.assertGreaterEqual(len(errors), 6)

    def test_m2_manifest_absolute_source_and_duplicate_entry_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            abs_plugin = str((root / "plugins" / PLUGIN_NAME).resolve())
            self._write_manifests(
                root,
                {
                    "name": "mkt",
                    "description": "d",
                    "owner": {"name": "Owner"},
                    "plugins": [
                        {
                            "name": PLUGIN_NAME,
                            "source": abs_plugin,
                            "description": "d",
                            "version": "0.1.0",
                        },
                        {
                            "name": PLUGIN_NAME,
                            "source": f"./plugins/{PLUGIN_NAME}",
                            "description": "d2",
                            "version": "0.1.0",
                        },
                    ],
                },
                {
                    "name": PLUGIN_NAME,
                    "version": "0.1.0",
                    "description": "d",
                    "author": {"name": "Owner"},
                    "license": EXPECTED_LICENSE,
                },
                {
                    "name": PLUGIN_NAME,
                    "displayName": PLUGIN_NAME,
                    "version": "0.1.0",
                    "description": "d",
                    "author": {"name": "Owner"},
                },
            )
            errors, _ = check_manifests(root)
            self.assertTrue(any("duplicate" in err for err in errors))

            self._write_manifests(
                root,
                {
                    "name": "mkt",
                    "description": "d",
                    "owner": {"name": "Owner"},
                    "plugins": [
                        {
                            "name": PLUGIN_NAME,
                            "source": abs_plugin,
                            "description": "d",
                            "version": "0.1.0",
                        }
                    ],
                },
                {
                    "name": PLUGIN_NAME,
                    "version": "0.1.0",
                    "description": "d",
                    "author": {"name": "Owner"},
                    "license": EXPECTED_LICENSE,
                },
                {
                    "name": PLUGIN_NAME,
                    "displayName": PLUGIN_NAME,
                    "version": "0.1.0",
                    "description": "d",
                    "author": {"name": "Owner"},
                },
            )
            errors2, _ = check_manifests(root)
            self.assertTrue(any("relative path" in err for err in errors2))

    def test_m3_skill_missing_version_when_expected_empty_and_bilingual_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_root = root / "plugins" / PLUGIN_NAME / "skills"
            for idx, name in enumerate(EXPECTED_SKILLS):
                sdir = skills_root / name
                sdir.mkdir(parents=True)
                if idx == 0:
                    (sdir / "SKILL.md").write_text(
                        f"---\nname: {name}\ndescription: >+\n  \"build123d で設計する\"\n"
                        f"license: {EXPECTED_LICENSE}\ncompatibility: macOS\nmetadata:\n  phase: p1\n---\n",
                        encoding="utf-8",
                    )
                else:
                    (sdir / "SKILL.md").write_text(
                        f"---\nname: {name}\ndescription: >\n  \"設計する\" \"design a part\"\n"
                        f"license: {EXPECTED_LICENSE}\ncompatibility: macOS\nmetadata:\n  version: \"0.1.0\"\n---\n",
                        encoding="utf-8",
                    )
            errors = check_skills(root, "")
            self.assertTrue(any("bilingual" in err for err in errors))
            self.assertTrue(any("metadata.version" in err for err in errors))

    def test_python_syntax_floor_rejects_newer_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = Path(tmp) / "ok.py"
            ok.write_text("if (n := 3) > 2:\n    x: 'int | None' = None\n", encoding="utf-8")
            new_syntax = Path(tmp) / "new_syntax.py"
            new_syntax.write_text("match 1:\n    case 1:\n        pass\n", encoding="utf-8")
            null_byte = Path(tmp) / "null_byte.py"
            null_byte.write_bytes(b"x = 1\x00\n")
            errors = check_python_syntax_floor([ok, new_syntax, null_byte])
            self.assertEqual(len(errors), 2, errors)
            self.assertIn("new_syntax.py:", errors[0])
            self.assertIn("not valid Python 3.9 syntax", errors[0])
            self.assertIn("null_byte.py", errors[1])

    def test_unlicensed_gate_rejects_mit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_manifests(
                root,
                {
                    "name": "mkt",
                    "description": "d",
                    "owner": {"name": "Owner"},
                    "plugins": [
                        {
                            "name": PLUGIN_NAME,
                            "source": f"./plugins/{PLUGIN_NAME}",
                            "description": "d",
                            "version": "0.1.0",
                        }
                    ],
                },
                {
                    "name": PLUGIN_NAME,
                    "version": "0.1.0",
                    "description": "d",
                    "author": {"name": "Owner"},
                    "license": "MIT",
                },
                {
                    "name": PLUGIN_NAME,
                    "displayName": PLUGIN_NAME,
                    "version": "0.1.0",
                    "description": "d",
                    "author": {"name": "Owner"},
                },
            )
            (root / "LICENSE").write_text("MIT License\n", encoding="utf-8")
            errors, _ = check_manifests(root)
            joined = "\n".join(errors)
            self.assertIn("plugin.json license", joined)
            self.assertIn("LICENSE must declare", joined)

    def test_m4_markdown_links_fences_backticks_and_ref_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.md").write_text("# OK\n", encoding="utf-8")
            (root / "file(1).md").write_text("# Paren\n", encoding="utf-8")
            doc = root / "doc.md"
            doc.write_text(
                "\n".join(
                    [
                        "[ok paren](file(1).md)",
                        "[ok ref][r_ok]",
                        "``code`` and [broken inline](missing_after_double.md) and `end`",
                        "```inline```",
                        "[broken after fake fence](missing_after_fence.md)",
                        "[broken angle](<missing file.md>)",
                        "[broken single quote](missing_sq.md 'title')",
                        "[broken ref][r_bad]",
                        "",
                        "[r_ok]: ok.md",
                        "[r_bad]: missing_ref.md",
                    ]
                ),
                encoding="utf-8",
            )
            errors = check_markdown_links([doc])
            joined = "\n".join(errors)
            self.assertNotIn("file(1).md", joined)
            self.assertIn("missing_after_double.md", joined)
            self.assertIn("missing_after_fence.md", joined)
            self.assertIn("missing file.md", joined)
            self.assertIn("missing_sq.md", joined)
            self.assertIn("missing_ref.md", joined)
            self.assertEqual(len(errors), 5)

    def test_ai_words_detection_and_fence_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "note.md"
            bad.write_text(
                "\n".join(
                    [
                        "```inline```",
                        "試し片を使う。",
                        "`試し片` は伏せる。",
                        "```md",
                        "試し片",
                        "```",
                    ]
                ),
                encoding="utf-8",
            )
            errors = check_ai_words([bad])
            self.assertEqual(len(errors), 1)
            self.assertIn("note.md:2:", errors[0])

    def test_m5_m6_python_comments_exploits_and_indentation_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exploits = root / "exploits.py"
            exploits.write_text(
                "\n".join(
                    [
                        "x = 1  #! bad shebang",
                        "y = 2  # TODO: fix encoding=utf-8",
                        "a = 1  # 理由: inline reason",
                        "b = 2  # disallowed aligned inline comment",
                        "# 理由:",
                        "# 理由:   ",
                        "# 理由: 有効な複数行理由",
                        "# 続く理由行",
                        "z = 3  # disallowed normal comment",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            errors = check_python_comments([exploits])
            lines_flagged = [int(err.split(":")[1]) for err in errors]
            self.assertEqual(lines_flagged, [1, 2, 4, 5, 6, 9])

            broken = root / "broken_indent.py"
            broken.write_text("if True:\n    x = 1\n  y = 2\n", encoding="utf-8")
            indent_errors = check_python_comments([broken])
            self.assertEqual(len(indent_errors), 1)
            self.assertIn("syntax/tokenize error", indent_errors[0])

    def test_review_repro_python_syntax_pep263_and_bad_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            syntax_err = root / "syntax_err.py"
            syntax_err.write_text("def f(x y):\n    pass\n", encoding="utf-8")
            self.assertTrue(check_python_comments([syntax_err]))

            line2_coding = root / "line2_coding.py"
            line2_coding.write_text("x = 1\n# coding: utf-8\n", encoding="utf-8")
            self.assertTrue(check_python_comments([line2_coding]))

            bad_utf8 = root / "bad_utf8.py"
            bad_utf8.write_bytes(b"# \x82\xa0\n")
            errors = check_python_comments([bad_utf8])
            self.assertEqual(len(errors), 1)

    def test_review_repro_markdown_absolute_escape_and_parser_edges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            (repo_dir / "ok.md").write_text("# OK\n", encoding="utf-8")
            (root / "outside.md").write_text("# Outside\n", encoding="utf-8")

            doc = repo_dir / "doc.md"
            doc.write_text(
                "\n".join(
                    [
                        "[abs](/etc/hosts)",
                        "[escape](../outside.md)",
                        "[`ok.md`][]",
                        "Literal \\` and [broken_esc](missing_esc.md) and \\` end",
                        "See ``[not_link](missing_ml1.md)",
                        "and [also_not](missing_ml2.md)`` end",
                        "![img][undef_img_ref]",
                        "",
                        "[`ok.md`]: ok.md",
                    ]
                ),
                encoding="utf-8",
            )
            errors = check_markdown_links([doc], boundary_root=repo_dir)
            joined = "\n".join(errors)
            self.assertIn("/etc/hosts", joined)
            self.assertIn("outside.md", joined)
            self.assertNotIn("`ok.md`", joined)
            self.assertIn("missing_esc.md", joined)
            self.assertNotIn("missing_ml1.md", joined)
            self.assertNotIn("missing_ml2.md", joined)
            self.assertIn("undef_img_ref", joined)

    def test_review_repro_frontmatter_multi_quoted_value(self) -> None:
        text = '---\nname: s\ndescription: "日本語" "CAD 3D"\n---\n'
        fm = parse_frontmatter(text)
        self.assertEqual(fm.get("description"), '"日本語" "CAD 3D"')


if __name__ == "__main__":
    unittest.main()
