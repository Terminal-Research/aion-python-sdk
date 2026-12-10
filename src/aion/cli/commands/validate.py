"""``aion validate``: check a project's agents before deploying them."""

from __future__ import annotations

from typing import Optional

import asyncclick as click

from aion.cli.services import validate as service
from aion.core.utils.hints import format_hint
from aion.core.utils.optional_deps import (
    MissingOptionalDependency,
    is_own_module,
    missing_server_extra_error,
)


@click.command(name="validate")
@click.option(
    "--local",
    is_flag=True,
    default=False,
    help="Check aion.yaml only, without asking the platform; needs no credentials.",
)
@click.option(
    "--version-id",
    default=None,
    help="Compare the agents with those a deployment version registered; without it they are checked as new.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help='Print {"valid": ..., "issues": [...], "warnings": [...]} instead of text.',
)
async def validate(local: bool, version_id: Optional[str], as_json: bool) -> None:
    """Check that the platform would accept the agents of aion.yaml.

    Reads aion.yaml as `aion serve` does, builds the manifest, Agent Cards and
    configuration documents a deployment publishes, and asks the platform
    whether it would register them, with AION_CLIENT_ID and AION_CLIENT_SECRET.
    Exits with 1 when an issue is found.
    """
    try:
        from aion.core.settings import api_settings

        config, issues, warnings = service.check_configuration()
        report = service.ValidationReport(issues=issues, warnings=warnings)
        if config is not None:
            manifest, behaviors = service.build_registration_documents(config)
            if not local:
                if not api_settings.has_credentials:
                    raise click.ClickException(
                        format_hint(
                            "Asking the platform needs AION_CLIENT_ID and AION_CLIENT_SECRET. "
                            "Set them, or check aion.yaml only with",
                            "aion validate --local",
                        )
                    )
                report.issues.extend(
                    await service.check_on_platform(manifest, behaviors, version_id=version_id)
                )
                report.platform_checked = True
    except MissingOptionalDependency as ex:
        raise click.ClickException(str(missing_server_extra_error("aion validate", ex))) from ex
    except ModuleNotFoundError as ex:
        if is_own_module(ex.name):
            raise
        raise click.ClickException(str(missing_server_extra_error("aion validate", ex))) from ex
    except service.PlatformCheckError as ex:
        raise click.ClickException(str(ex)) from ex

    click.echo(service.format_report(report, as_json=as_json))
    if not report.valid:
        raise click.exceptions.Exit(1)
