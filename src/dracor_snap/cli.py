"""dracor-snap CLI.

A thin Click layer over the :class:`dracor_snap.DraCorSnap` library. The
library stays usable directly from Python; the CLI just wires commands to
library methods.

Commands mirror the library's usage shape (see the notebooks): stack
lifecycle (`up`/`down`/`status`), corpus loading (`load` / `load-from-api`
/ `-repo` / `-dir`), corpus management (`list-corpora`/`remove`), profiles,
image inspection (`inspect`), and the snapshot round-trip (`bake` -> a
self-describing image, `restore` -> rebuild from a manifest).

The global `--name` / `--port-offset` options (given *before* the
subcommand) let several stacks run side by side.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import click

from dracor_snap import __version__
from dracor_snap.profiles import ProfileNotFoundError, ProfileRegistry


#: The two masks of drama — comedy (left, smiling) and tragedy (right) —
#: for DraCor: *Dra*ma *Cor*pora.
_BANNER = r"""
   .-~~~~~-.   .-~~~~~-.
   / .   . \   / .   . \     d r a c o r - s n a p
   |   o   |   |   o   |     ------------------------------
   \ \___/ /   \ /^^^\ /     local DraCor, made reproducible
   '-.....-'   '-.....-'
"""


def banner() -> str:
    """Return the dracor-snap ASCII banner (comedy + tragedy masks)."""
    return _BANNER


def _setup_logging(verbosity: int) -> None:
    """Map -v count to a log level. Default is quiet (WARNING); the CLI's
    own click.echo output carries the actionable information."""
    level = {0: logging.WARNING, 1: logging.INFO}.get(verbosity, logging.DEBUG)
    logging.basicConfig(level=level, format="%(levelname)s %(message)s")


def _client(ctx: click.Context):
    """Build a DraCorSnap honouring the global --name / --port-offset / --api-url.

    Threading these through one helper is what lets every command target the
    same side-by-side stack consistently.
    """
    from dracor_snap import DraCorSnap

    return DraCorSnap(
        name=ctx.obj.get("name"),
        port_offset=ctx.obj.get("port_offset", 0),
        api_base_url=ctx.obj.get("api_url"),
    )


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("-v", "--verbose", count=True, help="-v: info logging,  -vv: debug logging.")
@click.option("--name", default=None,
              help="Stack name = docker compose project. Set it to run stacks side by side.")
@click.option("--port-offset", "port_offset", type=int, default=0, metavar="N",
              help="Shift every host port by N, so a stack runs alongside the default one.")
@click.option("--api-url", "api_url", default=None,
              help="Target a DraCor API at this base URL directly (overrides --port-offset).")
@click.version_option(version=__version__, prog_name="dracor-snap")
@click.pass_context
def main(ctx: click.Context, verbose: int, name: str | None,
         port_offset: int, api_url: str | None) -> None:
    """Manage a local DraCor stack from published Docker images.

    To run a second stack alongside the default one, give it a name and a
    port offset *before* the subcommand, e.g.:

        dracor-snap --name stack2 --port-offset 100 up
        dracor-snap --name stack2 --port-offset 100 load ger
    """
    _setup_logging(verbose)
    ctx.ensure_object(dict)
    ctx.obj["registry"] = ProfileRegistry()
    ctx.obj["name"] = name
    ctx.obj["port_offset"] = port_offset
    ctx.obj["api_url"] = api_url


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
    if compose_file is None:
        registry: ProfileRegistry = ctx.obj["registry"]
        try:
            compose_file = registry.resolve_path(profile_name)
        except ProfileNotFoundError as e:
            raise click.ClickException(str(e))
        click.echo(f"using profile: {profile_name} ({compose_file})")
    else:
        click.echo(f"using compose file: {compose_file}")

    offset = ctx.obj.get("port_offset", 0)
    if offset:
        click.echo(f"port offset: {offset} (frontend {8088 + offset}, api {8080 + offset})")

    client = _client(ctx)
    ok = client.run(compose_file=str(compose_file))
    if not ok:
        raise click.ClickException(
            "stack started but the API did not become reachable in time — "
            "check `docker ps`, then `dracor-snap status`"
        )
    click.echo(banner())
    click.secho("  stack is up", fg="green")
    click.echo(f"    frontend   {client.frontend_url}")
    click.echo(f"    API        {client.api_base_url}")
    click.echo("")
    click.echo("  next:  dracor-snap load ger  |  dracor-snap status  |  dracor-snap down")


@main.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """Report the stack's URLs and which services are running."""
    client = _client(ctx)
    click.echo(f"  frontend   {client.frontend_url}")
    click.echo(f"  API        {client.api_base_url}")
    click.echo("")
    services = client.services
    detected = {name: svc for name, svc in services.items() if svc}
    if not detected:
        click.echo("  no DraCor services detected — is the stack up? (`dracor-snap up`)")
        return
    for name, svc in detected.items():
        click.echo(f"  {name:12} {svc.get('image', '?'):28} {svc.get('container', '?')}")


