"""dracor-snap CLI.

Phase 1 scaffold: a handful of commands work end-to-end (`version`,
`profiles list`, `profiles show`); the rest stub out with a clear "not yet"
message so the full command surface is visible in `dracor-snap --help`.

The CLI is a thin layer over the :class:`dracor_snap.DraCorSnap` library;
the library remains usable directly from Python without going through Click.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import click

from dracor_snap import __version__
from dracor_snap.profiles import ProfileNotFoundError, ProfileRegistry


_PHASE3 = "not yet implemented — Phase 3"


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="%(levelname)s %(message)s")


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("-v", "--verbose", is_flag=True, help="Verbose logging (DEBUG level).")
@click.version_option(version=__version__, prog_name="dracor-snap")
@click.pass_context
def main(ctx: click.Context, verbose: bool) -> None:
    """Manage a local DraCor stack from published Docker images."""
    _setup_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["registry"] = ProfileRegistry()


# ---------------------------------------------------------------------
# Stack lifecycle
# ---------------------------------------------------------------------


@main.command()
@click.option(
    "--profile",
    "profile_name",
    default="latest",
    show_default=True,
    help="Name of the bundled stack profile to use.",
)
@click.option(
    "--compose-file",
    "compose_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to a user-supplied compose file. Overrides --profile.",
)
@click.pass_context
def up(ctx: click.Context, profile_name: str, compose_file: Path | None) -> None:
    """Spin up the DraCor stack."""
    # Late import — DraCorSnap instantiation probes Docker and the local API,
    # which would slow down `dracor-snap --help`.
    from dracor_snap import DraCorSnap

    if compose_file is None:
        registry: ProfileRegistry = ctx.obj["registry"]
        try:
            compose_file = registry.resolve_path(profile_name)
        except ProfileNotFoundError as e:
            raise click.ClickException(str(e))
        click.echo(f"using profile: {profile_name} ({compose_file})")
    else:
        click.echo(f"using compose file: {compose_file}")

    client = DraCorSnap()
    ok = client.run(compose_file=str(compose_file))
    if not ok:
        raise click.ClickException("stack did not come up cleanly")
    click.echo("stack is up. frontend: http://localhost:8088")


@main.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """Report what's running."""
    from dracor_snap import DraCorSnap

    client = DraCorSnap()
    containers = client.list_docker_containers(only_running=True)
    if not containers:
        click.echo("no containers running")
        return
    for c in containers:
        click.echo(f"  {c.get('Names', '?'):40} {c.get('Image', '?'):30} {c.get('State', '?')}")


@main.command()
@click.pass_context
def down(ctx: click.Context) -> None:
    """Stop the running DraCor stack."""
    from dracor_snap import DraCorSnap

    client = DraCorSnap()
    client.stop()
    click.echo("stack stopped")


# ---------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------


@main.group()
def profiles() -> None:
    """Inspect bundled stack profiles."""


@profiles.command("list")
@click.pass_context
def profiles_list(ctx: click.Context) -> None:
    """List available stack profiles."""
    registry: ProfileRegistry = ctx.obj["registry"]
    for name in registry.list():
        click.echo(name)


@profiles.command("show")
@click.argument("name")
@click.pass_context
def profiles_show(ctx: click.Context, name: str) -> None:
    """Print the YAML of a named profile."""
    registry: ProfileRegistry = ctx.obj["registry"]
    try:
        click.echo(registry.read_text(name).rstrip())
    except ProfileNotFoundError as e:
        raise click.ClickException(str(e))


# ---------------------------------------------------------------------
# Phase 3 stubs — visible in --help, raise a clear error if invoked
# ---------------------------------------------------------------------


def _phase3_stub(*_args, **_kwargs) -> None:
    raise click.UsageError(_PHASE3)


@main.command()
@click.argument("corpus")
@click.option("--from", "source_type", type=click.Choice(["repo", "api", "files"]), default="repo")
@click.option("--source", "source_url", default=None)
def load(corpus: str, source_type: str, source_url: str | None) -> None:
    """Load a corpus into the running stack. (Phase 3)"""
    _phase3_stub()


@main.command("list-corpora")
def list_corpora() -> None:
    """List corpora currently loaded. (Phase 3)"""
    _phase3_stub()


@main.command()
@click.argument("corpus")
def remove(corpus: str) -> None:
    """Remove a corpus from the running stack. (Phase 3)"""
    _phase3_stub()


@main.command()
@click.argument("image")
def inspect(image: str) -> None:
    """Read the manifest from a baked image. (Phase 3)"""
    _phase3_stub()


@main.command()
@click.argument("tag")
def bake(tag: str) -> None:
    """Bake the running stack into a published Docker image. (Phase 5)"""
    raise click.UsageError("not yet implemented — Phase 5")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
