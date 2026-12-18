#!/usr/bin/env python3
"""CI reminder (NEON-102): a pull request that changes a skill's SKILL.md should change its small.md too.

Each skill exists twice: skills/<skill>/SKILL.md (extended) and skills/<skill>/small.md (condensed, for
small-context models), both maintained by hand. The rule-ID test catches a tagged rule missing from one
side; this check catches the edit nobody tagged. When a pull request changes a SKILL.md and not its
small.md, it fails unless the pull request description explains why, with a line such as:

    small.md unchanged: wording fix only, no rule changed

Usage (GitHub Actions passes the PR body in PR_BODY):
    python3 scripts/check_small_md.py --base <base sha>          # compares <base>...HEAD
    python3 scripts/check_small_md.py --changed skills/neon-status/SKILL.md ...   # explicit file list
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

SKILL_FILE = re.compile(r"^skills/([^/]+)/SKILL\.md$")
WAIVER = re.compile(r"^\s*small\.md unchanged:\s*\S", re.IGNORECASE | re.MULTILINE)


def skills_missing_small(changed: list[str], repo: str = ".") -> list[str]:
    """Skills whose SKILL.md changed while their small.md (when the skill has one) did not."""
    changed_set = set(changed)
    out = []
    for path in changed:
        m = SKILL_FILE.match(path)
        if not m:
            continue
        small = f"skills/{m.group(1)}/small.md"
        if small not in changed_set and os.path.isfile(os.path.join(repo, small)):
            out.append(m.group(1))
    return sorted(set(out))


def has_waiver(body: str | None) -> bool:
    return bool(WAIVER.search(body or ""))


def changed_files(base: str) -> list[str]:
    out = subprocess.run(["git", "diff", "--name-only", f"{base}...HEAD"], capture_output=True, text=True,
                         check=True).stdout
    return [line for line in out.splitlines() if line]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--base", help="base commit of the pull request")
    src.add_argument("--changed", nargs="*", help="changed file paths (instead of --base)")
    p.add_argument("--body", default=os.environ.get("PR_BODY", ""), help="pull request description (default: $PR_BODY)")
    args = p.parse_args(argv)
    missing = skills_missing_small(args.changed if args.changed is not None else changed_files(args.base))
    if not missing:
        print("ok: every changed SKILL.md comes with its small.md")
        return 0
    names = ", ".join(missing)
    if has_waiver(args.body):
        print(f"::notice::SKILL.md changed without small.md for {names}; the PR description says why.")
        return 0
    for name in missing:
        print(f"::error file=skills/{name}/SKILL.md::skills/{name}/SKILL.md changed but skills/{name}/small.md"
              " did not. Update the small version too (same rule, same <!-- rule: ID -->), or add a line"
              " 'small.md unchanged: <reason>' to the pull request description.")
    print(f"SKILL.md changed without small.md: {names}. See 'Maintaining the small workflows' in"
          " docs/DOCUMENTATION.md.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
