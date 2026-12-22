"""Validate assignments against the recorded scientific history, independent of labels."""

from __future__ import annotations

import re
from pathlib import Path

from .exceptions import JWSTReduxError
from .workspace_paths import check_path, native_sequence, read_json


def manifest_data(path: Path) -> dict:
    data = read_json(path)
    runs = data.get("runs")
    if (
        data.get("schema_version") != 1
        or "scientific_target" not in data
        or not isinstance(runs, list)
        or not all(isinstance(e, dict) for e in runs)
    ):
        raise JWSTReduxError(f"Unsupported workspace manifest: {path}")
    return data


def native_visit(path: Path) -> str | None:
    """Extract only the visit prefix from known legacy and readable layouts."""
    legacy = re.fullmatch(
        r"nirspec-nrs_fixedslit-(\d{5})-(\d{3})-(\d{3})-[a-f0-9]{16}", path.parent.name
    )
    if legacy:
        return "".join(legacy.groups())
    match = re.search(
        r"/go(\d{1,5})/obs(\d{3})(?:-[^/]+)?/visit(\d{3})/", path.as_posix(), re.IGNORECASE
    )
    if match:
        return match[1].zfill(5) + match[2] + match[3]
    return None


def relevant(path: Path, exposures: set[str]) -> bool:
    """Skip unrelated canonical manifests before opening cloud files."""
    name = path.parent.name
    visit = native_visit(path)
    if visit:
        return any(i.startswith("jw" + visit) for i in exposures)
    if name.startswith("go-") and "-exposure-" in name:
        return any(i in name for i in exposures)
    return True


def claims(runs: list[dict], exposures: set[str], detector: str | None) -> bool:
    """A single overlapping member warrants checking the entire workspace."""
    return any(
        exposures.intersection(e.get("exposure_identifiers", []))
        or e.get("exposure_identifier") in exposures
        and (
            not detector
            or e.get("selection", {}).get("detector", e.get("detector")) in (None, detector)
        )
        for e in runs
    )


def validate_history(data: dict, identity: dict, source: Path, group_id: str | None = None) -> None:
    """Forbid mixed workspaces, shrinking groups and stale absolute science paths."""
    compatibility = identity["compatibility"]
    identifiers = set(identity["exposures"])
    products = set(identity["products"])
    detector = identity["detector"]
    group = identity["scope"] == "association-group"
    if (
        not products
        or len(products) != len(identity["products"])
        or len(identifiers) != len(identity["exposures"])
    ):
        raise JWSTReduxError(f"Missing or duplicate workspace membership in {source}")
    if not group and len(identifiers) != 1:
        raise JWSTReduxError("Expected one exposure per detector branch")
    for identifier in identifiers:
        native_sequence(identifier)
    covered = set()
    for name in products:
        match = re.fullmatch(r"(jw\w+_\w+_\d{5})(?:-seg\d{3})?_(nis|nrs[12])_uncal\.fits", name)
        if not match or match[1] not in identifiers or (detector and match[2].upper() != detector):
            raise JWSTReduxError(f"Product conflicts with exposure or detector: {name}")
        covered.add(match[1])
        if (match[2] == "nis") != (compatibility["instrument"] == "NIRISS"):
            raise JWSTReduxError(f"Instrument conflicts with archive filename: {name}")

    if covered != identifiers:
        raise JWSTReduxError("Workspace products do not cover all exposures")
    group_ids = set()
    for entry in data["runs"]:
        if entry.get("operation") not in {"group", "download", "stage1", "stage2", "stage3"}:
            continue
        if entry.get("group_id"):
            group_ids.add(entry["group_id"])
        members = set(entry.get("exposure_identifiers", []))
        if entry.get("exposure_identifier"):
            members.add(entry["exposure_identifier"])
        names = {row["filename"] for row in entry.get("archive_inputs", [])}
        if entry.get("archive_filename"):
            names.add(entry["archive_filename"])
        if (
            entry.get("archive_filename")
            and entry.get("exposure_identifier")
            and not entry["archive_filename"].startswith(entry["exposure_identifier"])
        ):
            raise JWSTReduxError(f"Archive product belongs to another exposure in {source}")
        if not members <= identifiers or not names <= products:
            raise JWSTReduxError(f"Conflicting or incomplete archive membership in {source}")
        if entry.get("operation") == "group" and (not group or not members or not names):
            raise JWSTReduxError(f"Missing group identity in {source}")
        if (
            entry.get("compatibility")
            and {k: v for k, v in entry["compatibility"].items() if k != "target_name"}
            != compatibility
        ):
            raise JWSTReduxError(f"Incompatible group history in {source}")
        dataset = entry.get("scientific_dataset", {})
        for key, part in (
            ("program_id", slice(2, 7)),
            ("observation_id", slice(7, 10)),
            ("visit_number", slice(10, 13)),
        ):
            for record in (dataset, entry.get("selection", {}), compatibility):
                if key in record and any(i[part] != record[key] for i in identifiers):
                    raise JWSTReduxError(f"Conflicting {key} in {source}")
        for key in ("instrument", "exposure_type", "grating", "filter", "fixed_slit", "subarray"):
            if key in compatibility and key in entry and entry[key] != compatibility[key]:
                raise JWSTReduxError(f"Conflicting {key} in {source}")
        if not group:
            selection = entry.get("selection", {})
            if selection.get("exposure_id", next(iter(identifiers))) not in identifiers or any(
                record.get("detector") not in (None, detector) for record in (entry, selection)
            ):
                raise JWSTReduxError(f"Conflicting selection or detector in {source}")
        for value in (
            entry.get("input_path"),
            entry.get("association", {}).get("path"),
            *(r["path"] for r in entry.get("outputs", [])),
        ):
            if value and (not Path(value).is_relative_to(source) or ".." in Path(value).parts):
                raise JWSTReduxError(f"Recorded science path is outside this workspace: {value}")
    if len(group_ids) > 1 or (
        group_ids and (not group or (group_id and group_id not in group_ids))
    ):
        raise JWSTReduxError(f"Conflicting group IDs in {source}")


def check_location(root: Path, directory: Path) -> None:
    check_path(root, directory)
    for name in ("manifest.json", "workspace.json", "raw", "stage1", "stage2", "stage3", "logs"):
        check_path(directory, directory / name)
