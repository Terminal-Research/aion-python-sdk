"""Install and update catalog skill packages with the shared host installer."""

import subprocess

import asyncclick as click

from ..services.chat.launcher import build_chat_environment, resolve_chat_command


@click.command(
    context_settings={"ignore_unknown_options": True, "help_option_names": []},
    help="Install and update workspace skills for local agent hosts.",
)
@click.argument("arguments", nargs=-1, type=click.UNPROCESSED)
def skills(arguments: tuple[str, ...]) -> None:
    """Run the shared installer with the Python credential store.

    Args:
        arguments: Installer command and options in their original order.
    """
    command = [*resolve_chat_command(), "skills", *arguments]
    result = subprocess.run(command, check=False, env=build_chat_environment())
    if result.returncode:
        raise click.exceptions.Exit(result.returncode)