@main.command()
@click.option("--volumes", is_flag=True,
              help="Also remove the stack's data volumes (full reset, `docker compose down -v`).")
@click.pass_context
def down(ctx: click.Context, volumes: bool) -> None:
    """Stop the running DraCor stack.

    With --volumes, removes the containers and their data volumes (a full
    reset). Without it, just stops the containers so they can be restarted.
    """
    client = _client(ctx)
    if client.down(volumes=volumes):
        click.echo("stack stopped and data volumes removed" if volumes else "stack stopped")
    else:
        click.echo("could not tear the stack down" if volumes
                   else "no running DraCor stack found")


# ---------------------------------------------------------------------
# Corpus management
# ---------------------------------------------------------------------


@main.command("list-corpora")
@click.pass_context
def list_corpora(ctx: click.Context) -> None:
    """List corpora loaded in the running stack."""
    client = _client(ctx)
    corpora = client.list_corpora()
    if not corpora:
        click.echo("no corpora loaded")
        return
    for c in corpora:
        name = c.get("name", "?")
        title = c.get("title", "")
        plays = c.get("metrics", {}).get("plays") if isinstance(c.get("metrics"), dict) else None
        suffix = f"  ({plays} plays)" if plays is not None else ""
        click.echo(f"  {name:16} {title}{suffix}")


@main.command()
@click.argument("corpus")
@click.pass_context
def remove(ctx: click.Context, corpus: str) -> None:
    """Remove a corpus from the running stack."""
    client = _client(ctx)
    if client.remove_corpus(corpusname=corpus):
        click.echo(f"removed corpus: {corpus}")
    else:
        raise click.ClickException(f"could not remove corpus {corpus!r} (does it exist?)")


# ---------------------------------------------------------------------
# Corpus loading — four flat commands.
#
# `load` is the default (the DraCor-native register+trigger). The three
# `load-from-*` commands are deliberately separate: each is a different
# *mechanism*, and load-from-repo in particular offers commit-pinning and
# play filtering that the native loader structurally cannot.
# ---------------------------------------------------------------------


@main.command()
@click.argument("corpus")
@click.option("--branch", default="main", show_default=True, help="Branch to read corpus.xml from.")
@click.pass_context
def load(ctx: click.Context, corpus: str, branch: str) -> None:
    """Load a known DraCor corpus the native way.

    Resolves CORPUS via the DraCor registry, registers its corpus.xml and
    triggers the API's own loader. Whole corpus, current HEAD. For commit
    pinning or play filtering, use `load-from-repo`.
    """
    client = _client(ctx)
    try:
        ok = client.load_corpus(corpus, branch=branch)
    except ValueError as e:
        raise click.ClickException(str(e))
    if not ok:
        raise click.ClickException(f"native load of {corpus!r} was not accepted by the API")
    click.echo(f"triggered native load of corpus: {corpus}")


_AS_HELP = "Create a NEW corpus with this name."
_INTO_HELP = "Append as another source of an EXISTING corpus (mix-and-match)."


