"""Messages that end with the command that fixes the problem.

Every hint has one shape, in the ``aion`` CLI and in the chat UI it bundles:
the reason, a colon, a blank line, then each command on its own line indented
by two spaces. A command on its own line can be copied whole and is not lost in
the sentence around it; no colour, since these messages also reach logs and CI.
"""

from __future__ import annotations


def format_hint(reason: str, *commands: str, note: str | None = None) -> str:
    """The reason, then ``commands`` one per indented line, then ``note``.

    Args:
        reason: One or more sentences without the final punctuation; the colon
            that introduces the commands is added here.
        commands: The commands to run, in the order to try them. A command may
            carry a trailing ``# comment`` that says when to pick it.
        note: An optional paragraph after the commands.
    """
    lines = [f"{reason}:", "", *(f"  {command}" for command in commands)]
    if note:
        lines += ["", note]
    return "\n".join(lines)
