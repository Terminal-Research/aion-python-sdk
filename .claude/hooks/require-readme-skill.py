#!/usr/bin/env python3
"""Deny edits to the public READMEs until the public-readme skill has been invoked in the session.

Claude Code runs this script as a PreToolUse hook for its file-editing tools
(see .claude/settings.json) and passes the hook input as JSON on stdin. The
two files of READMES, the PyPI page and the npm page of this repository, may
be edited only when the session's transcript holds a Skill tool call for
SKILL, which decides what belongs on a package page. Otherwise the script
denies the call, and Claude reads the reason. A transcript that cannot be
read denies too. Every other target passes with no output.

The repository is the folder two levels above this script, so the check does
not depend on the folder a session starts in.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SKILL = "public-readme"
READMES = ("README.md", "libs/aion-chat-ui/README.md")
REPO_ROOT = Path(__file__).resolve().parents[2]

# Compared without case: on a file system that ignores it, readme.md is README.md.
_READMES = frozenset(readme.casefold() for readme in READMES)

# What Claude does next, appended to every denial.
INSTRUCTION = (
    f"Invoke the {SKILL} skill with the Skill tool, follow its workflow and this repository's AGENTS.md, "
    "then make the edit again."
)


def is_public_readme(file_path: str, cwd: str | None) -> bool:
    """Whether ``file_path`` is one of the READMES of this repository."""
    path = Path(file_path)
    if not path.is_absolute():
        path = Path(cwd or os.getcwd()) / path
    try:
        relative = path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return False
    return relative.as_posix().casefold() in _READMES


def skill_invoked(transcript_path: str) -> bool:
    """Whether the transcript holds a Skill tool call for SKILL; a line that does not parse is skipped.

    Raises:
        OSError: The transcript cannot be read.
    """
    with open(transcript_path, encoding="utf-8") as transcript:
        for line in transcript:
            if SKILL not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for item in content:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "tool_use"
                    and item.get("name") == "Skill"
                    and isinstance(item.get("input"), dict)
                    and item["input"].get("skill") == SKILL
                ):
                    return True
    return False


def deny(reason: str) -> None:
    """Print the PreToolUse decision that refuses the tool call with ``reason``."""
    decision = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }
    print(json.dumps({"hookSpecificOutput": decision}))


def main() -> int:
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(hook_input, dict):
        return 0
    tool_input = hook_input.get("tool_input")
    file_path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(file_path, str) or not is_public_readme(file_path, hook_input.get("cwd")):
        return 0

    readmes = " and ".join(READMES)
    transcript_path = hook_input.get("transcript_path")
    try:
        if not isinstance(transcript_path, str) or not transcript_path:
            raise OSError("the hook input names no transcript")
        invoked = skill_invoked(transcript_path)
    except (OSError, UnicodeDecodeError) as error:
        deny(
            f"The session transcript could not be read ({error}), so it is unknown whether the {SKILL} skill "
            f"was invoked. {readmes} are edited only after it has been. {INSTRUCTION}"
        )
        return 0
    if not invoked:
        deny(
            f"{readmes} are the PyPI page and the npm page of this repository, and are edited only after the "
            f"{SKILL} skill has been invoked in this session. {INSTRUCTION}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
