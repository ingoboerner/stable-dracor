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
```

## Library use

```python
from dracor_snap import DraCorSnap

snap = DraCorSnap(name="my-local")
snap.run()                                     # spin up the stack
snap.copy_corpus(source_corpusname="tat")      # copy TatDraCor from dracor.org
```

> The legacy name `StableDraCor` is still importable as an alias for one
> release — `from dracor_snap import StableDraCor` keeps existing notebooks
> working unchanged.

Frontend: <http://localhost:8088>

## CLI use

```sh
dracor-snap --help

dracor-snap profiles list                      # show shipped stack profiles
dracor-snap up                                  # spin up the latest profile
dracor-snap status                              # what's running
dracor-snap down                                # stop the stack
```

## Stack profiles

Upstream DraCor releases evolve over time (api 1.0 → 1.3, frontend 2.1 → 2.6, …).
`dracor-snap` ships **versioned stack profiles** — frozen combinations of
image versions known to work together. List them with
`dracor-snap profiles list`. Use a specific profile with `dracor-snap up
--profile api-1.3`, or bring your own with `--compose-file ./my.yml`.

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
