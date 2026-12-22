"""Readable locations, separate from immutable exposure/reduction identities.

This module never creates a directory while resolving a plan. Local descriptors
are the authority for assigned names; archive target labels are only suggestions.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

from numpy.ma import is_masked

from .exceptions import JWSTReduxError
from .models import Exposure, ReductionGroup
from .modes import SUPPORTED_MODES, ObservingMode, observing_mode_for

DESCRIPTOR = "workspace.json"


def target_text(value: Any) -> str | None:
    """Accept actual names, never masked values, placeholders or numeric fill values."""
    if is_masked(value) or not isinstance(value, str):
        return None
    value = value.strip()
    if value.casefold() in {
        "",
        "--",
        "none",
        "null",
        "nan",
        "unknown",
        "undefined",
        "masked",
        "n/a",
        "indef",
    }:
        return None
    if not any(c.isalpha() for c in value) or not slug(value):
        return None
    return value


def slug(value: str) -> str:
    text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:64].rstrip("-")


def target_label(exposures: tuple[Exposure, ...]) -> str | None:
    name = display_target(exposures)
    return slug(name) if name else None


def display_target(exposures: tuple[Exposure, ...]) -> str | None:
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
            return next(iter(values))
    return None


def native_sequence(exposure_id: str) -> str:
    match = re.fullmatch(r"jw[0-9]{11}_([0-9]{3}[a-zA-Z0-9]{2})_[0-9]{5}", exposure_id or "")
    if not match:
        raise JWSTReduxError(f"Invalid native JWST exposure identifier: {exposure_id!r}")
    return match[1].lower()


def identity_for(
    group: ReductionGroup, exposure: Exposure | None = None, detector: str | None = None
) -> dict:
    members = (exposure,) if exposure else group.exposures
    compatibility = {k: v for k, v in group.compatibility if k != "target_name"}
    identifiers = {e.exposure_id for e in members}
    return {
        "scope": "exposure" if exposure else "association-group",
        "compatibility": compatibility,
        "exposures": sorted(e.exposure_id for e in members),
        "detector": detector,
        "products": sorted(p.filename for p in group.products if p.exposure_id in identifiers),
    }


def identity_key(identity: dict) -> str:
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _configuration(definition: ObservingMode, values: dict, detector: str | None) -> str:
    components = [slug(values.get(field) or "") for field in definition.optical_fields]
    if not all(components):
        raise JWSTReduxError("Workspace lacks optical configuration metadata")
    optical = "-".join(components)
    subarray = values.get("subarray")
    if subarray and subarray.upper() not in {"FULL", "ALLSLITS"}:
        optical += "-" + slug(subarray)
    if detector:
        optical += "-" + slug(detector)
    return optical


def _branch_name(identifier: str, group: bool) -> str:
    sequence = f"seq{native_sequence(identifier)}"
    number = identifier[-5:]
    if not group:
        return f"exp{number}-{sequence}"
    # The first exposure already distinguishes branches sharing an activity.
    # Omit its number only for the usual start at 00001.
    return sequence if number == "00001" else f"{sequence}-exp{number}"


def validate_proposal(root: Path, metadata: dict) -> None:
    """A frozen target or activity anchor cannot redirect a move to another branch."""
    identity = metadata["identity"]
    values = identity["compatibility"]
    mode = SUPPORTED_MODES.get((values["instrument"], values["exposure_type"]))
    ids = identity["exposures"]
    detector = identity["detector"]
    group = identity["scope"] == "association-group"
    if (
        not mode
        or group != (mode.execution_scope == "group")
        or mode.detector_branches != bool(detector)
    ):
        raise JWSTReduxError("Inconsistent workspace scope or detector")
    program = "go" + str(int(ids[0][2:7]))
    observation, visit = "obs" + ids[0][7:10], "visit" + ids[0][10:13]
    if any(i[:13] != ids[0][:13] for i in ids):
        raise JWSTReduxError("Workspace contains more than one visit")
    parts = Path(metadata["proposed_path"]).parts
    expected_prefix = () if root.name.casefold() == program else (program,)
    names = {_branch_name(i, group) for i in ids}
    if (
        len(parts) != 5 + len(expected_prefix)
        or parts[:-5] != expected_prefix
        or not re.fullmatch(observation + r"(?:-[a-z0-9-]{1,64})?", parts[-5])
        or parts[-4:-1] != (visit, mode.workspace_mode, _configuration(mode, values, detector))
        or parts[-1] not in names
    ):
        raise JWSTReduxError(
            f"Proposed path conflicts with native identity: {metadata['proposed_path']}"
        )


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
    definition = observing_mode_for(first)
    mode = definition.workspace_mode
    optical = _configuration(definition, vars(first), detector)
    path = (
        Path(f"go{int(program)}")
        / (f"obs{observation}" + (f"-{target}" if target else ""))
        / f"visit{visit}"
        / mode
        / optical
    )
    # The activity anchors the display path, never the association membership.
    return path / _branch_name(min(e.exposure_id for e in members), exposure is None)


def proposal_for_root(root: Path, proposed: Path) -> Path:
    """An explicitly program-named output root already supplies that hierarchy level."""
    if root.name.casefold() == proposed.parts[0].casefold():
        return Path(*proposed.parts[1:])
    return proposed


def workspace_files(root: Path, name: str) -> list[Path]:
    """Scan only the supported workspace depths, never product trees."""
    paths = set()
    for pattern in ("groups/*", "*", "go*/obs*/visit*/*/*/*", "obs*/visit*/*/*/*"):
        paths.update(root.glob(f"{pattern}/{name}"))
    if (root / name).is_file() or (root / name).is_symlink():
        paths.add(root / name)
    return sorted(paths)


def manifest_paths(root: Path) -> list[Path]:
    return workspace_files(root, "manifest.json")


def offline(details: os.stat_result) -> bool:
    """Darwin SF_DATALESS, including Google Drive File Provider placeholders."""
    return bool(getattr(details, "st_flags", 0) & 0x40000000)


def require_local(path: Path) -> None:
    """Reject macOS File Provider placeholders before opening content."""
    details = path.lstat()
    if not stat.S_ISREG(details.st_mode):
        raise JWSTReduxError(f"Expected a regular local file: {path}")
    if offline(details):
        raise JWSTReduxError(f"Cloud-only file, make available offline first: {path}")


def check_path(root: Path, path: Path) -> None:
    """Reject traversal and symlinks, including broken links and intermediate directories."""
    if not path.is_relative_to(root) or ".." in path.parts:
        raise JWSTReduxError(f"Unsafe workspace path: {path}")
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        if current.is_symlink():
            raise JWSTReduxError(f"Symlink in workspace path: {current}")


def read_json(path: Path) -> dict:
    try:
        if path.is_symlink():
            raise JWSTReduxError(f"Symlink in workspace metadata: {path}")
        require_local(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("Expected JSON object")
        return data
    except (OSError, ValueError, TypeError) as error:
        raise JWSTReduxError(f"Cannot read {path}: {error}") from error


def same_assignment(before: dict, after: dict) -> bool:
    """A compatible group may gain nods.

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
    return old_ids < new_ids and set(before["products"]) <= set(after["products"])


def read_descriptor(path: Path) -> dict:
    data = read_json(path)
    identity = data.get("identity")
    if (
        data.get("schema_version") != 1
        or not isinstance(identity, dict)
        or not identity.get("exposures")
        or not identity.get("products")
        or not identity.get("compatibility")
        or data.get("reduction_id") != identity_key(identity)
        or not isinstance(data.get("proposed_path"), str)
    ):
        raise JWSTReduxError(f"Invalid workspace descriptor: {path}")
    return data


def atomic_write(path: Path, content: bytes) -> None:
    """Use a private same-directory temporary, never truncate a predictable temp path."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def atomic_json(path: Path, data: dict) -> None:
    atomic_write(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())
