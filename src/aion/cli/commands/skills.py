"""Install and update catalog skill packages with the shared host installer."""

import asyncclick as click

from ..services.chat.launcher import BinaryResolutionError, launch_chat_command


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
    try:
        code = launch_chat_command(["skills", *arguments])
    except BinaryResolutionError as exc:
        raise click.ClickException(str(exc)) from exc
    if code:
        raise click.exceptions.Exit(code)
