"""Upload files using the active Python CLI login."""

import asyncclick as click

from ..services.chat.launcher import BinaryResolutionError, launch_chat_command


@click.command(
    context_settings={
        "allow_interspersed_args": False, "ignore_unknown_options": True, "help_option_names": [],
    },
    help="Upload a local file to your active workspace.",
)
@click.argument("arguments", nargs=-1, type=click.UNPROCESSED)
def files(arguments: tuple[str, ...]) -> None:
    """Forward the file command and options to the shared uploader.

    Args:
        arguments: Command and options in their original order.
    """
    try:
        code = launch_chat_command(["files", *arguments])
    except BinaryResolutionError as exc:
        raise click.ClickException(str(exc)) from exc
    if code:
        raise click.exceptions.Exit(code)