def _check_as_into(as_name, into, *, require_one: bool = False) -> None:
    """Validate the --as / --into pair shared by the load-from-* commands."""
    if as_name and into:
        raise click.UsageError("--as and --into are mutually exclusive")
    if require_one and not as_name and not into:
        raise click.UsageError("one of --as or --into is required")


@main.command("load-from-repo")
@click.argument("repo")
@click.option("--owner", default="dracor-org", show_default=True, help="GitHub repository owner.")
@click.option("--as", "as_name", default=None, help=_AS_HELP + " Default: name from corpus.xml.")
@click.option("--into", default=None, help=_INTO_HELP)
@click.option("--commit", default=None, help="Pin to a commit SHA (default: latest).")
@click.option("--branch", default="main", show_default=True, help="Branch label for provenance.")
@click.option("--exclude", multiple=True, help="Play slug to skip (repeatable).")
@click.option("--include", multiple=True, help="Play slug to keep — only these (repeatable).")
@click.pass_context
def load_from_repo(ctx: click.Context, repo: str, owner: str, as_name: str | None,
                   into: str | None, commit: str | None, branch: str,
                   exclude: tuple, include: tuple) -> None:
    """Load a corpus by walking a GitHub repo client-side.

    Unlike `load`, this fetches and pushes the TEI files itself — which is
    what makes --commit pinning and --exclude/--include filtering possible.
    Use --into to add this repo as another source of an existing corpus.
    """
    if exclude and include:
        raise click.UsageError("--exclude and --include are mutually exclusive")
    _check_as_into(as_name, into)
    from dracor_snap.corpus import CorpusRegistrationError

    client = _client(ctx)
    try:
        ok = client.load_corpus_from_repo(
            repo=repo,
            owner=owner,
            as_name=as_name,
            into=into,
            commit=commit,
            branch=branch,
            exclude=list(exclude) or None,
            include=list(include) or None,
        )
    except CorpusRegistrationError as e:
        raise click.ClickException(str(e))
    if not ok:
        raise click.ClickException(f"load-from-repo {repo!r} completed with errors")
    click.echo(f"loaded corpus from repo {owner}/{repo}" + (f" into {into}" if into else ""))


@main.command("load-from-api")
@click.argument("corpus")
@click.option("--source", "source_url", default=None, help="Source DraCor API URL. Defaults to dracor.org.")
@click.option("--as", "as_name", default=None, help=_AS_HELP + " Default: the source corpus name.")
@click.option("--into", default=None, help=_INTO_HELP)
@click.option("--exclude", multiple=True, help="Play slug to skip (repeatable).")
@click.option("--include", multiple=True, help="Play slug to keep — only these (repeatable).")
@click.pass_context
def load_from_api(ctx: click.Context, corpus: str, source_url: str | None,
                  as_name: str | None, into: str | None,
                  exclude: tuple, include: tuple) -> None:
    """Copy a corpus from a running DraCor API (e.g. dracor.org).

    Use --into to add this API slice as another source of an existing corpus.
    """
    if exclude and include:
        raise click.UsageError("--exclude and --include are mutually exclusive")
    _check_as_into(as_name, into)
    from dracor_snap.corpus import CorpusRegistrationError

    client = _client(ctx)
    try:
        ok = client.load_corpus_from_api(
            source_corpus=corpus,
            source_api_url=source_url,
            as_name=as_name,
            into=into,
            exclude=list(exclude) or None,
            include=list(include) or None,
        )
    except CorpusRegistrationError as e:
        raise click.ClickException(str(e))
    if not ok:
        raise click.ClickException(f"load-from-api {corpus!r} completed with errors")
    click.echo(f"loaded corpus from API: {into or as_name or corpus}")


