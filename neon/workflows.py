"""The workflows of the skills shipped in `skills/`, in two context sizes (NEON-102).

`extended` is each skill's full SKILL.md; `small` is its condensed `small.md` (same rules, fewer
examples) for models with a small context window, falling back to the full text where a skill has none.
Both files are maintained by hand: change them together (see "Maintaining the small workflows" in
docs/DOCUMENTATION.md). Each rule carries an ID, `<!-- rule: dedupe -->` at the end of the line that
states it, and both files of a skill must carry the same set of IDs (tests/test_neon102.py). The IDs are
stripped before the text reaches a model (served over MCP or installed as a Claude skill).
`neon mcp` serves them to any MCP client, and setup installs the chosen size as the Claude skills.

The size is chosen at setup (`install.sh [--client] --context small|extended`, stored as "context" in
~/.config/neon/config.json) and can be overridden with NEON_CONTEXT, `neon mcp --context`, or per call.

    python3 -m neon.workflows install-skills DEST [--context small|extended]   (used by install.sh)
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys

# install.sh and install.sh --client both copy skills/ next to neon/: one level above this file.
SKILLS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills")
CONTEXTS = ("extended", "small")
DEFAULT_CONTEXT = "extended"
SMALL_FILE = "small.md"
RULE_MARKER = re.compile(r"[ \t]*<!-- rule: ([a-z0-9-]+) -->")

WORKFLOWS = {
    "neon-feedback": "Triage raw feedback or the inbox into tickets: split, dedupe, classify, urgency, release,"
                     " triage policy.",
    "neon-status": "Answer status questions: what is in progress, urgent, blocked, changed, planned.",
    "neon-release": "Patch notes, release planning and shipping a release.",
    "neon-project": "Ticket lifecycle and project data: start, block, close, duplicate, reassign, brief, state.",
    "neon-work": "Hand tickets to coding agents (Claude Code or any other): plan, claim, brief, follow up.",
}


def parse_context(value: str | None, default: str = DEFAULT_CONTEXT) -> str:
    if value in (None, ""):
        return default
    v = str(value).strip().lower()
    if v not in CONTEXTS:
        raise ValueError(f"context must be one of {', '.join(CONTEXTS)} (got {value!r})")
    return v


def configured_context(cfg: dict | None = None, override: str | None = None) -> str:
    """override (a flag) > NEON_CONTEXT > config "context" > extended."""
    return parse_context(override or os.environ.get("NEON_CONTEXT") or (cfg or {}).get("context"))


def split_front_matter(text: str) -> tuple[str, str]:
    """(front matter block including its --- lines, body)."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[:end + 5], text[end + 5:].lstrip("\n")
    return "", text.lstrip("\n")


def rule_ids(text: str) -> set[str]:
    """The rule IDs tagged in a workflow file."""
    return set(RULE_MARKER.findall(text))


def strip_rules(text: str) -> str:
    """Remove the rule ID markers: they are for maintainers and tests, not worth a model's tokens."""
    return RULE_MARKER.sub("", text)


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def has_small(name: str, skills_dir: str | None = None) -> bool:
    return os.path.isfile(os.path.join(skills_dir or SKILLS_DIR, name, SMALL_FILE))


def skill_text(name: str, context: str = DEFAULT_CONTEXT, skills_dir: str | None = None) -> str:
    """The workflow's Markdown without front matter, in the given size."""
    if name not in WORKFLOWS:
        raise ValueError(f"unknown workflow {name!r} (one of: {', '.join(WORKFLOWS)})")
    folder = os.path.join(skills_dir or SKILLS_DIR, name)
    if parse_context(context) == "small" and has_small(name, skills_dir):
        return strip_rules(_read(os.path.join(folder, SMALL_FILE))).lstrip("\n")
    path = os.path.join(folder, "SKILL.md")
    try:
        return strip_rules(split_front_matter(_read(path))[1])
    except OSError:
        raise ValueError(f"workflow {name!r} is not installed ({path} is missing): re-run install.sh") from None


def installed(skills_dir: str | None = None) -> list[str]:
    return [n for n in WORKFLOWS if os.path.isfile(os.path.join(skills_dir or SKILLS_DIR, n, "SKILL.md"))]


def install_skills(src: str, dest: str, context: str = DEFAULT_CONTEXT) -> list[str]:
    """Copy each skill folder of src into dest (replacing it). SKILL.md is written without rule ID markers;
    with context "small" it becomes its front matter + small.md, so Claude Code loads the condensed text."""
    context = parse_context(context)
    os.makedirs(dest, exist_ok=True)
    done = []
    for name in sorted(os.listdir(src)):
        skill = os.path.join(src, name, "SKILL.md")
        if not os.path.isfile(skill):
            continue
        target = os.path.join(dest, name)
        if os.path.isdir(target):
            shutil.rmtree(target)
        shutil.copytree(os.path.join(src, name), target)
        if context == "small" and has_small(name, src):  # any skill folder, not only the known workflows
            front, _ = split_front_matter(_read(skill))
            text = front + "\n" + strip_rules(_read(os.path.join(src, name, SMALL_FILE))).lstrip("\n")
        else:
            text = strip_rules(_read(skill))
        with open(os.path.join(target, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(text)
        done.append(name)
    return done


def ask_context(stream_in=None, stream_out=None) -> str:
    """Interactive choice at setup; returns the default when nothing (or garbage) is typed."""
    stream_in, stream_out = stream_in or sys.stdin, stream_out or sys.stderr
    stream_out.write("Context size for AI clients (Claude skills and `neon mcp`):\n"
                     "  extended  full workflows (triage: about 5,000 tokens): best for capable models\n"
                     "  small     condensed workflows (triage: about 1,000 tokens): for local or small-context"
                     " models\n"
                     f"Choose [extended/small] (default {DEFAULT_CONTEXT}): ")
    stream_out.flush()
    answer = (stream_in.readline() or "").strip().lower()
    for c in CONTEXTS:
        if answer and c.startswith(answer):
            return c
    if answer:
        stream_out.write(f"  unknown answer {answer!r}: using {DEFAULT_CONTEXT}\n")
    return DEFAULT_CONTEXT


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m neon.workflows")
    sub = p.add_subparsers(dest="cmd", required=True)
    ins = sub.add_parser("install-skills", help="copy the skills into DEST in the chosen context size")
    ins.add_argument("dest")
    ins.add_argument("--src", default=SKILLS_DIR)
    ins.add_argument("--context", choices=CONTEXTS, default=DEFAULT_CONTEXT)
    args = p.parse_args(argv)
    names = install_skills(args.src, args.dest, args.context)
    print(f"{', '.join(names)} ({args.context})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
