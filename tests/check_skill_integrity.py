#!/usr/bin/env python3
"""
check_skill_integrity.py — Static CI & hygiene gate for the easyeda-cli skill package.

Verifies:
  1. SKILL.md stays within thin-kernel budget (<= 230 lines, <= 12288 bytes)
  2. Frontmatter hygiene (no overly broad bare "CLI" / "Source API" triggers)
  3. Safety guardrails present (place*Order & get*OrderUrl ban, AC/>48V/LiPo halt)
  4. All internal references/ and scripts/ paths mentioned in Markdown exist
  5. Syntax checks: bash -n on all *.sh, py_compile on all *.py
  6. Privacy hygiene: no personal home paths, real LAN IPs, or local project names
"""

from __future__ import annotations

import py_compile
import re
import subprocess
import sys
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
MAX_SKILL_LINES = 230
MAX_SKILL_BYTES = 12288

errors: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        errors.append(msg)


def main() -> int:
    skill_md = SKILL_ROOT / "SKILL.md"
    check(skill_md.is_file(), "Missing SKILL.md at skill root")
    if not skill_md.is_file():
        print("\n".join(errors), file=sys.stderr)
        return 1

    raw = skill_md.read_bytes()
    text = raw.decode("utf-8")
    lines = text.splitlines()

    check(len(lines) <= MAX_SKILL_LINES, f"SKILL.md has {len(lines)} lines (max {MAX_SKILL_LINES})")
    check(len(raw) <= MAX_SKILL_BYTES, f"SKILL.md is {len(raw)} bytes (max {MAX_SKILL_BYTES})")

    # Frontmatter trigger checks
    fm_match = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    check(fm_match is not None, "SKILL.md missing YAML frontmatter")
    if fm_match:
        fm = fm_match.group(1)
        check('"CLI"' not in fm, 'SKILL.md frontmatter must not contain overly broad trigger "CLI"')
        check('"Source API"' not in fm, 'SKILL.md frontmatter must not contain overly broad trigger "Source API"')

    # Required financial & physical safety redlines
    check("getPcbOrderUrl" in text and "placePcbOrder" in text, "SKILL.md must forbid both place*Order and get*OrderUrl")
    check("48 V" in text or "48V" in text, "SKILL.md must include >48V / AC / LiPo electrical safety halt")

    # Verify all referenced local paths inside markdown files exist
    md_files = [skill_md, SKILL_ROOT / "README.md"] + sorted((SKILL_ROOT / "references").glob("*.md"))
    path_rx = re.compile(r"(?:references|scripts|tests)/[A-Za-z0-9._/-]+\.(?:md|sh|ps1|cmd|py)")
    for mf in md_files:
        if not mf.is_file():
            continue
        mt = mf.read_text(encoding="utf-8")
        for m in path_rx.finditer(mt):
            rel = m.group(0)
            target = SKILL_ROOT / rel
            check(target.is_file(), f"Broken local link '{rel}' referenced in {mf.relative_to(SKILL_ROOT)}")

    # Syntax check all .sh files with bash -n
    for sh in sorted(SKILL_ROOT.rglob("*.sh")):
        p = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
        check(p.returncode == 0, f"bash -n failed on {sh.relative_to(SKILL_ROOT)}: {p.stderr.strip()}")

    # Syntax check all .py files with py_compile
    for pyf in sorted(SKILL_ROOT.rglob("*.py")):
        try:
            py_compile.compile(str(pyf), doraise=True)
        except py_compile.PyCompileError as exc:
            check(False, f"py_compile failed on {pyf.relative_to(SKILL_ROOT)}: {exc}")

    # Privacy hygiene scan across all text files in skill root
    privacy_patterns = [
        (re.compile(r"/Users/(?!<)[a-zA-Z0-9._-]+/"), "Personal macOS /Users/<name> path leaked"),
        (re.compile(r"/home/(?!<)[a-zA-Z0-9._-]+/"), "Personal Linux /home/<name> path leaked"),
        (re.compile(r"C:[\\/]Users[\\/](?!<|me[\\/])[a-zA-Z0-9._-]+[\\/]"), "Personal Windows Users path leaked"),
        (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "Private LAN IP 192.168.x.x leaked"),
        (re.compile(r"imu_2026-"), "Local user session name leaked"),
    ]
    for f in sorted(SKILL_ROOT.rglob("*")):
        if not f.is_file() or f.name == "check_skill_integrity.py":
            continue
        if f.suffix.lower() not in (".md", ".sh", ".ps1", ".cmd", ".py", ".json", ".txt", ""):
            continue
        content = f.read_text(encoding="utf-8", errors="replace")
        for rx, desc in privacy_patterns:
            m = rx.search(content)
            if m:
                check(False, f"Privacy check failed in {f.relative_to(SKILL_ROOT)}: {desc} ('{m.group(0)}')")

    if errors:
        print("SKILL INTEGRITY CHECK FAILED:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(
        f"SKILL INTEGRITY CHECK PASSED: SKILL.md={len(lines)} lines / {len(raw)} bytes, "
        f"docs={len(md_files)}, all links/syntax/privacy gates clean."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
