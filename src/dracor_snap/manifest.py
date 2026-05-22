"""Manifest <-> Docker-label round-trip.

A *manifest* is a nested dict describing a DraCor system (version, system
metadata, services, corpora + sources). When a snapshot is baked into a
Docker image, the manifest is flattened into a set of `org.dracor.*` label
key/value pairs; reading the labels back reconstructs the manifest.

Two pure transformations live here:

- :func:`labels_to_manifest` — flat label dict -> manifest dict
- :func:`manifest_to_labels` — manifest dict -> flat label dict

Plus a small helper :func:`format_labels_for_docker_commit` that turns
the flat dict into the `LABEL key="value" ...` string accepted by
`docker commit -c`.

**Label namespace.** Phase 1–2 retain the legacy ``org.dracor.stable-dracor.*``
namespace for full read/write compatibility with images baked by the
previous codebase. The MODERNIZATION.md plan migrates writes to
``org.dracor.manifest.*`` in a later phase; reads will tolerate both.
"""

from __future__ import annotations

from typing import Any

LABEL_PREFIX = "org.dracor.stable-dracor"


def labels_to_manifest(labels: dict[str, str]) -> dict[str, Any]:
    """Convert flat ``org.dracor.stable-dracor.*`` labels back to a manifest dict.

    Pure function — no I/O, no dependencies on a DraCorSnap instance.
    """
    label_list = list(labels.keys())
    manifest: dict[str, Any] = {"system": {}, "services": {}, "corpora": {}}

    if f"{LABEL_PREFIX}.version" in labels:
        manifest["version"] = labels[f"{LABEL_PREFIX}.version"]

    # System
    system_prefix = f"{LABEL_PREFIX}.system."
    for system_label in (k for k in label_list if k.startswith(system_prefix)):
        manifest["system"][system_label[len(system_prefix):]] = labels[system_label]

    # Services
    if f"{LABEL_PREFIX}.services" in label_list:
        service_keys = labels[f"{LABEL_PREFIX}.services"].split(",")
        for service_key in service_keys:
            manifest["services"][service_key] = {}
            prefix = f"{LABEL_PREFIX}.services.{service_key}."
            for label_key in (k for k in label_list if k.startswith(prefix)):
                manifest["services"][service_key][label_key[len(prefix):]] = labels[label_key]

    # Corpora
    if f"{LABEL_PREFIX}.corpora" in label_list:
        corpus_keys = labels[f"{LABEL_PREFIX}.corpora"].split(",")
        for corpus_key in corpus_keys:
            corpus: dict[str, Any] = {}
            base = f"{LABEL_PREFIX}.corpora.{corpus_key}"
            if f"{base}.corpusname" in labels:
                corpus["corpusname"] = labels[f"{base}.corpusname"]
            if f"{base}.num-of-plays" in labels:
                corpus["num_of_plays"] = labels[f"{base}.num-of-plays"]

            if f"{base}.sources" in labels:
                corpus["sources"] = {}
                source_keys = labels[f"{base}.sources"].split(",")
                for source_key in source_keys:
                    source: dict[str, Any] = {}
                    source_prefix = f"{base}.sources.{source_key}."
                    source_labels = [k for k in label_list if k.startswith(source_prefix)]
                    for source_label in source_labels:
                        data_key = source_label[len(source_prefix):]
                        if "." in data_key:
                            # exclude.type / exclude.ids / include.type / include.ids
                            include_exclude_key, field_key = data_key.split(".", 1)
                            source.setdefault(include_exclude_key, {})
                            value = labels[source_label]
                            if field_key == "ids":
                                value = value.split(",")
                            source[include_exclude_key][field_key] = value
                        else:
                            source[data_key] = labels[source_label]
                    corpus["sources"][source_key] = source

            manifest["corpora"][corpus_key] = corpus

    return manifest


def manifest_to_labels(
    manifest: dict[str, Any],
    service: str = "api",
    this_image: str | None = None,
    base_image: str | None = None,
) -> dict[str, str]:
    """Flatten a manifest dict into ``org.dracor.stable-dracor.*`` label key/value pairs.

    Args:
        manifest: The manifest dict (as produced by ``DraCorSnap.get_manifest``).
        service: The service the bake targets (default ``"api"``). Used for
            recording `base-image` + `image` of the baked service.
        this_image: Tag of the new image being committed.
        base_image: Tag of the canonical upstream image the new one is based on.
    """
    label_data: dict[str, str] = {}

    label_data[f"{LABEL_PREFIX}.version"] = manifest["version"]
    label_data[f"{LABEL_PREFIX}.system.id"] = manifest["system"]["id"]

    for key in ("name", "description", "timestamp"):
        if key in manifest["system"]:
            label_data[f"{LABEL_PREFIX}.system.{key}"] = manifest["system"][key]

    corpusnames = list(manifest["corpora"].keys())
    if corpusnames:
        label_data[f"{LABEL_PREFIX}.corpora"] = ",".join(corpusnames)

    for corpus_key in corpusnames:
        corpus = manifest["corpora"][corpus_key]
        base = f"{LABEL_PREFIX}.corpora.{corpus_key}"
        if "corpusname" in corpus:
            label_data[f"{base}.corpusname"] = corpus["corpusname"]
        if "timestamp" in corpus:
            label_data[f"{base}.timestamp"] = corpus["timestamp"]
        if "num_of_plays" in corpus:
            label_data[f"{base}.num-of-plays"] = str(corpus["num_of_plays"])

        if "sources" in corpus:
            label_data[f"{base}.sources"] = ",".join(list(corpus["sources"].keys()))
            for source_key, source in corpus["sources"].items():
                source_base = f"{base}.sources.{source_key}"
                for field in ("corpusname", "type", "url", "timestamp", "commit"):
                    if field in source:
                        label_data[f"{source_base}.{field}"] = source[field]

                for filter_key in ("exclude", "include"):
                    if filter_key in source:
                        flt = source[filter_key]
                        if "type" in flt:
                            label_data[f"{source_base}.{filter_key}.type"] = flt["type"]
                        if "ids" in flt:
                            label_data[f"{source_base}.{filter_key}.ids"] = ",".join(flt["ids"])

                if "num_of_plays" in source:
                    label_data[f"{source_base}.num-of-plays"] = source["num_of_plays"]

    # Services
    service_names: list[str] = []
    for service_key, service_data in manifest["services"].items():
        if service_key == service:
            service_names.append(service)
            if base_image is not None:
                label_data[f"{LABEL_PREFIX}.services.{service_key}.base-image"] = base_image
            if this_image is not None:
                label_data[f"{LABEL_PREFIX}.services.{service_key}.image"] = this_image
        else:
            if service_data is not None:
                service_names.append(service_key)
                if "image" in service_data:
                    label_data[f"{LABEL_PREFIX}.services.{service_key}.image"] = service_data["image"]

    if service == "api" and isinstance(manifest["services"].get("api"), dict):
        api = manifest["services"]["api"]
        if "existdb" in api:
            label_data[f"{LABEL_PREFIX}.services.api.existdb"] = api["existdb"]
        if "version" in api:
            label_data[f"{LABEL_PREFIX}.services.api.version"] = api["version"]

    if service_names:
        label_data[f"{LABEL_PREFIX}.services"] = ",".join(service_names)

    return label_data


def format_labels_for_docker_commit(label_data: dict[str, str]) -> str:
    """Build the ``LABEL key1="v1" key2="v2"`` string accepted by ``docker commit -c``."""
    return "LABEL " + " ".join(f'{k}="{v}"' for k, v in label_data.items())
