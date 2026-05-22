# dracor-snap

Manage a local [DraCor](https://dracor.org) stack from published Docker images.
Library + CLI.

> **Status:** alpha. Phase 1 of an in-progress modernisation
> (branch `modernize-2026-05`). The previous package name `stabledracor` has
> been retired — use `dracor_snap` from now on.

## Install

Requires Python ≥ 3.11 and Docker Desktop or equivalent.

```sh
pip install -e .                # from a clone, until released on PyPI
pip install -e ".[dev]"         # with test dependencies
pip install -e ".[mcp]"         # with the dracor-ops MCP server
```

## Library use

```python
from dracor_snap import DraCorSnap
from dracor_snap.profiles import ProfileRegistry

snap = DraCorSnap(name="my-local")
snap.run(compose_file=str(ProfileRegistry().resolve_path("latest")))  # spin up the stack
snap.load_corpus("tat")                        # load TatDraCor (DraCor-native)
```

The client-side loaders give you commit-pinning, play filtering and
multi-source corpora:

```python
snap.load_corpus_from_repo("gerdracor", commit="a1b2c3", as_name="ger")
snap.load_corpus_from_api("rus", as_name="rus")
snap.bake("me/my-dracor:v1")                   # snapshot into a reproducible image
snap.restore_from_manifest("me/my-dracor:v1")  # rebuild a system from a manifest
```

> The legacy name `StableDraCor` is still importable as an alias for one
> release — `from dracor_snap import StableDraCor` keeps existing notebooks
> working unchanged.

Frontend: <http://localhost:8088>

## CLI use

```sh
dracor-snap --help

# is the host ready? (Docker CLI / daemon / compose / buildx)
dracor-snap doctor

# which DraCor corpora exist? (the public registry — name vs GitHub repo)
dracor-snap registry

# stack lifecycle
dracor-snap profiles list                       # show shipped stack profiles
dracor-snap up                                  # spin up the latest profile
dracor-snap up --profile api-1.0                # spin up a specific profile
dracor-snap status                              # what's running
dracor-snap down                                # stop the stack

# load a corpus — `load` is the default (DraCor-native: register + trigger)
dracor-snap load ger                            # load GerDraCor the native way

# load-from-* — separate commands, each a different mechanism, with
# commit-pinning and play filtering the native loader can't do:
dracor-snap load-from-repo gerdracor --commit a1b2c3   # client-side: pin a commit
dracor-snap load-from-repo gerdracor --include faust --include emilia-galotti --as mine
dracor-snap load-from-api tat --as tat-copy            # copy from a live DraCor API
dracor-snap load-from-dir ./my-plays --as files        # load local TEI files

# mix-and-match: assemble one corpus from several sources. `--as` creates,
# `--into` appends — every source is tracked separately in the manifest.
dracor-snap load-from-repo gerdracor --commit a1b2c3 --include faust --as mixed
dracor-snap load-from-repo gershdracor --into mixed
dracor-snap load-from-dir ./extra-plays --into mixed

# manage corpora
dracor-snap list-corpora                        # corpora in the running stack
dracor-snap remove tat                          # drop a corpus

# inspect a baked image (no running stack needed)
dracor-snap inspect ingoboerner/szemes-dracor-api:v2
```

## Stack profiles

Upstream DraCor releases evolve over time (api 1.0 → 1.3, frontend 2.1 → 2.6, …).
`dracor-snap` ships **versioned stack profiles** — frozen combinations of
image versions known to work together. List them with
`dracor-snap profiles list`. Use a specific profile with `dracor-snap up
--profile api-1.3`, or bring your own with `--compose-file ./my.yml`.

## MCP server — `dracor-ops`

`dracor-snap` ships an optional [MCP](https://modelcontextprotocol.io) server,
`dracor-ops`, so an LLM agent can operate local DraCor stacks. It is a thin
wrapper over the `DraCorSnap` library — symmetric with the CLI — and owns only
what the DraCor HTTP API itself cannot do: Docker lifecycle, the client-side
corpus loaders, and the bake ↔ restore round-trip. (Corpus/play *reads* belong
to a DraCor API MCP pointed at the stack, or to `dracor-kg`.)

Install the extra and register the `dracor-snap-mcp` console entry point with
your MCP host:

```sh
pip install -e ".[mcp]"
```

```json
{
  "mcpServers": {
    "dracor-ops": {
      "command": "/path/to/.venv/bin/dracor-snap-mcp",
      "args": []
    }
  }
}
```

Eleven tools: `start_stack`, `stop_stack`, `stack_status`, `load_corpus`
(method `native`/`repo`/`api`/`dir`), `bake` + `bake_status` (bake runs as a
background job — poll it), `restore`, `inspect_image`, `get_manifest`,
`diagnose` (Docker-environment health check) and `list_dracor_corpora` (the
public corpus registry). `start_stack` returns a stack handle
`{name, port_offset, api_url}`; later tools accept it, or fall back to the
most-recently started stack.

## Development

```sh
pip install -e ".[dev]"
pytest
```

Tests live in `tests/`. Integration tests (against a real running stack)
are marked `@pytest.mark.integration` and skipped by default; run with
`pytest -m integration`.

## See also

- [Detecting Small Worlds in a Corpus of Thousands of Theater Plays](https://github.com/dracor-org/small-world-paper/tree/publication-version) — a paper that uses the manifest/baking workflow.
- [On Programmable Corpora](https://doi.org/10.5281/zenodo.7664964) — background on the DraCor system.

## Acknowledgment

Development of this package was supported by the [Computational Literary
Studies Infrastructure](https://clsinfra.io) (CLS INFRA) project, funded
under Horizon 2020 grant agreement No 101004984.
