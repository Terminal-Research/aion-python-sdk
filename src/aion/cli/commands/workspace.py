"""Select the workspace for the Python CLI's signed-in account."""

import asyncclick as click

from ..services.chat.launcher import BinaryResolutionError, launch_chat_command


@click.command(help="List your workspaces or switch your login by name or UUID.")
@click.argument("name_or_uuid", required=False, metavar="[NAME-OR-UUID]")
def workspace(name_or_uuid: str | None) -> None:
    """List or switch workspaces using the same credentials as chat and skills.

    Args:
        name_or_uuid: Workspace to activate. Omit it to list memberships.
    """
    arguments = ["workspace"]
    if name_or_uuid is not None:
        arguments.append(name_or_uuid)
    try:
        code = launch_chat_command(arguments)
    except BinaryResolutionError as exc:
        raise click.ClickException(str(exc)) from exc
    if code:
        raise click.exceptions.Exit(code)