@main.command("load-from-dir")
@click.argument("path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--as", "as_name", default=None, help=_AS_HELP)
@click.option("--into", default=None, help=_INTO_HELP)
@click.pass_context
def load_from_dir(ctx: click.Context, path: Path, as_name: str | None, into: str | None) -> None:
    """Load plays from a local directory of TEI files.

    Use --into to add the directory as another source of an existing corpus.
    """
    _check_as_into(as_name, into, require_one=True)
    from dracor_snap.corpus import CorpusRegistrationError

    client = _client(ctx)
    try:
        ok = client.load_corpus_from_files(directory=str(path), as_name=as_name, into=into)
    except CorpusRegistrationError as e:
        raise click.ClickException(str(e))
    if not ok:
        raise click.ClickException(f"load-from-dir {path} completed with errors")
    click.echo(f"loaded plays from {path} -> corpus {into or as_name}")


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
# Image inspection
# ---------------------------------------------------------------------


@main.command()
@click.argument("image")
def inspect(image: str) -> None:
    """Read the DraCor manifest from a baked image's labels.

    Pure metadata read — no running stack required.
    """
    from dracor_snap.images import get_labels_from_docker_image
    from dracor_snap.manifest import manifest_from_labels

    labels = get_labels_from_docker_image(image)
    if not labels:
        raise click.ClickException(f"no labels found on image {image!r} (does it exist locally?)")
    manifest = manifest_from_labels(labels)
    click.echo(json.dumps(manifest, indent=2))


# ---------------------------------------------------------------------
# Bake
# ---------------------------------------------------------------------


@main.command()
@click.argument("tag")
@click.option("--profile", "profile_name", default="latest", show_default=True,
              help="Stack profile for the image's bundled runtime compose.")
@click.option("--platform", "platforms", multiple=True,
              default=["linux/amd64", "linux/arm64"], show_default=True,
              help="Target platform(s) for a --push build (repeatable).")
@click.option("--push/--no-push", default=False, show_default=True,
              help="Push a multi-arch image, or build a local single-arch one.")
@click.option("--no-sanitize", is_flag=True,
              help="Skip the pre-bake sanitisation pass (not recommended).")
@click.pass_context
def bake(ctx: click.Context, tag: str, profile_name: str, platforms: tuple,
         push: bool, no_sanitize: bool) -> None:
    """Bake the running stack into a self-describing, reproducible image.

    Sanitises the eXist data dir, captures per-corpus provenance, and builds
    the image with `docker buildx` — the provenance manifest is embedded in
    the image's Docker labels.
    """
    from dracor_snap.bake import BakeError

    client = _client(ctx)
    try:
        result = client.bake(
            tag,
            profile_name=profile_name,
            platforms=platforms,
            push=push,
            sanitize=not no_sanitize,
        )
    except BakeError as e:
        raise click.ClickException(str(e))

    click.echo(banner())
    verb = "baked + pushed" if result["pushed"] else "baked (local)"
    click.secho(f"  {verb}: {tag}", fg="green")
    click.echo(f"    corpora    {', '.join(result['corpora']) or '(none)'}")
    click.echo(f"    platforms  {', '.join(result['platforms'])}")
    click.echo(f"    manifest   {result['manifest_bytes']} bytes")
    click.echo("")
    click.echo(f"  inspect it:  dracor-snap inspect {tag}")


# ---------------------------------------------------------------------
# Restore — the inverse of bake
# ---------------------------------------------------------------------


@main.command()
@click.argument("source")
@click.option("--profile", "profile_name", default=None,
              help="Stack profile for the fresh stack. Default: auto-select from the manifest.")
@click.option("--compose-file", "compose_file",
              type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
              help="Compose file to use instead of a bundled profile.")
@click.option("--no-verify", is_flag=True,
              help="Skip the post-restore verification pass.")
