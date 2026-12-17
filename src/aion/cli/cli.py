"""Main CLI entry point for Aion SDK"""

from importlib.metadata import PackageNotFoundError, version

import asyncclick as click

from aion.core.exceptions import ConfigurationError
from aion.core.utils.optional_deps import DISTRIBUTION

from . import commands
from .utils.project_env import load_project_env


try:
    __version__ = version(DISTRIBUTION)
except PackageNotFoundError:
    # Running from a source tree that was never installed - a checkout on
    # sys.path, or a build environment. Report something ordered below every
    # real release rather than a number that would look like one.
    __version__ = "0.0.0+dev"


class AionGroup(click.Group):
    """The ``aion`` command group: a configuration error ends a command with its message.

    The SDK reads its settings from the environment when a command first
    imports them, so a bad value can surface from deep inside any command.
    It is the user's to fix and its message says what to change, so it is
    printed as the command's error line rather than as a traceback.
    """

    async def invoke(self, ctx: click.Context):
        try:
            return await super().invoke(ctx)
        except ConfigurationError as error:
            raise click.ClickException(str(error)) from error


# Click hands a context's help option names down to every command below it, so
# `-h` is declared once here. `aion files` and `aion skills` declare none: they
# forward their arguments, `-h` included, to the bundled client.
@click.group(cls=AionGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=__version__, prog_name="Aion SDK")
def cli() -> None:
    """Command line interface for the Aion Python SDK."""
    # Before any command runs, and so before anything reads a setting: the
    # settings of the SDK read the process environment only.
    load_project_env()


cli.add_command(commands.serve)
cli.add_command(commands.validate)
cli.add_command(commands.chat)
cli.add_command(commands.workspace)
cli.add_command(commands.skills)
cli.add_command(commands.files)
cli.add_command(commands.logs)
cli.add_command(commands.db)

if __name__ == "__main__":
    cli()
