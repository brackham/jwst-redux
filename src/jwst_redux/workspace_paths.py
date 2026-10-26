"""Readable locations, separate from immutable exposure/reduction identities.

This module never creates a directory while resolving a plan. Local descriptors
are the authority for assigned names; archive target labels are only suggestions.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from numpy.ma import is_masked

from .exceptions import JWSTReduxError
from .models import Exposure, ReductionGroup

MODES = {
    "NIS_SOSS": "niriss-soss",
    "NRS_BRIGHTOBJ": "nirspec-bots",
    "NRS_FIXEDSLIT": "nirspec-fixedslit",
}
DESCRIPTOR = "workspace.json"


def target_text(value: Any) -> str | None:
    """Accept actual names, never masked values, placeholders or numeric fill values."""
    if is_masked(value) or not isinstance(value, str):
        return None
    value = value.strip()
    if value.casefold() in {"", "--", "none", "null", "nan", "n/a", "unknown", "undefined"}:
        return None
    if not any(c.isalpha() for c in value):
        return None
    return value


def slug(value: str) -> str:
    text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:64].rstrip("-")


def target_label(exposures: tuple[Exposure, ...]) -> str | None:
    """Prefer consistent proposer names; conflicting labels yield an unlabeled observation."""
    for field in ("targprop", "targname", "target_name"):
        values = {
            name
            for exposure in exposures
            if (
                name := target_text(
                    exposure.target_name if field == "target_name" else exposure.metadata.get(field)
                )
            )
        }
        if len(values) > 1:
            return None
        if values:
            return slug(next(iter(values))) or None
    return None


def native_sequence(exposure_id: str) -> str:
    match = re.fullmatch(r"jw\d{11}_(\d{2}\d[a-zA-Z0-9]{2})_\d{5}", exposure_id)
    if not match:
        raise JWSTReduxError(f"Invalid native JWST exposure identifier: {exposure_id!r}")
    return match[1].lower()


def identity_for(
    group: ReductionGroup, exposure: Exposure | None = None, detector: str | None = None
) -> dict:
    members = (exposure,) if exposure else group.exposures
    compatibility = {k: v for k, v in group.compatibility if k != "target_name"}
    return {
        "scope": "exposure" if exposure else "association-group",
        "compatibility": compatibility,
        "exposures": sorted(e.exposure_id for e in members),
        "detector": detector,
        "products": sorted(
            p.filename for p in group.products if p.exposure_id in {e.exposure_id for e in members}
        ),
    }


def identity_key(identity: dict) -> str:
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def relative_path(
    group: ReductionGroup, exposure: Exposure | None = None, detector: str | None = None
) -> Path:
    members = (exposure,) if exposure else group.exposures
    first = members[0]
    ids = []
    for field, width in (("program_id", 5), ("observation_id", 3), ("visit_number", 3)):
        values = {getattr(e, field) for e in members}
        if len(values) != 1 or not str(next(iter(values))).isdigit():
            raise JWSTReduxError(f"Workspace requires one native {field}: {values}")
        ids.append(str(next(iter(values))).zfill(width))
    program, observation, visit = ids
    for member in members:
        native_sequence(member.exposure_id)
        if not member.exposure_id.startswith(f"jw{program}{observation}{visit}_"):
            raise JWSTReduxError("Workspace metadata conflicts with native exposure identifier")
    target = target_label(members)
    mode = MODES.get(first.exposure_type)
    if mode is None:
        raise JWSTReduxError(f"Unsupported workspace mode: {first.exposure_type}")
    if first.exposure_type == "NIS_SOSS":
        optical = slug(first.optical_elements or "")
    else:
        optical = "-".join(slug(v) for v in (first.grating, first.filter, first.fixed_slit) if v)
    if not optical:
        raise JWSTReduxError("Workspace lacks optical configuration metadata")
    # Subarrays and BOTS detector branches are scientific constraints, not labels.
    if first.subarray and first.subarray.upper() not in {"FULL", "ALLSLITS"}:
        optical += "-" + slug(first.subarray)
    if detector:
        optical += "-" + slug(detector)
    path = (
        Path(f"go{int(program)}")
        / (f"obs{observation}" + (f"-{target}" if target else ""))
        / f"visit{visit}"
        / mode
        / optical
    )
    if exposure:
        path /= (
            f"exp{exposure.exposure_id.split('_')[-1]}-seq{native_sequence(exposure.exposure_id)}"
        )
    else:
        sequences = {native_sequence(e.exposure_id) for e in members}
        # Always include the native activity for a group. It prevents order-dependent
        # collisions when an independent sequence is discovered at a later date.
        path /= "seq" + "-".join(sorted(sequences))
    return path


def proposal_for_root(root: Path, proposed: Path) -> Path:
    """An explicitly program-named output root already supplies that hierarchy level."""
    if root.name.casefold() == proposed.parts[0].casefold():
        return Path(*proposed.parts[1:])
    return proposed


def manifest_paths(root: Path) -> list[Path]:
    """Only scan known workspace depths, never stage products or cloud FITS contents."""
    paths = set(root.glob("groups/*/manifest.json"))
    paths.update(root.glob("*/manifest.json"))
    paths.update(root.glob("go*/obs*/visit*/*/*/*/manifest.json"))
    paths.update(root.glob("obs*/visit*/*/*/*/manifest.json"))
    if (root / "manifest.json").is_file():
        paths.add(root / "manifest.json")
    return sorted(paths)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise TypeError("Expected JSON object")
        return data
    except (OSError, ValueError, TypeError) as error:
        raise JWSTReduxError(f"Cannot read {path}: {error}") from error


def same_assignment(before: dict, after: dict) -> bool:
    """A complete group may gain nods in the same native observing sequence.

    This locates its existing workspace; archive associations and checkpoints
    still decide whether any calibrated products can resume.
    """
    if before == after:
        return True
    if before.get("scope") == after.get("scope") == "exposure":
        return all(
            before.get(k) == after.get(k) for k in ("compatibility", "detector", "exposures")
        ) and set(before["products"]) <= set(after["products"])
    if before.get("scope") != "association-group" or after.get("scope") != "association-group":
        return False
    if any(before.get(k) != after.get(k) for k in ("scope", "compatibility", "detector")):
        return False
    old_ids, new_ids = set(before["exposures"]), set(after["exposures"])
    return (
        old_ids < new_ids
        and set(before["products"]) <= set(after["products"])
        and {native_sequence(i) for i in old_ids} == {native_sequence(i) for i in new_ids}
    )


def resolve_path(root: Path, identity: dict, proposed: Path) -> Path:
    matches = []
    for path in sorted(
        set(root.glob("go*/obs*/visit*/*/*/*/workspace.json"))
        | set(root.glob("obs*/visit*/*/*/*/workspace.json"))
        | set(root.glob("groups/*/workspace.json"))
        | set(root.glob("*/workspace.json"))
        | ({root / DESCRIPTOR} if (root / DESCRIPTOR).is_file() else set())
    ):
        if same_assignment(read_json(path).get("identity", {}), identity):
            matches.append(path.parent)
    if len(matches) > 1:
        raise JWSTReduxError(f"Multiple workspaces claim the same identity: {matches}")
    if matches:
        return matches[0]
    destination = root / proposed
    if destination.exists():
        descriptor = destination / DESCRIPTOR
        if not descriptor.is_file() or not same_assignment(
            read_json(descriptor).get("identity", {}), identity
        ):
            raise JWSTReduxError(f"Workspace collision; refusing to merge: {destination}")
    return destination


def atomic_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)