@click.pass_context
def restore(ctx: click.Context, source: str, profile_name: str | None,
            compose_file: Path | None, no_verify: bool) -> None:
    """Rebuild a DraCor system from a manifest — the inverse of `bake`.

    SOURCE is a baked image tag OR a path to a manifest .json file. The stack
    is rebuilt from fresh upstream images and every recorded corpus load is
    replayed. Works from a shared manifest file alone — no image needed.

    Honours the global --name / --port-offset, so a system can be restored
    alongside an already-running stack.
    """
    from dracor_snap.restore import RestoreError, system_from_manifest

    try:
        result = system_from_manifest(
            source,
            profile_name=profile_name,
            compose_file=str(compose_file) if compose_file else None,
            verify=not no_verify,
            name=ctx.obj.get("name"),
            port_offset=ctx.obj.get("port_offset", 0),
        )
    except RestoreError as e:
        raise click.ClickException(str(e))

    replay = result["replay"]
    ok_sources = [s for s in replay["sources"] if s.get("ok")]
    failed = [s for s in replay["sources"] if not s.get("ok")]
    snap = result["snap"]

    click.echo(banner())
    if replay["ok"]:
        click.secho("  system restored", fg="green")
    else:
        click.secho("  system restored with errors", fg="yellow")
    click.echo(f"    frontend   {snap.frontend_url}")
    click.echo(f"    API        {snap.api_base_url}")
    click.echo(f"    sources    {len(ok_sources)} replayed"
               + (f", {len(failed)} failed" if failed else ""))
    for s in failed:
        click.secho(
            f"      ! {s['corpus']}/{s['source']}: {s.get('error', 'load errors')}",
            fg="red",
        )

    verification = result.get("verification")
    if verification:
        if verification.get("error"):
            click.secho(f"    verify     skipped — {verification['error']}", fg="yellow")
        else:
            click.echo(f"    verify     {'ok' if verification['ok'] else 'drift detected'}")
            for name in verification.get("missing", []):
                click.secho(f"      ! corpus {name} missing", fg="red")
            for cname, pc in verification.get("play_counts", {}).items():
                if not pc["match"]:
                    click.secho(
                        f"      ! {cname}: {pc['actual']} plays, "
                        f"manifest says {pc['expected']}",
                        fg="yellow",
                    )
            for cc in verification.get("commit_checks", []):
                if not cc["match"]:
                    click.secho(
                        f"      ~ {cc['corpus']}: commit {cc['actual']} "
                        f"!= manifest {cc['expected']}",
                        fg="yellow",
                    )
    click.echo("")
    click.echo("  next:  dracor-snap list-corpora  |  dracor-snap status")


# ---------------------------------------------------------------------
# Diagnostics & discovery
# ---------------------------------------------------------------------


@main.command()
def doctor() -> None:
    """Diagnose the host's Docker environment.

    Checks the Docker toolchain (CLI, daemon, compose, buildx) and the OS,
    reporting what to fix. Exits non-zero if a critical check fails.
    """
    from dracor_snap.doctor import diagnose

    report = diagnose()
    for c in report["checks"]:
        if c["ok"]:
            mark = click.style(" ok  ", fg="green")
        elif c["severity"] == "advisory":
            mark = click.style("warn ", fg="yellow")
        else:
            mark = click.style("FAIL ", fg="red")
        click.echo(f"  {mark} {c['name']:18} {c['detail']}")
        if not c["ok"] and c["hint"]:
            click.echo(f"          -> {c['hint']}")
    click.echo("")
    fg = "green" if report["ok"] else "red"
    click.secho(f"  {report['summary']}", fg=fg)
    if not report["ok"]:
        raise click.exceptions.Exit(1)


@main.command()
@click.option("--status", default=None,
              help="Filter by registry status (e.g. published / draft / proposed).")
def registry(status: str | None) -> None:
    """List corpora in the public DraCor corpus registry.

    The catalogue of which corpora exist — independent of any running stack.
    Each row shows the registry name (use it with `load`) and the GitHub repo
    name (use it with `load-from-repo`); the two often differ.
    """
    from dracor_snap.registry import CorpusRegistry

    reg = CorpusRegistry()
    try:
        reg.fetch()
    except Exception as e:  # noqa: BLE001
        raise click.ClickException(f"could not fetch the DraCor registry: {e}")

    entries = reg.by_status(status) if status else list(reg)
    if not entries:
        suffix = f" with status {status!r}" if status else ""
        click.echo(f"no corpora{suffix}")
        return
    click.echo(f"  {'name':14} {'repo':24} {'status':11} title")
    for e in entries:
        try:
            repo = e.repo_name
        except ValueError:
            repo = "?"
        click.echo(f"  {e.name:14} {repo:24} {e.status:11} {e.title}")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
